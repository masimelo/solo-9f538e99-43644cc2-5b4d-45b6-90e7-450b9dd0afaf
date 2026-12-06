"""API 请求/响应模型（OpenAPI 文档即由这些模型生成）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DiagnosisRequest(BaseModel):
    pid: int = Field(
        ...,
        gt=0,
        description="要诊断的**宿主 PID**（在 /docs 所在部署中即宿主机 PID；"
        "Compose 已挂载宿主 /proc）。可用 `ps -ef` 或 `cat /proc/<pid>/cgroup` 确认。",
        examples=[12345],
    )
    interval_seconds: float = Field(
        5.0,
        gt=0,
        description="两次采样之间的间隔秒数。第 1 次采样在创建会话时立即完成，"
        "等待该间隔后自动进行第 2 次采样并计算新增计数。建议 5~15 秒；"
        "实际允许范围由服务端 SAMPLE_MIN_INTERVAL/SAMPLE_MAX_INTERVAL 限定。",
        examples=[8.0],
    )
    note: str | None = Field(
        None,
        max_length=500,
        description="可选备注（如故障现象、容器名），仅用于会话记录。",
    )


class QuotaView(BaseModel):
    raw: str = Field(description="cpu.max 原始内容，例如 '100000 100000' 或 'max 100000'")
    available: bool = Field(description="cpu.max 是否存在且可解析")
    unlimited: bool = Field(description="是否为 max（无 CPU 配额）")
    quota_us: int | None = Field(description="周期内配额微秒数；max 时为 null")
    period_us: int = Field(description="调度周期微秒数（通常 100000）")
    effective_cpus: float | None = Field(description="折算的 CPU 核数 = quota/period；无限额为 null")


class CounterDelta(BaseModel):
    usage_usec: int | None = None
    user_usec: int | None = None
    system_usec: int | None = None
    nr_periods: int | None = Field(None, description="窗口内新增统计周期数")
    nr_throttled: int | None = Field(
        None, description="窗口内**新增限流次数**（nr_throttled 差值，单位：被限流的周期数）"
    )
    throttled_usec: int | None = Field(None, description="窗口内新增被限流时长（微秒）")
    nr_bursts: int | None = None
    burst_usec: int | None = None


class LevelView(BaseModel):
    depth: int = Field(description="距进程所在组的层数：0=进程直接所属组，1=父组，依此类推")
    role: Literal["process_group", "ancestor", "root"]
    path: str = Field(description="内核 cgroup 路径（相对 cgroup v2 根）")
    dev: int | None = Field(description="cgroup 目录所在设备号（组身份之一）")
    ino: int | None = Field(description="cgroup 目录 inode（组身份之一；同名重建后会变）")
    identity_available: bool
    quota: QuotaView
    counters_first: dict[str, int] = Field(description="第 1 次采样的 cpu.stat 计数")
    counters_second: dict[str, int] = Field(description="第 2 次采样的 cpu.stat 计数")
    delta: CounterDelta
    throttle_count: int | None = Field(description="新增限流次数，等同 delta.nr_throttled")
    throttled_period_ratio: float | None = Field(
        None, description="新增限流周期 / 新增 nr_periods"
    )
    throttled_in_window: bool = Field(description="窗口内该级是否出现新增限流（>0）")
    count_scope: Literal["cgroup_whole_group"] = Field(
        "cgroup_whole_group",
        description="计数口径：内核按整个 cgroup 递归统计，包含本组全部进程与子组。",
    )
    accounting_note: str = Field(description="该级计数口径的中文说明")
    sample_error: str | None = None


class MismatchView(BaseModel):
    code: str = Field(
        description="不一致类型：process_identity_changed / process_gone / "
        "group_path_changed / group_identity_changed / quota_changed / "
        "hierarchy_depth_changed / counter_regression / second_sample_failed"
    )
    level_path: str | None = None
    message: str
    expected: Any = None
    actual: Any = None


class ProcessView(BaseModel):
    pid: int
    starttime_ticks: int = Field(description="/proc/<pid>/stat 第 22 字段，进程实例身份")
    comm: str
    exe: str | None = None
    cmdline: str | None = None


class LevelSnapshotView(BaseModel):
    path: str
    dev: int | None
    ino: int | None
    quota: QuotaView
    counters: dict[str, int]
    counters_local: dict[str, int] | None = Field(
        None, description="cpu.stat.local（若内核提供）的非递归本地计数"
    )
    error: str | None = None


class SampleView(BaseModel):
    captured_at: str
    monotonic: float
    pid: int
    process: ProcessView
    cgroup_path: str
    levels: list[LevelSnapshotView]


class DiagnosisReport(BaseModel):
    status: Literal["ok", "retest_required"]
    retest_required: bool
    requested_interval_seconds: float
    elapsed_seconds: float | None = Field(None, description="两次采样实际间隔")
    mismatches: list[MismatchView]
    levels: list[LevelView]
    throttled_levels: list[str] = Field(
        description="窗口内出现新增限流的各级路径（叶子在前）"
    )
    primary_level: str | None = Field(None, description="新增限流次数最多的一级路径")
    summary: str
    advice: str
    counting_note: str


class SessionView(BaseModel):
    session_id: str
    status: Literal[
        "waiting_second_sample",
        "completed",
        "retest_required",
        "failed",
        "cancelled",
    ]
    pid: int
    note: str | None = None
    interval_seconds: float
    created_at: str
    sample1: SampleView | None = None
    sample2: SampleView | None = None
    report: DiagnosisReport | None = None
    error: str | None = None
    next_poll_hint: str = Field(
        "请轮询 GET /api/diagnostics/{session_id}，直到 status 变为 completed/retest_required"
    )


class SessionListItem(BaseModel):
    session_id: str
    status: str
    pid: int
    interval_seconds: float
    created_at: str
    retest_required: bool = False
    primary_level: str | None = None


class HealthView(BaseModel):
    status: str
    service: str
    cgroup_root: str
    proc_root: str
    cgroup_v2_root_detected: bool
    cgroup2_magic: bool | None = None
    cgroup_controllers: str | None = None


# ---------------------------------------------------------------------------
# 演练冻结（cgroup v2 freezer）
# ---------------------------------------------------------------------------


FreezeGroupId = Literal["parent", "child-a", "child-b"]


class FreezeCreateRequest(BaseModel):
    group: FreezeGroupId = Field(
        ...,
        description="要暂停的演练组：`parent`=父组 `/cgdoctor-drill`；"
        "`child-a` / `child-b`=两个子组。服务只操作这三个自己创建的组，"
        "且每组同时只受理一份申请。",
        examples=["child-a"],
    )
    pause_seconds: float = Field(
        30.0,
        gt=0,
        description="暂停时长（秒）。**从 cgroup.events 读到 frozen 1 确认冻结后才开始计时**；"
        "到期自动解除。建议演示用 10~60 秒，实际范围由 "
        "DRILL_MIN_PAUSE_SECONDS / DRILL_MAX_PAUSE_SECONDS 限定。",
        examples=[30.0],
    )
    note: str | None = Field(
        None, max_length=500, description="可选备注（如演练编号、负责人），仅用于票据记录。"
    )


class CgroupEventsView(BaseModel):
    available: bool = Field(description="是否成功读取 cgroup.events")
    raw: str | None = Field(None, description="cgroup.events 原始内容")
    populated: int | None = Field(None, description="populated：组内（含子树）是否有任务")
    frozen: int | None = Field(
        None,
        description="frozen：**实际生效**的冻结状态（1=冻结，0=未冻结）；"
        "父组冻结时子组也会显示 1。",
    )
    error: str | None = None


class FreezeGroupView(BaseModel):
    group: FreezeGroupId
    label: str = Field(description="中文名称")
    kind: Literal["parent", "child"]
    path: str = Field(description="服务自己创建的 cgroup 路径（相对 cgroup v2 根）")
    exists: bool
    self_freeze_flag: int | None = Field(
        None, description="本组 cgroup.freeze 的值（1=本组自己申请了冻结，0=没有）"
    )
    events: CgroupEventsView
    effective_state: Literal["frozen", "thawed", "unknown"] = Field(
        description="按 cgroup.events.frozen 判定的**实际**状态；"
        "子组解除后若父组仍冻结，这里仍为 frozen。"
    )
    frozen_by: list[str] = Field(
        default_factory=list,
        description="造成实际冻结的来源：`self` 表示本组自己的冻结申请；"
        "`ancestor:<path>` 表示某个祖先组（如父组）仍在冻结。",
    )
    pending_confirmation: bool = Field(
        description="已写入 cgroup.freeze=1，但 cgroup.events 尚未确认 frozen 1"
    )
    active_ticket: str | None = Field(None, description="当前占用该组的冻结申请编号")
    error: str | None = None


class DrillGroupsView(BaseModel):
    enabled: bool = Field(description="DRILL_ENABLED 配置是否为真")
    available: bool = Field(description="演练组是否已创建/可读写（不可用时接口返回 503）")
    error: str | None = Field(None, description="不可用原因")
    parent_path: str
    groups: list[FreezeGroupView]


class FreezeRequestView(BaseModel):
    ticket: str = Field(description="冻结申请编号，用于查询和提前解除")
    group: FreezeGroupId
    group_path: str
    pause_seconds: float = Field(description="申请的暂停时长（秒）")
    note: str | None = None
    status: Literal[
        "confirming",
        "frozen",
        "releasing",
        "released",
        "confirm_timeout",
        "release_failed",
        "rollback_failed",
        "failed",
        "cancelled",
    ] = Field(
        description="confirming=等待 cgroup.events 确认；frozen=已确认并在计时；"
        "released=已解除本组自身冻结（可能仍被父组冻结，见 observation）；"
        "confirm_timeout=确认超时且已撤回；release_failed=解除失败，可重试；"
        "rollback_failed=确认超时后撤回也失败，可重试解除。"
    )
    created_at: str
    freeze_written_at: str | None = Field(None, description="写入 cgroup.freeze=1 的时间")
    confirmed_at: str | None = Field(
        None, description="cgroup.events 确认 frozen 1 的时间；**计时从这里开始**"
    )
    deadline_at: str | None = Field(None, description="自动解除时间（confirmed_at + pause_seconds）")
    released_at: str | None = None
    remaining_seconds: float | None = Field(
        None, description="距离自动解除的剩余秒数（未确认时为 null）"
    )
    release_reason: str | None = Field(
        None, description="解除原因：expired（到期自动）/ early_release（提前解除）/ "
        "retry_release（重试解除）/ confirmation_timeout（确认超时撤回）"
    )
    release_error: str | None = Field(None, description="解除失败原因（可据此重试）")
    release_attempts: int = 0
    observation: FreezeGroupView = Field(description="查询时实时读取的组状态")
    confirm_timeout_seconds: float
    release_timeout_seconds: float


class FreezeListItem(BaseModel):
    ticket: str
    group: FreezeGroupId
    status: str
    pause_seconds: float
    created_at: str
    deadline_at: str | None = None
    remaining_seconds: float | None = None
    release_error: str | None = None
