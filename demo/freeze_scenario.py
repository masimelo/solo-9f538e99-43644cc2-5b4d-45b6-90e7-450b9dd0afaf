#!/usr/bin/env python3
"""演练冻结样例演示（在 Docker Compose 的 privileged `demo-lab` 服务中运行）。

演示内容（全部通过真实 HTTP 调用 cgroup-doctor 的 /api/drill 接口）：

1. 在演练父组 `/cgdoctor-drill` 与两个子组中放一个可冻结的忙等观察进程
   （``demo/freeze_probe.py``）。父组不启用 cpu 控制器（避免共享配额干扰
   诊断演示）。
2. **父组 + 子组交错解除**：
   - 申请暂停父组（时间足够长），再申请暂停子组 A；
   - 检查：子组 B 没有自己的申请，但 `cgroup.events.frozen=1`，来源为祖先；
   - 提前解除父组 -> 子组 B 恢复（thawed），子组 A 仍在自己的暂停期（frozen，
     来源仅 self），观察进程的 CPU 时间在子组 A 冻结期间不再增长；
   - 解除子组 A -> 恢复。
3. **子组先解除、父组仍冻结**：申请父组与子组 B，解除子组 B 后，父组仍在
   暂停期，票据视图仍如实显示 `frozen 1`（`frozen_by` 含祖先组）。
4. **到期自动解除**：申请一个短暂停，等待服务在确认冻结后计时到点自动解除，
   观察进程恢复运行。
5. **解除失败与重试**：把子组 A 的 `cgroup.freeze` 临时设为只读（chmod 444），
   提前解除会失败；查询票据可看到失败原因与实际仍冻结状态；恢复可写后调用
   `retry-release` 成功。
6. 结束后解除所有本演示创建且仍处于暂停的票据，等待自动恢复。

要求：容器 privileged、共享宿主 cgroup 命名空间，且 cgroup v2 根可写。
退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROBE_SCRIPT = HERE / "freeze_probe.py"

DRILL_PARENT = os.environ.get("DRILL_PARENT_PATH", "/cgdoctor-drill")
CHILD_NAMES = ("pause-a", "pause-b")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_request(method: str, base_url: str, path: str, payload: dict | None = None,
                 timeout: float = 10.0):
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return exc.code, parsed


def wait_health(base_url: str, timeout: float = 40.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            status, body = http_request("GET", base_url, "/healthz", timeout=5)
            if status == 200 and isinstance(body, dict):
                return body
        except (urllib.error.URLError, OSError) as exc:
            last = exc
        time.sleep(0.5)
    raise RuntimeError(f"API 在 {timeout}s 内未就绪: {last}")


def create_freeze(base_url: str, group: str, pause: float, note: str) -> dict:
    status, body = http_request(
        "POST", base_url, "/api/drill/freezes",
        {"group": group, "pause_seconds": pause, "note": note},
    )
    if status not in (200, 201):
        raise RuntimeError(f"创建冻结申请失败 HTTP {status}: {json.dumps(body, ensure_ascii=False)}")
    return body


def get_ticket(base_url: str, ticket: str) -> dict:
    status, body = http_request("GET", base_url, f"/api/drill/freezes/{ticket}")
    if status != 200:
        raise RuntimeError(f"查询冻结申请 {ticket} 失败 HTTP {status}: {body}")
    return body


def wait_ticket(base_url: str, ticket: str, predicate, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = get_ticket(base_url, ticket)
        if predicate(last):
            return last
        time.sleep(0.2)
    raise TimeoutError(f"冻结申请 {ticket} 未达到预期状态: {json.dumps(last, ensure_ascii=False)}")


def groups(base_url: str) -> dict[str, dict]:
    _, body = http_request("GET", base_url, "/api/drill/groups")
    return {g["group"]: g for g in body.get("groups", [])}


# --------------------------------------------------------------------------- #
# 观察进程：冻结时 CPU 时间不增长
# --------------------------------------------------------------------------- #
class Probe:
    def __init__(self, cgroup_dir: str) -> None:
        self.cgroup_dir = cgroup_dir
        self.log_path = Path("/tmp") / f"cgdoctor-freeze-probe-{os.getpid()}.log"
        log_handle = open(self.log_path, "wb")  # noqa: SIM115
        self.proc = subprocess.Popen(
            [sys.executable, str(PROBE_SCRIPT), "--cgroup", cgroup_dir],
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            cwd=str(HERE.parent),
        )
        log_handle.close()

    def cpu_utime(self) -> int:
        with open(f"/proc/{self.proc.pid}/stat", "r", encoding="utf-8") as handle:
            data = handle.read()
        after = data[data.rfind(")") + 2 :].split()
        return int(after[11])  # 字段 14 utime -> 下标 11

    def state(self) -> str:
        with open(f"/proc/{self.proc.pid}/stat", "r", encoding="utf-8") as handle:
            data = handle.read()
        after = data[data.rfind(")") + 2 :].split()
        return after[0]

    def cpu_stalled(self, window: float = 0.8) -> bool:
        first = self.cpu_utime()
        time.sleep(window)
        return self.cpu_utime() == first

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                os.kill(self.proc.pid, signal.SIGCONT)
            except OSError:
                pass
            self.proc.kill()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


class Checks:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        if ok:
            self.passed += 1
        else:
            self.failed += 1
        return ok


# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="cgroup-doctor 演练冻结演示")
    parser.add_argument("--base-url", default=os.environ.get("API_BASE", "http://cgroup-doctor:8000"))
    parser.add_argument("--root", default=os.environ.get("CGROUP_ROOT", "/sys/fs/cgroup"))
    parser.add_argument("--long-pause", type=float,
                        default=float(os.environ.get("DRILL_DEMO_LONG_PAUSE", "20")))
    parser.add_argument("--short-pause", type=float,
                        default=float(os.environ.get("DRILL_DEMO_SHORT_PAUSE", "4")))
    args = parser.parse_args(argv)

    print("=" * 78)
    print("cgroup-doctor 演练冻结演示：延迟确认、父子组交错解除、失败重试")
    print(f"API={args.base_url}  CGROUP_ROOT={args.root}")
    print(f"Swagger UI: {args.base_url}/docs  →  /api/drill/freezes")
    print("=" * 78)

    health = wait_health(args.base_url)
    print(f"[preflight] /healthz cgroup_root={health.get('cgroup_root')}")
    if not health.get("cgroup_v2_root_detected"):
        print("[preflight][FATAL] CGROUP_ROOT 下没有 cgroup.controllers；请检查挂载")
        return 2

    parent_dir = os.path.join(args.root, DRILL_PARENT.strip("/"))
    child_dirs = {
        "child-a": os.path.join(parent_dir, CHILD_NAMES[0]),
        "child-b": os.path.join(parent_dir, CHILD_NAMES[1]),
    }
    # 服务启动时已创建演练组（DRILL_ENABLED=true）。再确认一次目录可写。
    for path in [parent_dir, *child_dirs.values()]:
        if not os.path.isdir(path):
            print(f"[preflight][FATAL] 演练组 {path} 不存在；请确认服务已以 "
                  "DRILL_ENABLED=true 启动并挂载了可写 cgroup v2 根")
            return 2
    try:
        with open(os.path.join(child_dirs["child-a"], "cgroup.freeze"), "w",
                  encoding="utf-8") as handle:
            handle.write("0")
    except OSError as exc:
        print(f"[preflight][FATAL] 子组 cgroup.freeze 不可写（{exc}）；demo-lab 需要 "
              "privileged 且把宿主 cgroup v2 以 rw 挂载")
        return 2

    checks = Checks()
    probes: dict[str, Probe] = {}
    active_tickets: list[tuple[str, str]] = []  # (ticket, group)
    restorer: list[tuple[str, str, int]] = []  # chmod 恢复
    try:
        _, g = http_request("GET", args.base_url, "/api/drill/groups")
        checks.check("演练组可用且初始解冻",
                     g.get("available") is True
                     and all(item["effective_state"] == "thawed" for item in g["groups"]),
                     f"{[i['effective_state'] for i in g.get('groups', [])]}")

        for group, path in child_dirs.items():
            probes[group] = Probe(path)
        time.sleep(1.5)
        for group, probe in probes.items():
            checks.check(f"{group} 观察进程正常消耗 CPU",
                         probe.cpu_utime() > 0 and not probe.cpu_stalled(0.4),
                         f"utime={probe.cpu_utime()} state={probe.state()}")

        # ---------------- 1. 父组 + 子组交错解除 ----------------
        print("\n=== 1. 父组冻结 -> 子组 A 冻结 -> 父组提前解除 ===")
        parent = create_freeze(args.base_url, "parent", args.long_pause, "lab-parent")
        active_tickets.append((parent["ticket"], "parent"))
        pv = wait_ticket(args.base_url, parent["ticket"],
                         lambda b: b["status"] == "frozen", timeout=15)
        checks.check("父组已确认冻结并开始计时",
                     pv["status"] == "frozen" and pv["confirmed_at"] and pv["deadline_at"],
                     f"confirmed={pv['confirmed_at']} deadline={pv['deadline_at']}")

        child_a = create_freeze(args.base_url, "child-a", args.long_pause, "lab-child-a")
        active_tickets.append((child_a["ticket"], "child-a"))
        wait_ticket(args.base_url, child_a["ticket"], lambda b: b["status"] == "frozen",
                    timeout=15)
        time.sleep(1.0)
        checks.check("父组冻结传播到子组 B（B 无自己的申请，events.frozen=1）",
                     probes["child-b"].cpu_stalled(0.8),
                     f"child-b utime 停滞，state={probes['child-b'].state()}")
        gv = groups(args.base_url)
        checks.check("组视图如实标注子组 B 的冻结来源为祖先",
                     gv["child-b"]["self_freeze_flag"] == 0
                     and gv["child-b"]["effective_state"] == "frozen"
                     and gv["child-b"]["frozen_by"] == [f"ancestor:{DRILL_PARENT}"],
                     f"from={gv['child-b']['frozen_by']}")

        status, _ = http_request("POST", args.base_url,
                                 f"/api/drill/freezes/{parent['ticket']}/release")
        parent_done = wait_ticket(args.base_url, parent["ticket"],
                                  lambda b: b["status"] == "released", timeout=15)
        active_tickets.remove((parent["ticket"], "parent"))
        checks.check("父组提前解除成功",
                     status == 200 and parent_done["release_reason"] == "early_release",
                     f"reason={parent_done['release_reason']}")
        checks.check("父组解除后子组 B 的实际冻结解除且观察进程恢复",
                     gv_wait_thawed(args.base_url, "child-b")
                     and not probes["child-b"].cpu_stalled(0.8),
                     f"state={probes['child-b'].state()} utime={probes['child-b'].cpu_utime()}")

        child_a_now = get_ticket(args.base_url, child_a["ticket"])
        checks.check("仍在暂停期的子组 A 持续冻结（仅来源 self）",
                     child_a_now["status"] == "frozen"
                     and child_a_now["observation"]["effective_state"] == "frozen"
                     and child_a_now["observation"]["frozen_by"] == ["self"]
                     and probes["child-a"].cpu_stalled(0.8),
                     f"from={child_a_now['observation']['frozen_by']} "
                     f"state={probes['child-a'].state()}")

        http_request("POST", args.base_url, f"/api/drill/freezes/{child_a['ticket']}/release")
        child_a_done = wait_ticket(args.base_url, child_a["ticket"],
                                   lambda b: b["status"] == "released", timeout=15)
        active_tickets.remove((child_a["ticket"], "child-a"))
        checks.check("子组 A 解除后观察进程恢复",
                     not probes["child-a"].cpu_stalled(0.8)
                     and gv_wait_thawed(args.base_url, "child-a"),
                     f"state={probes['child-a'].state()}")

        # ---------------- 2. 子组先解除、父组仍冻结 ----------------
        print("\n=== 2. 子组 B 先解除，父组仍冻结：如实显示 frozen ===")
        parent2 = create_freeze(args.base_url, "parent", args.long_pause, "lab-parent2")
        active_tickets.append((parent2["ticket"], "parent"))
        wait_ticket(args.base_url, parent2["ticket"],
                    lambda b: b["status"] == "frozen", timeout=15)
        child_b = create_freeze(args.base_url, "child-b", args.long_pause, "lab-child-b2")
        active_tickets.append((child_b["ticket"], "child-b"))
        wait_ticket(args.base_url, child_b["ticket"], lambda b: b["status"] == "frozen",
                    timeout=15)
        http_request("POST", args.base_url, f"/api/drill/freezes/{child_b['ticket']}/release")
        child_b_done = wait_ticket(args.base_url, child_b["ticket"],
                                   lambda b: b["status"] == "released", timeout=15)
        active_tickets.remove((child_b["ticket"], "child-b"))
        checks.check("子组 B 自己的冻结申请已解除（freeze=0）",
                     child_b_done["observation"]["self_freeze_flag"] == 0)
        time.sleep(0.5)
        child_b_now = get_ticket(args.base_url, child_b["ticket"])
        checks.check("父组仍冻结时子组 B 如实显示 frozen 1 且来源为祖先",
                     child_b_now["observation"]["events"]["frozen"] == 1
                     and child_b_now["observation"]["effective_state"] == "frozen"
                     and child_b_now["observation"]["frozen_by"] == [f"ancestor:{DRILL_PARENT}"]
                     and probes["child-b"].cpu_stalled(0.8),
                     f"events={child_b_now['observation']['events']} "
                     f"from={child_b_now['observation']['frozen_by']}")
        http_request("POST", args.base_url,
                     f"/api/drill/freezes/{parent2['ticket']}/release")
        wait_ticket(args.base_url, parent2["ticket"], lambda b: b["status"] == "released",
                    timeout=15)
        active_tickets.remove((parent2["ticket"], "parent"))
        checks.check("父组解除后子组 B 恢复", not probes["child-b"].cpu_stalled(0.8),
                     f"state={probes['child-b'].state()}")

        # ---------------- 3. 确认延迟 + 计时到点自动解除 ----------------
        print("\n=== 3. 确认后才开始计时，到期自动解除 ===")
        short = create_freeze(args.base_url, "child-a",
                              args.short_pause, "lab-short")
        active_tickets.append((short["ticket"], "child-a"))
        sv = wait_ticket(args.base_url, short["ticket"],
                         lambda b: b["status"] == "frozen", timeout=15)
        checks.check("短暂停票据已确认冻结",
                     sv["status"] == "frozen" and bool(sv["confirmed_at"]))
        # 验证“计时从确认开始”：剩余时间 <= 申请时长
        checks.check("剩余时间不超过申请暂停时长",
                     sv["remaining_seconds"] is not None
                     and sv["remaining_seconds"] <= args.short_pause + 0.5,
                     f"remaining={sv['remaining_seconds']} pause={args.short_pause}")
        deadline = time.monotonic() + args.short_pause + 15
        final = None
        while time.monotonic() < deadline:
            final = get_ticket(args.base_url, short["ticket"])
            if final["status"] != "frozen":
                break
            time.sleep(0.3)
        active_tickets.remove((short["ticket"], "child-a"))
        checks.check("到期后自动解除",
                     final is not None and final["status"] == "released"
                     and final["release_reason"] == "expired",
                     f"status={final and final['status']} reason={final and final.get('release_reason')}")
        checks.check("自动解除后观察进程恢复",
                     not probes["child-a"].cpu_stalled(0.8))

        # ---------------- 4. 解除失败 -> 查原因/实际状态 -> 重试 ----------------
        print("\n=== 4. 解除失败可查、可重试 ===")
        stuck = create_freeze(args.base_url, "child-a", args.long_pause, "lab-stuck")
        active_tickets.append((stuck["ticket"], "child-a"))
        wait_ticket(args.base_url, stuck["ticket"], lambda b: b["status"] == "frozen",
                    timeout=15)
        freeze_file = os.path.join(child_dirs["child-a"], "cgroup.freeze")
        try:
            os.chmod(freeze_file, 0o444)
        except OSError as exc:
            checks.check("可模拟解除失败（chmod 444）", False, str(exc))
        restorer.append((freeze_file, "cgroup.freeze", 0o644))
        http_request("POST", args.base_url, f"/api/drill/freezes/{stuck['ticket']}/release")
        failed = wait_ticket(args.base_url, stuck["ticket"],
                             lambda b: b["status"] in ("release_failed", "released"),
                             timeout=15)
        checks.check("解除失败进入 release_failed 并给出原因",
                     failed["status"] == "release_failed" and bool(failed["release_error"]),
                     (failed.get("release_error") or "")[:160])
        checks.check("失败时实际冻结状态可查（仍 frozen 且 self_freeze_flag=1）",
                     failed["observation"]["effective_state"] == "frozen"
                     and failed["observation"]["self_freeze_flag"] == 1)

        os.chmod(freeze_file, 0o644)
        restorer.pop()
        status, retried = http_request("POST", args.base_url,
                                       f"/api/drill/freezes/{stuck['ticket']}/retry-release")
        checks.check("恢复后重试解除成功",
                     status == 200 and retried["status"] == "released"
                     and retried["release_reason"] == "retry_release"
                     and retried["release_attempts"] >= 2,
                     f"status={retried.get('status')} attempts={retried.get('release_attempts')}")
        active_tickets.remove((stuck["ticket"], "child-a"))
        checks.check("重试解除后观察进程恢复", not probes["child-a"].cpu_stalled(0.8))

        # ---------------- 5. 同组重复申请 ----------------
        print("\n=== 5. 每组同时只受理一份申请 ===")
        busy = create_freeze(args.base_url, "child-b", 2.0, "lab-busy")
        active_tickets.append((busy["ticket"], "child-b"))
        wait_ticket(args.base_url, busy["ticket"], lambda b: b["status"] == "frozen",
                    timeout=15)
        status, body = http_request("POST", args.base_url, "/api/drill/freezes",
                                    {"group": "child-b", "pause_seconds": 2})
        checks.check("同组第二份申请返回 409 group_busy",
                     status == 409 and body["detail"].get("code") == "group_busy"
                     and body["detail"].get("ticket") == busy["ticket"],
                     f"http={status} detail={body.get('detail')}")
        http_request("POST", args.base_url, f"/api/drill/freezes/{busy['ticket']}/release")
        wait_ticket(args.base_url, busy["ticket"], lambda b: b["status"] == "released",
                    timeout=15)
        active_tickets.remove((busy["ticket"], "child-b"))
    except Exception as exc:  # noqa: BLE001
        print(f"[scenario][ERROR] {type(exc).__name__}: {exc}")
        checks.failed += 1
    finally:
        for ticket, group in active_tickets:
            try:
                http_request("POST", args.base_url,
                             f"/api/drill/freezes/{ticket}/release", timeout=5)
            except Exception:  # noqa: BLE001
                pass
        for path, _name, mode in restorer:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
        for probe in probes.values():
            probe.stop()

    print("\n" + "=" * 78)
    print(f"演练冻结演示结果：{checks.passed} 项通过，{checks.failed} 项失败")
    print("=" * 78)
    return 0 if checks.failed == 0 else 1


def gv_wait_thawed(base_url: str, group: str, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        gv = groups(base_url)
        if gv.get(group, {}).get("effective_state") == "thawed":
            return True
        time.sleep(0.2)
    return False


if __name__ == "__main__":
    raise SystemExit(main())
