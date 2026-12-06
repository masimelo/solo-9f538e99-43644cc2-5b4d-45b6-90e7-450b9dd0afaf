"""测试用的假 cgroup v2 freezer 内核。

在临时目录中创建演练父组/子组，并提供 ``cgroup.freeze`` 与
``cgroup.events``；后台线程按内核语义把“本组 freeze=1 或其任一祖先 freeze=1”
反映为 ``cgroup.events.frozen 1``。这让冻结确认、父子组交错解除等时序
可以在无特权沙箱里被真实文件读写驱动。

可以按需让某个组“不确认冻结”（用于确认超时场景），也可以把
``cgroup.freeze`` 改成只读来真实地触发解除失败。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from app.config import Settings


class DrillKernel:
    def __init__(self, tmp_path: Path, parent_path: str = "/cgdoctor-drill",
                 children: tuple[str, str] = ("pause-a", "pause-b"),
                 ignore_groups: tuple[str, ...] = ()) -> None:
        self.tmp = Path(tmp_path)
        self.cg_root = self.tmp / "cgroup"
        self.cg_root.mkdir(parents=True, exist_ok=True)
        (self.cg_root / "cgroup.controllers").write_text(
            "cpu cpuset io memory pids\n", encoding="utf-8"
        )
        self.parent_rel = parent_path
        self.child_rels = {
            "child-a": f"{parent_path}/{children[0]}",
            "child-b": f"{parent_path}/{children[1]}",
        }
        self.group_rels = {"parent": parent_path, **self.child_rels}
        self.ignore_groups = set(ignore_groups)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._write_counts: dict[str, int] = {g: 0 for g in self.group_rels}
        for rel in self.group_rels.values():
            self.mkdir(rel)
        self._refresh_events()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # ---------------- 基础路径 ----------------
    def dir_of(self, group: str) -> Path:
        return self.cg_root.joinpath(*self.group_rels[group].strip("/").split("/"))

    def mkdir(self, rel: str) -> Path:
        path = self.cg_root.joinpath(*rel.strip("/").split("/"))
        path.mkdir(parents=True, exist_ok=True)
        (path / "cgroup.freeze").write_text("0\n", encoding="utf-8")
        (path / "cgroup.events").write_text("populated 0\nfrozen 0\n", encoding="utf-8")
        return path

    def settings(self, **overrides) -> Settings:
        base = dict(
            cgroup_root=str(self.cg_root),
            proc_root=str(self.tmp / "proc"),
            min_interval=0.1,
            max_interval=10.0,
            session_ttl_seconds=60,
            max_sessions=32,
            drill_enabled=True,
            drill_parent_path=self.parent_rel,
            drill_children=("pause-a", "pause-b"),
            drill_min_pause_seconds=0.2,
            drill_max_pause_seconds=600.0,
            drill_confirm_timeout_seconds=0.5,
            drill_release_timeout_seconds=0.5,
            drill_poll_interval_seconds=0.02,
        )
        base.update(overrides)
        return Settings(**base)

    # ---------------- 模拟内核 ----------------
    def _effective_frozen(self, group: str) -> int:
        if group in self.ignore_groups:
            return 0
        rel = self.group_rels[group]
        parts = [p for p in rel.strip("/").split("/")]
        chain: list[str] = []
        for i in range(1, len(parts) + 1):
            ancestor_rel = "/" + "/".join(parts[:i])
            for candidate, candidate_rel in self.group_rels.items():
                if candidate_rel == ancestor_rel:
                    chain.append(candidate)
        for candidate in chain:
            if candidate in self.ignore_groups:
                continue
            flag_path = self.dir_of(candidate) / "cgroup.freeze"
            try:
                flag = int(flag_path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            if flag == 1:
                return 1
        return 0

    def _refresh_events(self) -> None:
        for group in self.group_rels:
            try:
                frozen = self._effective_frozen(group)
            except OSError:
                continue
            target = self.dir_of(group) / "cgroup.events"
            tmp = target.with_name("cgroup.events.tmp")
            try:
                tmp.write_text(f"populated 0\nfrozen {frozen}\n", encoding="utf-8")
                os.replace(tmp, target)
            except OSError:
                pass

    def _loop(self) -> None:
        while not self._stop.wait(0.02):
            with self._lock:
                self._refresh_events()

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=2)

    # ---------------- 测试辅助 ----------------
    def flag(self, group: str) -> int:
        return int((self.dir_of(group) / "cgroup.freeze").read_text(encoding="utf-8").strip())

    def events_frozen(self, group: str) -> int:
        raw = (self.dir_of(group) / "cgroup.events").read_text(encoding="utf-8")
        for line in raw.splitlines():
            if line.startswith("frozen "):
                return int(line.split()[1])
        return -1

    def make_freeze_readonly(self, group: str) -> None:
        path = self.dir_of(group) / "cgroup.freeze"
        path.chmod(0o444)

    def make_freeze_writable(self, group: str) -> None:
        path = self.dir_of(group) / "cgroup.freeze"
        path.chmod(0o644)

    def wait_until(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def wait_events_thawed(self, group: str, timeout: float = 5.0) -> bool:
        return self.wait_until(lambda: self.events_frozen(group) == 0, timeout)
