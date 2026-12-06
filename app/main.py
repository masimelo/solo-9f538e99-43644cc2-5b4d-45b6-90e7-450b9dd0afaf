"""cgroup-doctor：Linux cgroup v2 CPU 限流逐级诊断服务。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
文档：``/docs``（Swagger UI），在 ``POST /api/diagnostics`` 中按宿主 PID
与采样间隔发起实测，再轮询会话结果。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import cgroup as cg
from .config import Settings, load_settings
from .drills import (
    DrillManager,
    GroupBusy,
    ReleaseNotAllowed,
    TicketNotFound,
)
from .engine import sample_to_view
from .freezer import DrillGroupError, DrillUnavailable, spillover_hint
from .procfs import CgroupV2PathMissingError, ProcessNotFoundError
from .sampler import take_sample
from .schemas import (
    DiagnosisRequest,
    DrillGroupsView,
    FreezeCreateRequest,
    FreezeListItem,
    FreezeRequestView,
    HealthView,
    SessionListItem,
    SessionView,
)
from .sessions import SessionManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("cgroup_doctor")

API_DESCRIPTION = """
## cgroup v2 CPU 限流逐级诊断

值班场景：容器响应变慢时，按**宿主 PID** 找到进程所在的 cgroup v2 组，
沿层级向上逐级读取内核提供的 **`cpu.max` 配额** 与 **`cpu.stat.nr_throttled`
新增限流次数**，定位限流发生在哪一级。

### 使用流程（可直接在 /docs 操作）

1. 在宿主机上确认目标进程的宿主 PID（`ps -ef`，或 `cat /proc/<pid>/cgroup`
   看到 `0::/...` 路径）。
2. 调用 `POST /api/diagnostics`，填入 `pid` 与 `interval_seconds`（建议 5~15）。
   - 服务端立即完成**第 1 次采样**并返回 `session_id`；
   - 后台等待间隔后自动完成**第 2 次采样**并比对。
3. 轮询 `GET /api/diagnostics/{session_id}`：
   - `waiting_second_sample`：第二次采样进行中，**此时可随时发起其他诊断**；
   - `completed`：两次身份/配额一致，`report` 给出逐级差值与限流级别；
   - `retest_required`：两次采样在进程身份、所属组或任一级组的身份
     （cgroup 目录 inode）/配额上对不上，请按 `report.mismatches` 提示重测。

### 口径说明

- 每一级的 `throttle_count` 是窗口内 `nr_throttled` 的差值（被限流的周期数）。
- cgroup v2 的 `cpu.stat` 按**整组递归**统计：祖先组计数包含其下所有子组与
  全部进程，不只目标 PID；报告中每一级都带 `count_scope=cgroup_whole_group`
  与中文说明。
- 组身份使用 cgroup 目录的 `(st_dev, st_ino)`：**同名组删除重建后路径不变、
  inode 改变**，会被一致性校验捕获。

### 演练冻结（cgroup v2 freezer）

服务只创建并操作自己的一个父组 `/cgdoctor-drill` 和两个子组
（`pause-a` / `pause-b`），每组同时只受理一份冻结申请：

1. `POST /api/drill/freezes`：选择组（`parent` / `child-a` / `child-b`）并
   填入暂停时长，返回申请编号 `ticket`。
   - 服务写入该组 `cgroup.freeze=1` 后轮询 `cgroup.events`，**读到 `frozen 1`
     才开始计时**；确认超时（默认 5 秒）则写回 0 撤回，状态 `confirm_timeout`。
   - 确认后按暂停时长计时，**到期自动解除**。
2. `GET /api/drill/freezes/{ticket}`：凭编号查询票据与**实时实际状态**。
3. `POST /api/drill/freezes/{ticket}/release`：提前解除（只清除本组自己的冻结）。
4. 解除失败时状态为 `release_failed`，`release_error` 给出原因，
   `observation` 给出实际冻结状态；排除原因后
   `POST /api/drill/freezes/{ticket}/retry-release` 重试。
5. `GET /api/drill/groups`：查看三个组的本组 `cgroup.freeze` 与实际
   `cgroup.events.frozen`（父组冻结时子组会显示 frozen 1，`frozen_by`
   标出 `self` 或 `ancestor:<path>`）。

> 父组解除后，仍在自己暂停期的子组持续冻结，其余子组恢复；子组先解除时，
> 若父组仍在冻结，查询结果照实显示为冻结（来源为祖先）。

### Docker Compose

