# cgroup-doctor · Linux cgroup v2 CPU 限流逐级诊断 + 演练冻结

容器响应变慢时，值班员需要回答一个问题：**目标进程所在 cgroup 链上，到底是哪一级
的 CPU 配额触发了内核限流？** 本项目用 FastAPI 实现一个 cgroup v2 诊断服务：在
Swagger UI（`/docs`）中填入**宿主 PID** 和**采样间隔**发起实测，服务立即采集
第 1 次样本，等待间隔后自动采集第 2 次样本，沿进程所在组**自叶子向根逐级**
返回内核提供的：

- `cpu.max` 配额（并折算为等效 CPU 核数）；
- `cpu.stat.nr_throttled` 等计数的**窗口新增差值**（新增限流次数、限流周期占比、
  被限流时长增量）；
- 每一级的组身份 `(path, st_dev, st_ino)`。

并对两次采样做一致性校验：进程身份（PID + `starttime`）、进程所属组、链上**每一级**
组的身份（inode）与配额（`cpu.max` 原始指纹）任一对不上，就返回
`retest_required` 与逐条 mismatch，明确提示**重测**。

同时，/docs 还提供**演练冻结**：服务只创建并操作自己的 cgroup v2 父组
`/cgdoctor-drill` 与两个子组，值班员可选择父组或子组、填入暂停时长，凭编号查询或
提前解除。冻结以 `cgroup.events` 的 `frozen 1` 确认后才开始计时；到期自动解除；
父/子组交错解除时按内核真实状态显示。详见第 3 节。

> 口径提醒：cgroup v2 的 `cpu.stat` 由内核按 cgroup 层级递归维护，**祖先组的
> `nr_throttled` 是整组统计**——包含该组下所有子组与全部进程，不只目标 PID。
> 报告中每一级都带 `count_scope=cgroup_whole_group` 与中文说明。

---

## 1. 工作流程

```
值班员在 /docs 填 pid + interval_seconds
        │
        ▼
POST /api/diagnostics
   ├─ 立即采样 #1：/proc/<宿主pid>/{stat,cgroup} + 逐级 cpu.max/cpu.stat + 目录 inode
   └─ 创建独立 asyncio 会话，后台 asyncio.sleep(interval)
        │
        │  等待期间事件循环照常服务其他请求（可并发发起任意多个诊断）
        ▼
   采样 #2（同样的逐级读取）
        │
        ▼
   一致性比对（进程 / 所属组 / 每级身份 inode / 每级配额 / 链深度 / 计数单调性）
        │
        ├─ 全部一致 → status=completed：逐级差值 + 限流定位 + 处置建议
        └─ 任一不一致 → status=retest_required：mismatches 明细 + 重测建议
```

轮询 `GET /api/diagnostics/{session_id}` 即可拿到进度与报告；`GET /api/diagnostics`
列出最近会话；`POST /api/diagnostics/{id}/cancel` 可取消等待中的会话。

另有只读预览接口 `GET /api/pids/{pid}/cgroup-tree`，发起双采样前可先确认 PID 归属
与当前配额/计数。

---

## 2. 快速开始（Docker Compose）

要求宿主机使用 **cgroup v2 统一层级**：

```bash
stat -fc %T /sys/fs/cgroup        # 输出 cgroup2fs
```

> cgroup v1/混合层级不在支持范围：接口只认 `/proc/<pid>/cgroup` 中的 `0::` 条目，
> 缺失时返回 409 `cgroup_v2_missing`。

启动服务：

```bash
docker compose up --build -d cgroup-doctor
docker compose ps
curl -s http://localhost:8000/healthz | python3 -m json.tool
```

打开 **http://localhost:8000/docs**：

1. 先在宿主机确认目标进程的**宿主 PID**，例如：
   ```bash
   ps -ef | grep <容器内进程名>
   cat /proc/<PID>/cgroup        # 应看到 0::/... 形式的 cgroup v2 路径
   ```
2. 在 `POST /api/diagnostics` 的 “Try it out” 中填入：
   ```json
   { "pid": 12345, "interval_seconds": 8.0, "note": "订单容器变慢" }
   ```
   （`interval_seconds` 建议 5~15 秒；服务端默认允许 1~300 秒，可用环境变量调整。）
