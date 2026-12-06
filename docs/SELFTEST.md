# 自测记录（交付前核对）

时间：2026-12-06。环境：Debian 12（Python 3.11.2），Linux 7.0.0-44-generic，
cgroup v2（`/sys/fs/cgroup` 类型 `cgroup2`，根 `cpu.max = 200000 100000`，
即 2 核配额；12 核亲和性）。沙箱内**无 docker/podman 二进制、cgroupfs 以只读
挂载、进程无 CAP_SYS_ADMIN、seccomp 禁止 unshare**，因此无法在本沙箱内执行
`docker compose`、创建真实嵌套 cgroup，也**无法写真实内核的
`cgroup.freeze`**；按“真实接口采样 + 接口级模拟场景（含 freezer 语义 + SIGSTOP
观察进程）+ Compose 交付物静态核对”三层完成验证。

## 1. 单元/接口测试：35 passed

命令：`python3 -m pytest tests/ -q`

```
35 passed, 1 warning in 4.21s
```

覆盖：

- `tests/test_cgroup_reader.py`（8）：路径规范化与逐级链、`cpu.max` 解析
  （max / 核数折算 / 缺文件）、`cpu.stat` 解析、目录 inode 身份、同名重建
  inode 变化、`/proc/<pid>/stat` starttime 解析、`0::` 缺失与 PID 不存在错误；
- `tests/test_engine.py`（6）：仅祖先组限流的差值与定位、同名重建 inode
  不一致 → retest、配额变化、PID 回收（starttime 变化）、链深度变化、
  窗口无限流结论；
- `tests/test_api.py`（10）：`/healthz`（含 cgroup2 类型探测）、`/docs` 与
  OpenAPI、根路径重定向、参数校验 422、未知 PID 404、单次预览接口、
  HTTP 全链路祖先限流会话、等待窗口内重建 → retest、双会话并发不阻塞、
  取消会话；
- `tests/test_drill.py`（11）：演练组视图、确认后才开始计时、到期自动解除、
  同组第二份申请 409、**确认超时撤回**（模拟内核不置 frozen，检查未计时且
  `cgroup.freeze` 写回 0）、**父组提前解除后子组 A 持续冻结 / 子组 B 恢复**、
  **子组先解除时父组仍冻结则如实显示 frozen 且来源为祖先**、
  **解除失败（只读 cgroup.freeze）返回原因/实际状态 + 恢复后重试成功**、
  健康票据拒绝重试、暂停时长/组名校验、未启用时 503。

`tests/drill_fake.py` 在临时目录模拟 freezer：本组或任一祖先
`cgroup.freeze=1` ⇒ `cgroup.events.frozen 1`，可用 `ignore_groups` 模拟
“内核迟迟不确认”，用 `chmod 444` 模拟写失败。

## 2. 样例场景端到端（真实 uvicorn + 模拟 cgroup 文件接口）：39/39

命令：`python3 scripts/fixture_selftest.py --port 8020`
完整输出：`examples/demo-fixture-transcript.txt`（退出码 0）。

关键结果：

- 诊断场景 1（仅祖先组限流）：1.2s 窗口内
  `/cgdoctor-demo-ancestor`（配额 `100000 100000`=1 核）`nr_throttled`
  差值 11，叶子 `.../worker`（`max`）差值 0，主限流级正确定位祖先，
  整组口径说明存在；会话 `completed`。
- 诊断场景 2（同名组重建）：旧 app inode → 同名重建后新 inode，配额同为
  `100000 100000`、同一 PID/starttime；S1 `retest_required` 且 mismatch 仅含
  `group_identity_changed`；S2 复测 `completed`，新 app 窗口限流 9 次。
- 并发与错误路径：长短会话并发、404/422 与 OpenAPI 正常。
- 演练冻结时序（19 项断言）：
  - 延迟确认：模拟内核不置 frozen，票据在 0.6s 确认窗口后进入
    `confirm_timeout`，**未记录 confirmed/deadline**，`cgroup.freeze` 已写回 0，
    失败原因可查，且不占用组；
  - 父组 + 子组 A 冻结时，未申请的子组 B 实际 `frozen 1`、来源
    `["ancestor:/cgdoctor-drill"]`；子组 A 来源 `["self","ancestor:..."]`；
    父组提前解除后子组 B 恢复，子组 A 仍在暂停期持续冻结（来源仅 `self`）；
  - 子组 B 先解除后 `self_freeze_flag=0`，但父组仍冻结 ⇒ `events.frozen=1`、
    `effective_state=frozen`、来源为祖先；
  - 解除失败：`cgroup.freeze` chmod 444 后 `release_failed`，原因含
    `Permission denied`，实际状态仍冻结；恢复可写后重试成功
    （`release_attempts=2`）；
  - 同组重复申请返回 409 `group_busy` 且带占用票据编号。