```bash
docker compose up --build -d cgroup-doctor
# 诊断样例（仅祖先组限流 + 同名组重建）：
docker compose --profile demo run --rm demo-lab
# 演练冻结样例（暂停、交错解除、到期自动解除、失败重试）：
docker compose --profile freeze run --rm freeze-lab
```
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    manager = SessionManager(settings)
    drill_manager = DrillManager(settings)
    # 启动时若启用演练冻结，立即确保三个专用组存在（失败则 API 返回 503，
    # 不影响诊断功能）。
    if settings.drill_enabled:
        try:
            drill_manager.freezer.ensure_groups()
        except DrillUnavailable as exc:
            logger.warning("drill groups unavailable at startup: %s", exc)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 关闭时取消所有仍在等待的会话/票据任务（票据任务被取消时会尝试撤回冻结）。
        yield
        await manager.aclose()
        await drill_manager.aclose()

    app = FastAPI(
        title="cgroup-doctor · cgroup v2 CPU 限流诊断",
        version="1.0.0",
        description=API_DESCRIPTION,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.sessions = manager
    app.state.drills = drill_manager

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get(
        "/healthz",
        response_model=HealthView,
        tags=["运维"],
        summary="健康检查与 cgroup v2 根探测",
    )
    async def healthz() -> HealthView:
        controllers = cg.read_text(f"{settings.cgroup_root}/cgroup.controllers")
        fs_type = cg.cgroup_fs_type(settings.cgroup_root)
        return HealthView(
            status="ok",
            service="cgroup-doctor",
            cgroup_root=settings.cgroup_root,
            proc_root=settings.proc_root,
            cgroup_v2_root_detected=cg.is_cgroup_v2_root(settings.cgroup_root),
            cgroup2_magic=(fs_type == "cgroup2") if fs_type is not None else None,
            cgroup_controllers=controllers,
        )

    @app.get(
        "/api/pids/{pid}/cgroup-tree",
        tags=["探测"],
        summary="单次预览：读取某宿主 PID 的 cgroup 链与当前配额/计数（不做双采样）",
    )
    async def inspect_pid(pid: int) -> dict:
        if pid <= 0:
            raise HTTPException(status_code=422, detail={"code": "invalid_pid", "message": "pid 必须为正整数"})
        try:
            sample = await asyncio.to_thread(take_sample, settings, pid)
        except ProcessNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"code": "process_not_found", "message": str(exc)}) from exc
        except CgroupV2PathMissingError as exc:
            raise HTTPException(status_code=409, detail={"code": "cgroup_v2_missing", "message": str(exc)}) from exc
        return sample_to_view(sample).model_dump()

    @app.post(
        "/api/diagnostics",
        response_model=SessionView,
        status_code=201,
        tags=["诊断会话"],
        summary="发起双采样诊断：立即采样第 1 次，间隔后自动采样第 2 次并比对",
    )
    async def create_diagnosis(req: DiagnosisRequest) -> SessionView:
        try:
            settings.validate_interval(req.interval_seconds)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "interval_out_of_range",
                    "message": str(exc),
                    "min": settings.min_interval,
                    "max": settings.max_interval,
                },
            ) from exc

        try:
            session = await manager.create(req.pid, req.interval_seconds, req.note)
        except ProcessNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail={"code": "process_not_found", "message": str(exc)}
            ) from exc
        except CgroupV2PathMissingError as exc:
            raise HTTPException(
                status_code=409, detail={"code": "cgroup_v2_missing", "message": str(exc)}
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=429, detail={"code": "too_many_sessions", "message": str(exc)}
            ) from exc
        return session.to_view()

    @app.get(
        "/api/diagnostics",
        response_model=list[SessionListItem],
        tags=["诊断会话"],
        summary="列出最近的诊断会话（新的在前）",
    )
    async def list_diagnostics() -> list[SessionListItem]:
        return [
            SessionListItem(
                session_id=s.session_id,
                status=s.status,
                pid=s.pid,
                interval_seconds=s.interval,
                created_at=s.created_at,
                retest_required=s.report.retest_required if s.report else False,
                primary_level=s.report.primary_level if s.report else None,
            )
            for s in manager.list_sessions()
        ]

    @app.get(
        "/api/diagnostics/{session_id}",
        response_model=SessionView,
        tags=["诊断会话"],
        summary="查询会话状态与报告（轮询此接口等待第二次采样）",
    )
    async def get_diagnosis(session_id: str) -> SessionView:
        session = manager.get(session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "session_not_found", "message": f"会话 {session_id} 不存在"},
            )
        return session.to_view()

    @app.post(
        "/api/diagnostics/{session_id}/cancel",
        response_model=SessionView,
        tags=["诊断会话"],
        summary="取消仍在等待第二次采样的会话",
    )
    async def cancel_diagnosis(session_id: str) -> SessionView:
        session = await manager.cancel(session_id)
        if session is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "session_not_found", "message": f"会话 {session_id} 不存在"},
            )
        return session.to_view()

    # -----------------------------------------------------------------
    # 演练冻结（cgroup v2 freezer）路由
    # -----------------------------------------------------------------
    def _drill_error(exc: Exception) -> HTTPException:
        if isinstance(exc, DrillUnavailable):
            return HTTPException(
                status_code=503,
                detail={"code": "drill_unavailable", "message": str(exc)},
            )
        if isinstance(exc, DrillGroupError):
            return HTTPException(
                status_code=500,
                detail={"code": "drill_group_error", "message": str(exc)},
            )
        return HTTPException(
            status_code=500,
            detail={"code": "drill_error", "message": str(exc)},
        )

    @app.get(
        "/api/drill/groups",
        response_model=DrillGroupsView,
        tags=["演练冻结"],
        summary="查看演练父组与两个子组的实际冻结状态",
        description=(
            "返回服务自己创建的父组与两个子组的 ``cgroup.freeze``（本组申请标记）与 "
            "``cgroup.events.frozen``（实际生效状态）。" + spillover_hint()
        ),
    )
    async def drill_groups() -> DrillGroupsView:
        return await drill_manager.groups_view()

    @app.get(
        "/api/drill/freezes",
        response_model=list[FreezeListItem],
        tags=["演练冻结"],
        summary="列出冻结申请（新的在前）",
    )
    async def list_freezes() -> list[FreezeListItem]:
        return [
            FreezeListItem(
                ticket=t.ticket,
                group=t.group,  # type: ignore[arg-type]
                status=t.status,
                pause_seconds=t.pause_seconds,
                created_at=t.created_at,
                deadline_at=t.deadline_at,
                remaining_seconds=t.remaining_seconds(),
                release_error=t.release_error,
            )
            for t in drill_manager.list_tickets()
        ]

    @app.post(
        "/api/drill/freezes",
        response_model=FreezeRequestView,
        status_code=201,
        tags=["演练冻结"],
        summary="暂停演练组：写入 cgroup.freeze=1，确认冻结后开始计时，到期自动解除",
        description=(
            "选择父组或子组并填入暂停时长。服务立即写入该组的 ``cgroup.freeze=1``，"
            "然后轮询 ``cgroup.events``；**只有读到 frozen 1 才记录 confirmed_at 并"
            "开始计时**。确认超时则写回 0 撤回，票据状态 ``confirm_timeout``。"
            "同一组同时只受理一份申请，重复提交返回 409。"
            "凭返回的 ``ticket`` 可查询或提前解除。"
        ),
    )
    async def create_freeze(req: FreezeCreateRequest) -> FreezeRequestView:
        try:
            pause = settings.validate_pause(req.pause_seconds)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "pause_out_of_range",
                    "message": str(exc),
                    "min": settings.drill_min_pause_seconds,
                    "max": settings.drill_max_pause_seconds,
                },
            ) from exc
        try:
            ticket = await drill_manager.create(req.group, pause, req.note)
        except GroupBusy as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "group_busy",
                    "message": str(exc),
                    "group": exc.group,
                    "ticket": exc.ticket,
                    "status": exc.status,
                },
            ) from exc
        except (DrillUnavailable, DrillGroupError) as exc:
            raise _drill_error(exc) from exc
        return await drill_manager.ticket_view(ticket)

    @app.get(
        "/api/drill/freezes/{ticket}",
        response_model=FreezeRequestView,
        tags=["演练冻结"],
        summary="凭编号查询冻结申请与实时实际状态",
        description=(
            "返回票据状态、确认/计时/到期时间，并附带该组**当前** observation："
            "包括 cgroup.events.frozen、cgroup.freeze、冻结来源 frozen_by、"
            "剩余时间和（若解除失败）失败原因。"
        ),
    )
    async def get_freeze(ticket: str) -> FreezeRequestView:
        found = drill_manager.get_ticket(ticket)
        if found is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "ticket_not_found", "message": f"冻结申请 {ticket} 不存在"},
            )
        return await drill_manager.ticket_view(found)

    @app.post(
        "/api/drill/freezes/{ticket}/release",
        response_model=FreezeRequestView,
        tags=["演练冻结"],
        summary="凭编号提前解除冻结",
        description=(
            "提前解除只清除该组自己的冻结申请。若父组仍在冻结，该子组会继续处于"
            "实际冻结（observation.effective_state=frozen，frozen_by 含祖先组），"
            "这是内核的真实状态。confirming 中的票据登记解除意愿，确认后立即解除。"
        ),
    )
    async def release_freeze(ticket: str) -> FreezeRequestView:
        try:
            found = await drill_manager.request_early_release(ticket)
        except TicketNotFound as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "ticket_not_found", "message": f"冻结申请 {ticket} 不存在"},
            ) from exc
        except ReleaseNotAllowed as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "release_not_allowed", "message": str(exc)},
            ) from exc
        return await drill_manager.ticket_view(found)

    @app.post(
        "/api/drill/freezes/{ticket}/retry-release",
        response_model=FreezeRequestView,
        tags=["演练冻结"],
        summary="解除失败后重试（先查实际状态与失败原因，再重试）",
        description=(
            "仅对 release_failed / rollback_failed 票据有效。重试会重新写入该组"
            "cgroup.freeze=0 并读回确认；仍失败则保留票据与新的失败原因，可再次重试。"
        ),
    )
    async def retry_release_freeze(ticket: str) -> FreezeRequestView:
        try:
            found = await drill_manager.retry_release(ticket)
        except TicketNotFound as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "ticket_not_found", "message": f"冻结申请 {ticket} 不存在"},
            ) from exc
        except ReleaseNotAllowed as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "release_not_allowed", "message": str(exc)},
            ) from exc
        return await drill_manager.ticket_view(found)

    return app


# 供 `uvicorn app.main:app` 使用的默认应用（读取环境变量配置）。
app = create_app()