3. Execute 后拿到 `session_id`，用 `GET /api/diagnostics/{session_id}` 轮询
   （在 /docs 里直接 Execute 即可），直到 `status` 变为：
   - `completed`：查看 `report.levels`（叶子在前）与 `report.summary`；
   - `retest_required`：按 `report.mismatches[].message` 核对变化后重新发起会话。
4. 演练冻结（同一 `/docs` 页面的「演练冻结」分组）：
   - `GET /api/drill/groups` 先看父组/两个子组的实际冻结状态；
   - `POST /api/drill/freezes` 选择 `parent`/`child-a`/`child-b` 与暂停时长
     （如 `{"group":"child-a","pause_seconds":30}`），记下返回的 `ticket`；
   - `GET /api/drill/freezes/{ticket}` 凭编号查询（含实际 `cgroup.events`）；
   - `POST /api/drill/freezes/{ticket}/release` 提前解除；
     解除失败时可查 `release_error` 后调用 `.../retry-release`。

部署拓扑（见 `docker-compose.yml`）：

- `cgroup-doctor` 服务以非 root 用户运行，`cgroupns: host`，挂载宿主
  `/sys/fs/cgroup → /host/sys/fs/cgroup`（读写，演练冻结只在自己创建的
  `/cgdoctor-drill` 三个组内写）与宿主 `/proc → /host/proc`（只读），
  通过 `CGROUP_ROOT` / `PROC_ROOT` 指向挂载点——因此 /docs 里填的就是**宿主 PID**，
  读到的 cgroup 路径与宿主 cgroup 根一一对应；诊断路径仍只读；
- 端口映射 `8000:8000`，带 `/healthz` 健康检查；
- 若不需要演练冻结，可把该挂载改回 `:ro` 并设 `DRILL_ENABLED=false`，
  诊断功能不受影响。

停止：`docker compose down`。

---

## 3. 样例演示

### 3.1 诊断样例（两个规定场景）

一键运行内置演示（特权 `demo-lab` 容器会在宿主 cgroup v2 上**真实创建层级、
制造限流、重建同名组**，并通过 compose 网络调用 API 自动断言）：

```bash
docker compose up --build -d cgroup-doctor      # 若已启动可省略
docker compose --profile demo run --rm demo-lab
```

演示结束自动清理 `cgdoctor-demo-*` cgroup；退出码 0 表示全部断言通过。

### 场景 A：仅祖先组限流

```
/sys/fs/cgroup/cgdoctor-demo-ancestor/            cpu.max = 100000 100000  (1 核)
/sys/fs/cgroup/cgdoctor-demo-ancestor/worker/     cpu.max = max 100000      (不限额)
        └─ demo/burn_cpu.py --workers 4 运行在 worker 组
```

4 个忙等进程的需求超过祖先组 1 核配额，而叶子组没有配额。预期 API 报告：

- 会话 `completed`，两次采样身份/配额全部一致；
- `worker`（depth=0，进程所在组）`throttle_count = 0`；
- `cgdoctor-demo-ancestor`（depth=1，祖先组）`throttle_count > 0`，
  `primary_level` 指向祖先；
- 报告明确写出“限流由祖先组配额触发，祖先计数为整组口径”；
- 演示脚本还会直接读内核 `cpu.stat` 做交叉验证（祖先 `nr_throttled` 真实增长）。

这正是值班场景的核心结论：**只看容器自身 cgroup 会漏掉祖先/上层 slice 的配额。**

### 场景 B：同名组重建

```
cgdoctor-demo-rebuild/app/   第一次：inode=X，cpu.max=100000 100000，目标进程 P 在内
```

第一个诊断会话（间隔 8s）的两次采样之间，演示脚本执行：

1. 把进程树迁移到临时组 `hold`；
2. 删除旧 `app`；
3. 用**相同名字**重建 `app`（新 inode=Y），写回**完全相同**的 `cpu.max`；
4. 把**同一个进程**（PID 与 starttime 均不变）移回新 `app`。

预期：

- S1 返回 `status=retest_required`，mismatches 含
  `group_identity_changed`：`(path=/cgdoctor-demo-rebuild/app, ino X → Y)`；
- **不**报 `process_identity_changed`、**不**报 `quota_changed`——证明 inode
  身份校验能识破“同名组重建”这一路径名陷阱；
