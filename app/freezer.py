"""演练冻结：cgroup v2 freezer（``cgroup.freeze`` / ``cgroup.events``）。

职责边界（安全约束）：

* 只创建并操作**服务自己创建的**一个父组和两个子组（路径由配置固定，
  API 不接受任意路径输入）；
* 每次冻结/解除只写选定组的 ``cgroup.freeze``，从不触碰宿主其他 cgroup；
* 读取 ``cgroup.events`` 中的 ``frozen`` 字段做**实际生效状态**确认：
  父组冻结时，子组即使自己没有申请冻结，``cgroup.events`` 也会显示
  ``frozen 1``——这与“本组自己的冻结标记 ``cgroup.freeze``”是两件事。

本模块只做文件读写与状态解释，不做计时与票据管理（见 ``app/drills.py``）。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass

from . import cgroup as cg
from .config import Settings

PARENT = "parent"
CHILD_A = "child-a"
CHILD_B = "child-b"
GROUP_IDS = (PARENT, CHILD_A, CHILD_B)

GROUP_LABELS = {
    PARENT: "父组",
    CHILD_A: "子组 A",
    CHILD_B: "子组 B",
}

# 新建 cgroup 目录后，内核会立即生成控制文件；给伪文件系统留一点出现时间。
_GROUP_FILE_WAIT_SECONDS = 0.5


class DrillGroupError(Exception):
    """单次冻结/解除文件操作失败（可重试）。"""


class DrillUnavailable(Exception):
    """演练组不可用：未启用、cgroup v2 不可写、目录无法创建等。"""


@dataclass(frozen=True)
class GroupSpec:
    group: str
    kind: str  # parent | child
    label: str
    path: str


@dataclass
class EventsSnapshot:
    available: bool
    raw: str | None = None
    populated: int | None = None
    frozen: int | None = None
    error: str | None = None


@dataclass
class GroupObservation:
    spec: GroupSpec
    exists: bool
    self_freeze_flag: int | None
    events: EventsSnapshot
    effective_state: str  # frozen | thawed | unknown
    frozen_by: list[str]
    pending_confirmation: bool
    error: str | None = None


def _read_text_optional(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _read_int_optional(path: str) -> int | None:
    raw = _read_text_optional(path)
    if raw is None:
        return None
    try:
        return int(raw.split()[0])
    except (IndexError, ValueError):
        return None


def parse_events(raw: str | None) -> EventsSnapshot:
    """解析 ``cgroup.events``（``populated N`` / ``frozen N``）。"""
    if raw is None:
        return EventsSnapshot(available=False, error="cgroup.events 不可读")
    values: dict[str, int] = {}
    for line in raw.splitlines():
        tokens = line.split()
        if len(tokens) != 2:
            continue
        try:
            values[tokens[0]] = int(tokens[1])
        except ValueError:
            continue
    return EventsSnapshot(
        available=True,
        raw=raw,
        populated=values.get("populated"),
        frozen=values.get("frozen"),
    )


class DrillFreezer:
    """管理演练专用三个 cgroup 的创建、观测与 freezer 文件写入。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        parent = cg.normalize_cg_path(settings.drill_parent_path)
        children = settings.drill_children
        specs = {
            PARENT: GroupSpec(PARENT, "parent", GROUP_LABELS[PARENT], parent),
            CHILD_A: GroupSpec(
                CHILD_A, "child", GROUP_LABELS[CHILD_A],
                cg.normalize_cg_path(f"{parent}/{children[0]}"),
            ),
            CHILD_B: GroupSpec(
                CHILD_B, "child", GROUP_LABELS[CHILD_B],
                cg.normalize_cg_path(f"{parent}/{children[1]}"),
            ),
        }
        self._specs = specs
        self._lock = threading.Lock()
        self._checked = False
        self._unavailable_reason: str | None = None

    # -- 组定义 ---------------------------------------------------------
    @property
    def specs(self) -> dict[str, GroupSpec]:
        return self._specs

    def spec(self, group: str) -> GroupSpec:
        try:
            return self._specs[group]
        except KeyError as exc:  # 防御：API 的 Literal 已限定取值
            raise DrillGroupError(f"未知演练组 {group!r}") from exc

    def abs_dir(self, group: str) -> str:
        return cg.cgroup_dir_abs(self.settings.cgroup_root, self.spec(group).path)

    def abs_file(self, group: str, name: str) -> str:
        return os.path.join(self.abs_dir(group), name)

    # -- 创建（幂等） -----------------------------------------------------
    def ensure_groups(self) -> None:
        """确保三个演练组存在且具备 freezer 文件；失败抛 ``DrillUnavailable``。

        幂等：已存在则只做校验。只在 ``drill_enabled`` 时允许。
        服务不会在此创建之外写任何其它 cgroup。
        """
        with self._lock:
            if self._checked and self._unavailable_reason is None:
                return
            self._checked = True
            self._unavailable_reason = None

            if not self.settings.drill_enabled:
                self._unavailable_reason = (
                    "演练冻结未启用：请设置 DRILL_ENABLED=true，并把 cgroup v2 根以读写方式挂载"
                )
                raise DrillUnavailable(self._unavailable_reason)

            root = self.settings.cgroup_root
            if not os.path.isdir(root):
                self._unavailable_reason = f"cgroup 根目录 {root} 不存在"
                raise DrillUnavailable(self._unavailable_reason)

            for group in (PARENT, CHILD_A, CHILD_B):
                abs_dir = self.abs_dir(group)
                if os.path.isdir(abs_dir):
                    continue
                try:
                    os.makedirs(abs_dir, exist_ok=True)
                except OSError as exc:
                    self._unavailable_reason = (
                        f"无法创建演练组目录 {abs_dir}：{exc}。请确认 cgroup v2 根以读写方式挂载"
                    )
                    raise DrillUnavailable(self._unavailable_reason) from exc
                deadline = time.monotonic() + _GROUP_FILE_WAIT_SECONDS
                while time.monotonic() < deadline:
                    if os.path.exists(os.path.join(abs_dir, "cgroup.freeze")):
                        break
                    time.sleep(0.01)
            for group in (PARENT, CHILD_A, CHILD_B):
                abs_dir = self.abs_dir(group)
                freeze_file = os.path.join(abs_dir, "cgroup.freeze")
                events_file = os.path.join(abs_dir, "cgroup.events")
                if not os.path.isfile(freeze_file) or not os.path.isfile(events_file):
                    self._unavailable_reason = (
                        f"{abs_dir} 不是可用的 cgroup v2 目录（缺少 cgroup.freeze / "
                        "cgroup.events）。请确认 CGROUP_ROOT 指向可写的 cgroup2 挂载。"
                    )
                    raise DrillUnavailable(self._unavailable_reason)

    def _require_ready(self) -> None:
        self.ensure_groups()

    # -- freezer 写 --------------------------------------------------------
    def write_freeze(self, group: str, frozen: bool) -> None:
        """写入 ``cgroup.freeze``；失败抛 ``DrillGroupError``（可用新值重试）。"""
        self._require_ready()
        path = self.abs_file(group, "cgroup.freeze")
        value = "1\n" if frozen else "0\n"
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(value)
        except OSError as exc:
            raise DrillGroupError(
                f"写入 {path} 失败：{exc}。实际冻结状态请查询该票据的 observation，"
                "排除原因后可重试解除"
            ) from exc

    def read_self_flag(self, group: str) -> int:
        """读取本组 ``cgroup.freeze``；不可读时抛 ``DrillGroupError``（可重试）。"""
        self._require_ready()
        flag = _read_int_optional(self.abs_file(group, "cgroup.freeze"))
        if flag is None:
            raise DrillGroupError(
                f"无法读取 {self.abs_file(group, 'cgroup.freeze')}；无法确认解除结果"
            )
        return flag

    def read_events(self, group: str) -> EventsSnapshot:
        raw = _read_text_optional(self.abs_file(group, "cgroup.events"))
        return parse_events(raw)

    # -- 状态观测 ---------------------------------------------------------
    def observe(self, group: str) -> GroupObservation:
        """读取该组**实际**状态，并解释冻结来源（自身申请 / 祖先组）。"""
        spec = self.spec(group)
        abs_dir = self.abs_dir(group)
        exists = os.path.isdir(abs_dir)
        if not exists:
            return GroupObservation(
                spec=spec,
                exists=False,
                self_freeze_flag=None,
                events=EventsSnapshot(available=False, error="组目录不存在"),
                effective_state="unknown",
                frozen_by=[],
                pending_confirmation=False,
                error=f"演练组 {spec.path} 不存在",
            )

        flag = _read_int_optional(os.path.join(abs_dir, "cgroup.freeze"))
        events = self.read_events(group)

        if events.available and events.frozen == 1:
            effective = "frozen"
        elif events.available and events.frozen == 0:
            effective = "thawed"
        else:
            effective = "unknown"

        pending = flag == 1 and effective != "frozen"
        frozen_by: list[str] = []
        if effective == "frozen":
            if flag == 1:
                frozen_by.append("self")
            for ancestor in self._ancestors_with_freeze(spec):
                frozen_by.append(f"ancestor:{ancestor}")

        error = None
        if flag is None:
            error = "cgroup.freeze 不可读"
        if not events.available:
            error = (error + "；" if error else "") + (events.error or "cgroup.events 不可读")
        return GroupObservation(
            spec=spec,
            exists=True,
            self_freeze_flag=flag,
            events=events,
            effective_state=effective,
            frozen_by=frozen_by,
            pending_confirmation=pending,
            error=error,
        )

    def _ancestors_with_freeze(self, spec: GroupSpec) -> list[str]:
        """沿链向上列出自己申请了冻结（freeze=1）的祖先组（由近及远）。"""
        chain = cg.chain_leaf_to_root(spec.path)
        # chain 包含本组自身；从父组开始向上。
        found: list[str] = []
        for ancestor in chain[1:]:
            abs_dir = cg.cgroup_dir_abs(self.settings.cgroup_root, ancestor)
            flag = _read_int_optional(os.path.join(abs_dir, "cgroup.freeze"))
            if flag == 1:
                found.append(ancestor)
        return found

    def observe_all(self) -> dict[str, GroupObservation]:
        return {group: self.observe(group) for group in GROUP_IDS}

    # -- 标记到视图 -------------------------------------------------------
    @staticmethod
    def to_view(observation: GroupObservation, active_ticket: str | None = None):
        from .schemas import CgroupEventsView, FreezeGroupView

        return FreezeGroupView(
            group=observation.spec.group,  # type: ignore[arg-type]
            label=observation.spec.label,
            kind=observation.spec.kind,  # type: ignore[arg-type]
            path=observation.spec.path,
            exists=observation.exists,
            self_freeze_flag=observation.self_freeze_flag,
            events=CgroupEventsView(
                available=observation.events.available,
                raw=observation.events.raw,
                populated=observation.events.populated,
                frozen=observation.events.frozen,
                error=observation.events.error,
            ),
            effective_state=observation.effective_state,  # type: ignore[arg-type]
            frozen_by=observation.frozen_by,
            pending_confirmation=observation.pending_confirmation,
            active_ticket=active_ticket,
            error=observation.error,
        )


def spillover_hint() -> str:
    """给 API 文档用的冻结语义提示。"""
    return (
        "cgroup.events.frozen 表示**实际生效**的冻结：父组冻结时，其子组即使"
        "本组 cgroup.freeze=0，也会显示 frozen 1；因此子组提前解除后，如果父组"
        "仍在暂停期，该子组必须继续显示为冻结（frozen_by 中会列出祖先组）。"
    )
