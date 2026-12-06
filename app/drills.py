"""演练冻结票据：确认、计时、自动解除、提前解除与失败重试。

状态机::

    confirming ──(cgroup.events frozen=1)──▶ frozen ──(到期/提前)──▶ releasing
        │                                     │                      │
        │                                     └────(写失败)──────────┴──▶ release_failed
        └──(确认超时)──▶ confirm_timeout                 (重试)◀────────────┘
                          （先撤回 cgroup.freeze=1）       rollback_failed ◀── 撤回失败

关键语义：

* **计时从确认开始**：写入 ``cgroup.freeze=1`` 后轮询 ``cgroup.events``，
  只有读到 ``frozen 1`` 才记录 ``confirmed_at`` 并按暂停时长开始计时；
  确认超时则写回 0 撤回，票据进入 ``confirm_timeout``。
* **每组同时只受理一份申请**：``confirming/frozen/releasing/release_failed/
  rollback_failed`` 都是占用状态；解除失败时保留票据以便重试。
* **解除后如实显示**：解除只清除本组自己的冻结申请；若父组仍在冻结，
  该组 ``cgroup.events`` 仍是 ``frozen 1``，票据视图里的 ``observation``
  会显示 ``frozen_by=['ancestor:/cgdoctor-drill']``。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Settings
from .freezer import (
    DrillFreezer,
    DrillGroupError,
    DrillUnavailable,
    GroupObservation,
)

logger = logging.getLogger("cgroup_doctor")

# --- 票据状态 ---
CONFIRMING = "confirming"
FROZEN = "frozen"
RELEASING = "releasing"
RELEASED = "released"
CONFIRM_TIMEOUT = "confirm_timeout"
RELEASE_FAILED = "release_failed"
ROLLBACK_FAILED = "rollback_failed"
FAILED = "failed"

ACTIVE_STATUSES = {CONFIRMING, FROZEN, RELEASING, RELEASE_FAILED, ROLLBACK_FAILED}
RETRYABLE_STATUSES = {RELEASE_FAILED, ROLLBACK_FAILED}

MAX_TICKETS = 256
TERMINAL_RETENTION_SECONDS = 3600.0


class TicketNotFound(Exception):
    pass


class GroupBusy(Exception):
    """该组已有未结束的冻结申请。"""

    def __init__(self, group: str, ticket: str, status: str) -> None:
        super().__init__(f"组 {group} 已有冻结申请 {ticket}（状态 {status}），请先解除")
        self.group = group
        self.ticket = ticket
        self.status = status


class ReleaseNotAllowed(Exception):
    def __init__(self, ticket: str, status: str, message: str) -> None:
        super().__init__(message)
        self.ticket = ticket
        self.status = status


@dataclass
class FreezeTicket:
    group: str
    group_path: str
    pause_seconds: float
    note: str | None
    ticket: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    status: str = CONFIRMING
    created_at: str = ""
    created_monotonic: float = field(default_factory=time.monotonic)
    freeze_written_at: str | None = None
    confirmed_at: str | None = None
    confirmed_monotonic: float | None = None
    deadline_monotonic: float | None = None
    deadline_at: str | None = None
    released_at: str | None = None
    release_reason: str | None = None
    release_error: str | None = None
    release_attempts: int = 0
    early_release_requested: bool = False
    last_observation: GroupObservation | None = None
    task: asyncio.Task | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    # 派生字段
    @property
    def deadline_iso(self) -> str | None:
        return self.deadline_at

    def remaining_seconds(self) -> float | None:
        if self.deadline_monotonic is None or self.status != FROZEN:
            return None
        return max(0.0, self.deadline_monotonic - time.monotonic())


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _iso_add(iso: str, seconds: float) -> str:
    base = datetime.fromisoformat(iso)
    from datetime import timedelta

    return (base + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class DrillManager:
    """票据生命周期管理；每个票据一个后台 asyncio 任务。"""

    def __init__(self, settings: Settings, freezer: DrillFreezer | None = None) -> None:
        self.settings = settings
        self.freezer = freezer or DrillFreezer(settings)
        self._tickets: dict[str, FreezeTicket] = {}
        self._tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()

    # -- 公共查询 ---------------------------------------------------------
    def list_tickets(self) -> list[FreezeTicket]:
        return sorted(self._tickets.values(), key=lambda t: t.created_monotonic, reverse=True)

    def get_ticket(self, ticket: str) -> FreezeTicket | None:
        return self._tickets.get(ticket)

    def active_ticket_for(self, group: str) -> FreezeTicket | None:
        for t in self._tickets.values():
            if t.group == group and t.status in ACTIVE_STATUSES:
                return t
        return None

    # -- 创建 -------------------------------------------------------------
    async def create(self, group: str, pause_seconds: float, note: str | None) -> FreezeTicket:
        self._prune()
        async with self._lock:
            active = self.active_ticket_for(group)
            if active is not None:
                raise GroupBusy(group, active.ticket, active.status)
            ticket = FreezeTicket(
                group=group,
                group_path=self.freezer.spec(group).path,
                pause_seconds=pause_seconds,
                note=note,
                created_at=_now_iso(),
            )
            self._tickets[ticket.ticket] = ticket

        # 写入冻结申请（线程池，避免阻塞事件循环）
        try:
            await asyncio.to_thread(self.freezer.write_freeze, group, True)
        except DrillGroupError as exc:
            ticket.status = FAILED
            ticket.release_error = str(exc)
            raise DrillGroupError(f"提交冻结失败：{exc}") from exc
        except DrillUnavailable:
            ticket.status = FAILED
            raise
        ticket.freeze_written_at = _now_iso()

        task = asyncio.create_task(self._run(ticket))
        ticket.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        logger.info(
            "freeze ticket %s group=%s pause=%.1fs status=%s",
            ticket.ticket,
            group,
            pause_seconds,
            ticket.status,
        )
        return ticket

    async def _run(self, ticket: FreezeTicket) -> None:
        try:
            await self._wait_confirmation(ticket)
            if ticket.status != FROZEN:
                return

            if ticket.early_release_requested:
                await self._release(ticket, reason="early_release")
                return

            # 计时起点 = confirmed_at；到期（或提前解除信号）即解除。
            assert ticket.deadline_monotonic is not None
            while True:
                if ticket.early_release_requested:
                    await self._release(ticket, reason="early_release")
                    return
                remaining = ticket.deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    break
                ticket.wake.clear()
                # clear 之后再次检查，避免“清除-登记”之间丢失提前解除信号。
                if ticket.early_release_requested:
                    await self._release(ticket, reason="early_release")
                    return
                try:
                    await asyncio.wait_for(ticket.wake.wait(), timeout=remaining)
                    await self._release(ticket, reason="early_release")
                    return
                except asyncio.TimeoutError:
                    continue
            await self._release(ticket, reason="expired")
        except DrillUnavailable as exc:
            ticket.status = FAILED
            ticket.release_error = str(exc)
            logger.warning("ticket %s drill unavailable: %s", ticket.ticket, exc)
        except asyncio.CancelledError:
            # 服务关闭/会话取消时尽量撤回自己的冻结，避免残留；撤回结果写回票据。
            logger.warning("ticket %s task cancelled; attempting rollback", ticket.ticket)
            if ticket.status in (CONFIRMING, FROZEN, RELEASING):
                try:
                    await asyncio.to_thread(
                        self.freezer.write_freeze, ticket.group, False
                    )
                    ticket.status = RELEASED
                    ticket.release_reason = "shutdown_rollback"
                    ticket.released_at = _now_iso()
                except Exception as exc:  # noqa: BLE001
                    ticket.status = ROLLBACK_FAILED
                    ticket.release_error = f"关闭时撤回冻结失败：{exc}"
                    logger.exception(
                        "ticket %s rollback on shutdown failed", ticket.ticket
                    )
            raise
        except Exception as exc:  # noqa: BLE001 - 任何意外落到票据状态
            logger.exception("ticket %s crashed", ticket.ticket)
            ticket.status = FAILED
            ticket.release_error = f"{type(exc).__name__}: {exc}"

    # -- 确认 / 计时 -------------------------------------------------------
    async def _wait_confirmation(self, ticket: FreezeTicket) -> None:
        """轮询 cgroup.events，直到 frozen=1 或确认超时。"""
        timeout = self.settings.drill_confirm_timeout_seconds
        poll = self.settings.drill_poll_interval_seconds
        deadline = time.monotonic() + timeout
        last_error: str | None = None

        while True:
            try:
                obs = await asyncio.to_thread(self.freezer.observe, ticket.group)
                ticket.last_observation = obs
                if obs.events.available and obs.events.frozen == 1:
                    ticket.status = FROZEN
                    ticket.confirmed_at = _now_iso()
                    ticket.confirmed_monotonic = time.monotonic()
                    ticket.deadline_monotonic = (
                        ticket.confirmed_monotonic + ticket.pause_seconds
                    )
                    ticket.deadline_at = _iso_add(
                        ticket.confirmed_at, ticket.pause_seconds
                    )
                    logger.info(
                        "ticket %s confirmed frozen at %s, auto-release in %.1fs",
                        ticket.ticket,
                        ticket.confirmed_at,
                        ticket.pause_seconds,
                    )
                    return
                if not obs.events.available:
                    last_error = obs.events.error
            except OSError as exc:  # 读取 events 的意外错误也按未确认处理
                last_error = str(exc)

            if time.monotonic() >= deadline:
                await self._rollback_confirmation_timeout(ticket, last_error)
                return
            await asyncio.sleep(poll)

    async def _rollback_confirmation_timeout(
        self, ticket: FreezeTicket, last_error: str | None
    ) -> None:
        ticket.status = CONFIRM_TIMEOUT
        ticket.release_reason = "confirmation_timeout"
        ticket.release_error = (
            f"在 {self.settings.drill_confirm_timeout_seconds:g}s 内未从 cgroup.events "
            f"读到 frozen 1，已撤回 cgroup.freeze=1"
        )
        if last_error:
            ticket.release_error += f"（读取异常：{last_error}）"
        logger.warning("ticket %s confirmation timeout: %s", ticket.ticket, ticket.release_error)
        try:
            await self._write_unfreeze(ticket)
        except DrillGroupError as exc:
            # 撤回失败：必须保留票据，允许重试解除
            ticket.status = ROLLBACK_FAILED
            ticket.release_error = (
                f"确认超时后撤回冻结失败：{exc}。请查询实际状态后重试解除"
            )
            logger.error("ticket %s rollback failed: %s", ticket.ticket, exc)
            return

        try:
            ticket.last_observation = await asyncio.to_thread(
                self.freezer.observe, ticket.group
            )
        except Exception:  # noqa: BLE001
            pass

    # -- 解除 -------------------------------------------------------------
    async def _write_unfreeze(self, ticket: FreezeTicket) -> None:
        ticket.release_attempts += 1
        await asyncio.to_thread(self.freezer.write_freeze, ticket.group, False)

    async def _release(self, ticket: FreezeTicket, reason: str) -> None:
        """执行解除：写 freeze=0，并轮询确认本组自身冻结标记已清除。"""
        ticket.status = RELEASING
        ticket.release_reason = reason
        ticket.release_error = None
        try:
            await self._write_unfreeze(ticket)
        except DrillGroupError as exc:
            ticket.status = RELEASE_FAILED
            ticket.release_error = f"解除冻结失败（{reason}）：{exc}"
            logger.error("ticket %s release failed: %s", ticket.ticket, exc)
            return

        # 写成功后确认本组自身 cgroup.freeze 已归零；只要内核接受了写入，
        # 本组自身就不再冻结。父组仍冻结时 events.frozen 仍为 1，这是预期的。
        poll = self.settings.drill_poll_interval_seconds
        deadline = time.monotonic() + self.settings.drill_release_timeout_seconds
        try:
            while True:
                flag = await asyncio.to_thread(self.freezer.read_self_flag, ticket.group)
                if flag == 0:
                    break
                if time.monotonic() >= deadline:
                    raise DrillGroupError(
                        "写入 cgroup.freeze=0 后未读回 0，解除结果无法确认"
                    )
                await asyncio.sleep(poll)
        except DrillGroupError as exc:
            ticket.status = RELEASE_FAILED
            ticket.release_error = f"解除冻结确认失败（{reason}）：{exc}"
            logger.error("ticket %s release verification failed: %s", ticket.ticket, exc)
            return

        ticket.status = RELEASED
        ticket.released_at = _now_iso()
        logger.info(
            "ticket %s released group=%s reason=%s",
            ticket.ticket,
            ticket.group,
            reason,
        )
        try:
            ticket.last_observation = await asyncio.to_thread(
                self.freezer.observe, ticket.group
            )
        except Exception:  # noqa: BLE001
            pass

    # -- 外部操作 ---------------------------------------------------------
    async def request_early_release(self, ticket_id: str) -> FreezeTicket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise TicketNotFound(ticket_id)
        if ticket.status == CONFIRMING:
            # 还没确认：登记提前解除意愿，确认后立即解除；确认超时则撤回。
            ticket.early_release_requested = True
            return ticket
        if ticket.status != FROZEN:
            raise ReleaseNotAllowed(
                ticket_id,
                ticket.status,
                f"票据当前状态为 {ticket.status}，只有 confirming/frozen 可提前解除；"
                "解除失败的票据请调用重试解除接口",
            )
        ticket.early_release_requested = True
        ticket.wake.set()
        return ticket

    async def retry_release(self, ticket_id: str) -> FreezeTicket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise TicketNotFound(ticket_id)
        if ticket.status not in RETRYABLE_STATUSES:
            raise ReleaseNotAllowed(
                ticket_id,
                ticket.status,
                f"票据当前状态为 {ticket.status}，只有 release_failed/rollback_failed "
                "需要重试解除",
            )
        # 重试走当前事件循环上的同一个后台任务：唤醒后重新执行解除。
        ticket.release_error = None
        ticket.release_reason = "retry_release"
        ticket.status = RELEASING
        try:
            await self._write_unfreeze(ticket)
        except DrillGroupError as exc:
            ticket.status = RELEASE_FAILED
            ticket.release_error = f"重试解除失败：{exc}"
            logger.error("ticket %s retry release failed: %s", ticket.ticket, exc)
            return ticket

        poll = self.settings.drill_poll_interval_seconds
        deadline = time.monotonic() + self.settings.drill_release_timeout_seconds
        while True:
            try:
                flag = await asyncio.to_thread(self.freezer.read_self_flag, ticket.group)
            except DrillGroupError as exc:
                ticket.status = RELEASE_FAILED
                ticket.release_error = f"重试解除后读取 cgroup.freeze 失败：{exc}"
                return ticket
            if flag == 0:
                break
            if time.monotonic() >= deadline:
                ticket.status = RELEASE_FAILED
                ticket.release_error = "重试解除后未读回 cgroup.freeze=0，无法确认"
                return ticket
            await asyncio.sleep(poll)
        ticket.status = RELEASED
        ticket.released_at = _now_iso()
        try:
            ticket.last_observation = await asyncio.to_thread(
                self.freezer.observe, ticket.group
            )
        except Exception:  # noqa: BLE001
            pass
        return ticket

    # -- 视图 -------------------------------------------------------------
    async def ticket_view(self, ticket: FreezeTicket):
        from .schemas import FreezeRequestView, FreezeGroupView

        try:
            obs = await asyncio.to_thread(self.freezer.observe, ticket.group)
        except Exception as exc:  # noqa: BLE001
            logger.warning("observe ticket %s failed: %s", ticket.ticket, exc)
            obs = ticket.last_observation
        if obs is None:
            # 极端兜底：构造一个不存在的观察
            from .freezer import EventsSnapshot, GroupObservation

            obs = GroupObservation(
                spec=self.freezer.spec(ticket.group),
                exists=False,
                self_freeze_flag=None,
                events=EventsSnapshot(available=False, error="无法观测"),
                effective_state="unknown",
                frozen_by=[],
                pending_confirmation=False,
                error="无法观测",
            )
        active = self.active_ticket_for(ticket.group)
        observation: FreezeGroupView = self.freezer.to_view(
            obs, active_ticket=active.ticket if active else None
        )
        return FreezeRequestView(
            ticket=ticket.ticket,
            group=ticket.group,  # type: ignore[arg-type]
            group_path=ticket.group_path,
            pause_seconds=ticket.pause_seconds,
            note=ticket.note,
            status=ticket.status,  # type: ignore[arg-type]
            created_at=ticket.created_at,
            freeze_written_at=ticket.freeze_written_at,
            confirmed_at=ticket.confirmed_at,
            deadline_at=ticket.deadline_at,
            released_at=ticket.released_at,
            remaining_seconds=ticket.remaining_seconds(),
            release_reason=ticket.release_reason,
            release_error=ticket.release_error,
            release_attempts=ticket.release_attempts,
            observation=observation,
            confirm_timeout_seconds=self.settings.drill_confirm_timeout_seconds,
            release_timeout_seconds=self.settings.drill_release_timeout_seconds,
        )

    async def groups_view(self):
        from .schemas import DrillGroupsView

        try:
            await asyncio.to_thread(self.freezer.ensure_groups)
        except DrillUnavailable as exc:
            return DrillGroupsView(
                enabled=self.settings.drill_enabled,
                available=False,
                error=str(exc),
                parent_path=self.freezer.spec("parent").path,
                groups=[],
            )
        groups = []
        for group in ("parent", "child-a", "child-b"):
            active = self.active_ticket_for(group)
            obs = await asyncio.to_thread(self.freezer.observe, group)
            if active is not None:
                active_obs = await asyncio.to_thread(self.freezer.observe, group)
                groups.append(
                    self.freezer.to_view(active_obs, active_ticket=active.ticket)
                )
            else:
                groups.append(self.freezer.to_view(obs))
        return DrillGroupsView(
            enabled=True,
            available=True,
            parent_path=self.freezer.spec("parent").path,
            groups=groups,
        )

    # -- 清理 -------------------------------------------------------------
    def _prune(self) -> None:
        now = time.monotonic()
        stale = [
            tid
            for tid, t in self._tickets.items()
            if t.status not in ACTIVE_STATUSES
            and now - t.created_monotonic > TERMINAL_RETENTION_SECONDS
        ]
        for tid in stale:
            self._tickets.pop(tid, None)
        if len(self._tickets) > MAX_TICKETS:
            ordered = sorted(self._tickets.values(), key=lambda t: t.created_monotonic)
            for t in ordered[: len(self._tickets) - MAX_TICKETS]:
                if t.status not in ACTIVE_STATUSES:
                    self._tickets.pop(t.ticket, None)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