- 随后对重建后的新组发起 S2 复测（间隔 4s），得到 `completed` 且新 app 级
  `throttle_count > 0`，即“按提示重测后拿到有效诊断”。

> 裸机（root + cgroup v2、已装依赖）也可运行等价脚本：
> `sudo bash scripts/host_demo.sh`（自动起本地 uvicorn 并运行诊断与演练冻结
> 两个样例）；遗留组可用 `sudo bash scripts/cleanup_demo_cgroups.sh` /
> `sudo bash scripts/cleanup_drill_cgroups.sh` 清理。

### 3.2 演练冻结样例（延迟确认 / 父子组交错解除 / 失败重试）

```bash
docker compose up --build -d cgroup-doctor
docker compose --profile freeze run --rm freeze-lab
```

`freeze-lab`（特权、`pid: host`、rw cgroup 挂载）会在服务自己创建的
`/cgdoctor-drill` 父组与两个子组里各放一个 CPU 忙等观察进程
（`demo/freeze_probe.py`，启动时自移入该组），再通过 `/api/drill` 接口断言：

1. **父组 + 子组交错解除**：申请父组与子组 A 暂停（长时间）→ 子组 B 未申请但
   实际冻结（`frozen_by=[ancestor:/cgdoctor-drill]`，观察进程 utime 停滞）→
   提前解除父组 → 子组 B 恢复、子组 A 仍在暂停期（`frozen_by=[self]`，持续冻结）
   → 解除子组 A 后恢复；
2. **子组先解除、父组仍冻结**：解除子组 B 自己的申请后，`cgroup.events` 仍为
   `frozen 1`，票据查询照实显示 `effective_state=frozen` 且来源为祖先；
3. **确认后计时、到期自动解除**：短暂停票据 `remaining_seconds` 不超过申请时长，
   到期后 `release_reason=expired`，观察进程恢复；
4. **解除失败可查、可重试**：把子组 A 的 `cgroup.freeze` 临时 chmod 444，
   提前解除进入 `release_failed`，`release_error` 给出 Permission denied，
   `observation` 显示仍 `frozen` 且 `self_freeze_flag=1`；恢复可写后
   `retry-release` 成功（`release_attempts>=2`）；
5. **每组一份申请**：同组第二份申请返回 409 `group_busy`，并带占用它的 `ticket`。

退出码 0 表示全部断言通过。同一套 `demo/freeze_scenario.py` 在无 Docker 环境可经
`make freeze-fixture` 运行（模拟 freezer + SIGSTOP 观察进程）。

---

## 4. 不依赖 Docker 的自测

本仓库自带多层自动化验证（开发/CI 可用）：

```bash
make install          # 或 pip install -r requirements-dev.txt
make test             # 35 个 pytest：读取解析、比对引擎、路由/并发/重建、演练冻结
make demo-fixture     # 临时假 cgroup/proc + 真实 uvicorn，诊断场景（20 项断言）
make freeze-fixture   # 模拟 freezer + SIGSTOP 观察进程，演练冻结场景（22 项断言）
make real-check       # 对已在 8000 运行的服务做真实内核采样（启动 6 worker 烧负载）
```

- `scripts/fixture_selftest.py` 用临时目录模拟 cgroup v2 文件接口与 `/proc`，
  后台线程模拟内核推进 `cpu.stat`，并真实执行同名重建，然后启动真实 uvicorn、
  经 HTTP 验证两个诊断场景、并发与演练冻结接口时序（39 项断言）；完整输出见
  `examples/demo-fixture-transcript.txt`。
- `scripts/freeze_demo_fixture.py` 在临时目录模拟父组/子组的
  `cgroup.freeze`/`cgroup.events`，并对组内观察进程发 SIGSTOP/SIGCONT，然后运行
  与 Docker 版完全相同的 `demo/freeze_scenario.py`（22 项断言）；记录见
  `examples/freeze-demo-transcript.txt`。
- `scripts/real_sampling_check.py` 启动真实 `demo/burn_cpu.py`，对真实宿主 PID
  发起诊断。本仓库交付环境中的实测结果（根组 `cpu.max=200000/100000` 即 2 核、
  6 个忙等 worker）：8 秒窗口内根级 `nr_throttled` 差值 **80**、
  `nr_periods` 差值 80、限流周期占比 1.0，报告存档于
  `examples/sample-report-real.json`。