## 3. 演练冻结演示（与 Docker 版同一脚本，模拟 freezer + SIGSTOP）：22/22

命令：`python3 scripts/freeze_demo_fixture.py --port 8021`
完整输出：`examples/freeze-demo-transcript.txt`（退出码 0）。

`demo/freeze_scenario.py` 与 `docker compose --profile freeze run --rm
freeze-lab` 使用的是同一份代码。模拟内核按真内核语义生成
`cgroup.events.frozen`，并对 `cgroup.procs` 中的观察进程发 SIGSTOP/SIGCONT，
因此断言到了**真实进程 CPU 时间停滞/恢复**：

- 父组冻结 ⇒ 子组 B（无自己的申请）CPU 时间停滞（`state=T`），组视图来源为祖先；
- 父组提前解除 ⇒ 子组 B 恢复（`state=R`，utime 增长），子组 A 仍停滞；
- 子组 B 先解除、父组仍冻结 ⇒ 查询如实显示 `frozen 1` + 来源祖先；
- 短暂停票据剩余时间 ≤ 申请时长，到期 `release_reason=expired` 后进程恢复；
- chmod 444 制造解除失败 ⇒ 原因可查、实际仍冻结；恢复后重试成功，进程恢复；
- 同组第二份申请 409 `group_busy`。

## 4. 真实内核采样（非模拟）

先以默认根启动服务：

```
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
GET /healthz → cgroup_v2_root_detected=true, cgroup2_magic=true,
              cgroup_controllers="cpuset cpu io memory hugetlb pids rdma misc dmem"
GET /docs   → 200，页面含 Swagger UI；/openapi.json 正常
```

再执行 `python3 scripts/real_sampling_check.py --require-throttle --interval 8 --workers 6`
（脚本自行启动 `demo/burn_cpu.py --workers 6` 真实忙等负载并以其父进程真实
PID 发起诊断）。结果（存档 `examples/sample-report-real.json`）：

- 目标 PID 444，cgroup 链 `['/']`，根目录 inode 787110，
  `cpu.max=200000 100000`（2.0 核）；
- 样本 1 `nr_throttled=84`，样本 2 `nr_throttled=164` → **窗口新增 80 次**；
  `nr_periods` 差值 80，`throttled_period_ratio=1.0`，
  `throttled_usec` 差值 32,166,973；
- 会话 `completed`，结论正确生成中文逐级报告；
- 并发短会话（sleeper PID，2s 间隔）在主会话 8s 等待期间完成，主会话当时
  仍为 `waiting_second_sample`；
- 在此之前的手工探针也确认：5 个忙等进程运行 6s 后，宿主根 `cpu.stat`
  `nr_throttled` 由 0 增至 64、`throttled_usec` 增至 18,616,391，
  证明本环境内核限流计数真实可观测、本工具读取路径正确。

> 真实内核 freezer 写路径在本沙箱不可验证：`/sys/fs/cgroup` 只读
> （`touch` 报 Read-only file system）、cgroup2 根 `cgroup.subtree_control` 为空、
> 无 CAP_SYS_ADMIN 且 seccomp 禁止 unshare。第 2/3 节用同构文件接口与真实进程
> SIGSTOP 验证了应用侧全部时序；真实内核语义需在目标宿主由 `freeze-lab` 补验。

## 5. 交付物静态核对

- `python3 -m compileall app demo scripts tests`：通过；
- `bash -n scripts/host_demo.sh scripts/cleanup_demo_cgroups.sh
  scripts/cleanup_drill_cgroups.sh`：通过；
- `docker-compose.yml`：PyYAML 解析通过，含 `cgroup-doctor`（端口 8000、
  宿主 cgroup 挂载、`/proc:/host/proc:ro`、`cgroupns: host`、healthcheck、
  `DRILL_ENABLED=true`）、`demo-lab`（`profiles: ["demo"]`、`privileged`、
  `pid: host`、`cgroupns: host`、rw cgroup 挂载、
  `depends_on: cgroup-doctor (service_healthy)`）、`freeze-lab`
  （`profiles: ["freeze"]`，同上特权/宿主 PID/rw 挂载，
  `command: demo/freeze_scenario.py`）；
- `demo/lab_scenario.py`、`demo/freeze_scenario.py`、`demo/freeze_probe.py`
  均通过 `--help`/编译检查，仅用标准库。

## 6. 尚未在本沙箱执行的验收

- 真实 Docker Engine 上的 `docker compose up --build` 与
  `docker compose --profile demo run --rm demo-lab`、
  `docker compose --profile freeze run --rm freeze-lab`（沙箱无 Docker 运行时）。
  代码路径已被第 2/3 节等价覆盖；在目标 Linux+cgroup v2 宿主上按 README
  第 2/3 节执行即可做最终验收。
- 真实内核上确认：`cgroup.events.frozen` 的确认时延、父组冻结对子组 events
  的传播、以及真实写失败/恢复路径。