- 本沙箱的 `/sys/fs/cgroup` 为只读、无 CAP_SYS_ADMIN、seccomp 禁止 unshare，
  因此无法创建真实 cgroup，也无法对真实内核验证 freezer 写路径；真实内核的
  冻结行为由 `docker compose --profile freeze run --rm freeze-lab` 在目标宿主补验。

---

## 5. API 速览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/docs` | Swagger UI（主要操作入口） |
| `GET` | `/openapi.json` | OpenAPI 描述 |
| `GET` | `/healthz` | 健康检查 + cgroup v2 根探测（控制器/文件系统类型） |
| `GET` | `/api/pids/{pid}/cgroup-tree` | 单次预览链上各级配额与当前计数 |
| `POST` | `/api/diagnostics` | 创建双采样会话 `{pid, interval_seconds, note?}`，返回 201 与样本 1 |
| `GET` | `/api/diagnostics` | 最近会话列表 |
| `GET` | `/api/diagnostics/{id}` | 会话状态 + 样本 1/2 + 报告 |
| `POST` | `/api/diagnostics/{id}/cancel` | 取消等待中的会话 |
| `GET` | `/api/drill/groups` | 演练父组/两个子组的本组冻结标记与实际冻结状态 |
| `POST` | `/api/drill/freezes` | 暂停演练组 `{group, pause_seconds, note?}`，返回 201 与 `ticket` |
| `GET` | `/api/drill/freezes` | 冻结申请列表（新的在前） |
| `GET` | `/api/drill/freezes/{ticket}` | 凭编号查询票据 + 实时 `cgroup.events`/失败原因 |
| `POST` | `/api/drill/freezes/{ticket}/release` | 提前解除（只清除本组自己的冻结） |
| `POST` | `/api/drill/freezes/{ticket}/retry-release` | 解除失败后重试 |

会话状态机：`waiting_second_sample → completed | retest_required | failed | cancelled`。

冻结票据状态机：

```
confirming ──读 events.frozen=1──▶ frozen ──到期/提前解除──▶ released
    │                                │
    └─确认超时：写回 freeze=0──▶ confirm_timeout   └─写失败──▶ release_failed ──重试──▶ released
                                          └─撤回失败──▶ rollback_failed ──重试──▶ released
```

- `confirming/frozen/releasing/release_failed/rollback_failed` 占用该组；
  `released/confirm_timeout` 不占用；
- `deadline_at = confirmed_at + pause_seconds`（**计时从 events 确认开始**）；
- `observation` 是查询时的实时组状态：`effective_state` 取
  `cgroup.events.frozen`，`frozen_by` 列出 `self` / `ancestor:<path>`。

`report.mismatches[].code` 取值：

| code | 含义 |
|---|---|
| `process_identity_changed` | 两次采样 PID 相同但 `starttime` 不同（PID 回收/进程重建） |
| `process_identity_unreadable` | 无法解析 starttime，身份无法确认 |
| `second_sample_failed` | 第 2 次采样时 PID/cgroup 已不可读（进程窗口内消失） |
| `hierarchy_depth_changed` | cgroup 链级数变化（进程被迁移/层级重建） |
| `group_path_changed` | 同深度级别的路径发生变化 |
| `group_identity_changed` | 某级 `(dev, ino)` 变化（**同名组重建**的核心信号） |
| `group_identity_unreadable` | 组目录 stat 失败 |
| `quota_changed` | 某级 `cpu.max` 原始内容变化 |
| `counter_regression` | 同一身份下计数差值为负（数据异常/重建） |

`report.levels[]` 为叶子→根顺序，关键字段：`depth`、`role`
（`process_group`/`ancestor`/`root`）、`path`、`dev/ino`、`quota`
（`raw/quota_us/period_us/effective_cpus/unlimited`）、
`counters_first/second`、`delta`、`throttle_count`（= `delta.nr_throttled`，
即新增限流次数）、`throttled_period_ratio`、`throttled_in_window`、
`count_scope`、`accounting_note`。

---

## 6. 配置项（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `CGROUP_ROOT` | `/sys/fs/cgroup` | cgroup v2 根目录；Compose 中为 `/host/sys/fs/cgroup` |
| `PROC_ROOT` | `/proc` | proc 根目录；Compose 中为 `/host/proc` |
| `SAMPLE_MIN_INTERVAL` | `1` | 允许的最小采样间隔（秒） |
| `SAMPLE_MAX_INTERVAL` | `300` | 允许的最大采样间隔（秒） |
| `SESSION_TTL_SECONDS` | `1800` | 已结束会话在内存中的保留时间 |
| `MAX_SESSIONS` | `64` | 同时保留的会话上限 |
| `DRILL_ENABLED` | `false` | 是否启用演练冻结（需 cgroup v2 根可写）；Compose 中为 `true` |
| `DRILL_PARENT_PATH` | `/cgdoctor-drill` | 服务**自己创建**的演练父组路径 |
| `DRILL_MIN_PAUSE_SECONDS` | `1` | 允许的最小暂停时长（秒） |
| `DRILL_MAX_PAUSE_SECONDS` | `3600` | 允许的最大暂停时长（秒） |
| `DRILL_CONFIRM_TIMEOUT_SECONDS` | `5` | 写入 freeze=1 后等待 `cgroup.events` 确认的上限，超时撤回 |
| `DRILL_RELEASE_TIMEOUT_SECONDS` | `3` | 写 freeze=0 后读回确认的上限 |
| `DRILL_POLL_INTERVAL_SECONDS` | `0.2` | 确认/解除的轮询间隔 |

诊断会话与冻结票据保存在进程内存，重启后清空（重启时会对未结束的票据尝试撤回
自己的冻结）；诊断只读宿主文件系统；冻结只写自己创建的三个组的
`cgroup.freeze`，不触碰宿主其他 cgroup。

---

## 7. 目录结构

```
.
├── app/                    # FastAPI 服务
│   ├── main.py             # 路由、/docs、应用工厂
│   ├── config.py           # 环境变量配置
│   ├── schemas.py          # Pydantic 模型（OpenAPI 来源）
│   ├── cgroup.py           # cgroup v2 读取：链/身份 inode/cpu.max/cpu.stat
│   ├── procfs.py           # /proc/<pid> 身份与 0:: cgroup 路径
│   ├── sampler.py           # 单次完整采样
│   ├── engine.py           # 双采样比对、mismatch、限流定位与中文结论
│   ├── sessions.py         # 异步会话管理器（并发、TTL、取消）
│   ├── freezer.py          # 演练组创建/观测、cgroup.freeze / cgroup.events 读写
│   └── drills.py           # 冻结票据状态机（确认计时、到期/提前解除、失败重试）
├── demo/
│   ├── burn_cpu.py         # 标准库 CPU 忙等负载（可自移入指定 cgroup）
│   ├── lab_scenario.py     # Docker/裸机诊断样例编排与断言（两个场景）
│   ├── freeze_probe.py     # 演练冻结观察进程（CPU 忙等，可自移入组）
│   └── freeze_scenario.py  # 演练冻结样例编排与断言（暂停/交错解除/失败重试）
├── scripts/
│   ├── host_demo.sh              # 裸机 root 一键演示（诊断 + 演练冻结）
│   ├── cleanup_demo_cgroups.sh    # 清理 cgdoctor-demo-* 组
│   ├── cleanup_drill_cgroups.sh   # 清理 /cgdoctor-drill 父组/子组
│   ├── fixture_selftest.py       # 假 cgroup 端到端自测（39 项断言）
│   ├── freeze_demo_fixture.py    # 模拟 freezer 的演练冻结端到端自测（22 项断言）
│   └── real_sampling_check.py    # 真实内核采样自检
├── tests/                  # pytest 套件（35 项）
├── examples/               # 真实报告样例与演示记录
├── docs/SELFTEST.md        # 自测记录（已验证证据）
├── Dockerfile
├── docker-compose.yml      # cgroup-doctor + demo-lab + freeze-lab
├── requirements.txt / requirements-dev.txt
└── Makefile
```

---

## 8. 实现状态与验证说明

### 已实现

- FastAPI 服务与中文 Swagger `/docs`（含字段说明、默认间隔、示例）、`/redoc`、
  `/openapi.json`、`/healthz`；
- 按宿主 PID（`PROC_ROOT` 可指向宿主 proc 挂载）解析进程身份与 cgroup v2 路径，
  沿链叶子→根逐级读取 `cpu.max` 配额（含核数折算）与 `cpu.stat`
  （`nr_throttled`/`nr_periods`/`throttled_usec` 等差值），并附带
  `cpu.stat.local`（若内核提供）；
- 双采样异步会话：创建即取样本 1，后台间隔后取样本 2；会话互相独立、文件 IO
  走线程池，等待期间可并发发起其他诊断；支持列表、轮询、取消、TTL 清理；
- 五类一致性校验（进程身份、所属组、每级路径/inode 身份、每级配额、链深度/计数
  单调性），任一不符返回 `retest_required` 与结构化 mismatch 和重测建议；
- 限流定位结论：标出所有窗口内新增限流的级别、主限流级（限流次数最多），并对
  “仅祖先组限流”给出专门的中文解释；每一级标注整组统计口径；
- 演练冻结：只创建并操作自己的父组 `/cgdoctor-drill` + 两个子组；写入
  `cgroup.freeze=1` 后轮询 `cgroup.events`，**确认 `frozen 1` 才开始计时**，
  超时撤回；到期自动解除；提前解除；同一组只受理一份申请；解除失败返回
  原因和实际状态并可重试；组视图按 `cgroup.events` 如实显示父子组交错状态；
- Docker Compose：`cgroup-doctor`（非 root、`cgroupns: host`、健康检查；
  诊断读路径、演练冻结只写自己的三个组）、`demo-lab`（`--profile demo`）与
  `freeze-lab`（`--profile freeze`）；
- 两个诊断样例 + 一个演练冻结样例的完整自动化：仅祖先组限流（含内核原始计数
  交叉验证）、同名组重建（同路径同配额、inode X→Y、S1 提示重测 + S2 复测成功）、
  冻结的延迟确认/父子组交错解除/到期自动解除/失败重试；
- 测试与自测：35 个 pytest 用例、两组 fixture 端到端共 61 项断言、真实内核
  采样自检、shell/YAML/Python 语法校验。

### 已验证（在交付沙箱内真实执行）

- `pytest tests/`：**35 passed**（其中 11 个为演练冻结：确认计时、确认超时撤回、
  父组先解除、子组先解除、到期自动解除、解除失败重试、组占用 409、参数校验等）；
- `scripts/fixture_selftest.py`（真实 uvicorn + HTTP + 模拟 cgroup 接口）：
  **39/39 通过**，含诊断 20 项与演练冻结时序 19 项，
  输出见 `examples/demo-fixture-transcript.txt`；
- `scripts/freeze_demo_fixture.py`（模拟 freezer + SIGSTOP 观察进程，运行与
  Docker 版相同的 `demo/freeze_scenario.py`）：**22/22 通过**，记录见
  `examples/freeze-demo-transcript.txt`；
- `scripts/real_sampling_check.py --require-throttle` 对本机真实 cgroup v2 根
  （`cpu.max=200000 100000`）运行 6 个忙等 worker：8 秒窗口根级
  `nr_throttled` 真实增长 **80**、`nr_periods` +80、占比 1.0，会话
  `completed`，并发短会话在主会话等待期间正常完成；报告见
  `examples/sample-report-real.json`；
- `docker-compose.yml` 通过 YAML 解析与服务/配置核对；shell 脚本通过 `bash -n`；
  全部 Python 通过 `compileall`；
- 本沙箱**没有 Docker 运行时、cgroupfs 只读且无 CAP_SYS_ADMIN、seccomp 禁止
  unshare**，因此未能在此实际执行 `docker compose`、在真实宿主 cgroup 上跑
  `demo-lab` / `freeze-lab`，也**未能对真实内核的 `cgroup.freeze` 写路径做实测**；
  该路径的等价逻辑已由 fixture 端到端测试（同一套 API 契约与场景断言）和真实
  根组采样覆盖，`demo/lab_scenario.py`、`demo/freeze_scenario.py` 仅使用标准库
  且通过 `--help`/编译检查。

### 待补 / 建议后续

- 在具备 Docker + cgroup v2 的真实 Linux 宿主上执行
  `docker compose up --build -d cgroup-doctor &&
   docker compose --profile demo run --rm demo-lab &&
   docker compose --profile freeze run --rm freeze-lab`
  做一次最终验收（预期所有场景 PASS；不同内核版本 `cpu.stat` 字段可能有差异，
  解析已按缺失键容错）；
- 真实内核实测确认三点：冻结确认时延（`cgroup.events.frozen` 置位时间）、
  父组冻结对子组 `cgroup.events` 的传播、以及 `cgroup.freeze` 写失败/恢复
  场景（当前失败路径用只读文件模拟）；
- 多实例/持久化：当前会话与冻结票据存内存，重启丢失；如需审计可加
  SQLite/Redis 与报告留存（`examples/runtime/` 已是落盘示例的雏形）；
- 冻结票据目前只在服务自己创建的三个演练组内生效，若将来需要支持更多演练组，
  可扩展 `DRILL_CHILDREN` 与 `GroupSpec`；也应考虑跨实例的组占用互斥；
- 可补充 Prometheus 指标端点（各级 throttle delta）与 WebSocket 推送；
- 若目标环境是 Docker Desktop（VM 内 cgroup）或 rootless Docker，宿主路径挂载
  语义可能不同，需按实际 cgroup 根调整 `CGROUP_ROOT/PROC_ROOT`。

---

## 9. 常见问题

**Q：返回 409 `cgroup_v2_missing`？**
A：目标 PID 的 `/proc/<pid>/cgroup` 没有 `0::` 行，说明宿主是 cgroup v1/混合
层级，或 `PROC_ROOT` 挂载指向了容器自身 proc 而非宿主 proc。确认 compose 的
`/proc:/host/proc:ro` 与 `PROC_ROOT=/host/proc`。

**Q：会话一直 `waiting_second_sample`？**
A：正常——第二次采样在 `interval_seconds` 后执行；请按间隔 + 数秒超时轮询。
服务重启会丢失内存会话（404），重新发起即可。

**Q：报告说 `retest_required` 但我没动过 cgroup？**
A：查看 `mismatches`：若为 `process_identity_changed`，通常是目标容器/PID 在
窗口内重启（PID 复用）；若为 `group_identity_changed`，是 cgroup 被重建
（常见于容器 restart 复用同名 cgroup 路径）；若为 `quota_changed`，是
cpu.max 在窗口内被调整。请在负载与容器稳定后重新发起会话。

**Q：为什么祖先组限流次数看起来比目标进程的负载“大”？**
A：祖先 `cpu.stat` 是整组递归口径，包含该组内所有容器/进程的贡献；这正是
“沿组向上逐级定位”的意义——限流配额设在某一级时，计数也累积在那一级。

**Q：演练冻结接口返回 503 `drill_unavailable`？**
A：服务未设置 `DRILL_ENABLED=true`，或 `CGROUP_ROOT` 不可写（Compose 默认把宿主
cgroup 以 `:rw` 挂到 `/host/sys/fs/cgroup`）。可用 `GET /api/drill/groups` 查看
`available` 与 `error`；诊断功能不受影响。

**Q：冻结票据 `confirm_timeout` 是什么意思？**
A：写入 `cgroup.freeze=1` 后，在 `DRILL_CONFIRM_TIMEOUT_SECONDS`（默认 5 秒）内
没有从 `cgroup.events` 读到 `frozen 1`。服务已写回 `cgroup.freeze=0` 撤回，
**没有开始计时**；可检查组内是否已有任务/内核是否支持 freezer 后重新申请。

**Q：子组票据已 `released`，为什么查询仍显示 `frozen 1`？**
A：这是内核真实状态。`released` 只表示该子组**自己的**冻结申请已清除；若父组仍在
暂停期，子组仍被祖先冻结，`observation.effective_state=frozen`、
`frozen_by=["ancestor:/cgdoctor-drill"]`。等父组到期/被解除后自然恢复。

**Q：解除失败怎么办？**
A：票据状态为 `release_failed`/`rollback_failed` 且保留占用。先看
`release_error` 与 `observation`（实际冻结状态、`self_freeze_flag`），排除原因
（如挂载只读、权限）后调用 `POST /api/drill/freezes/{ticket}/retry-release`。
