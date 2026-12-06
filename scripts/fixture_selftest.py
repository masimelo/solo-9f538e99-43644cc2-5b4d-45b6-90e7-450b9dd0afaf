#!/usr/bin/env python3
"""无 Docker / 无特权环境下的端到端自测脚本。

做法：

1. 在临时目录构造**模拟 cgroup v2 文件系统**（``cpu.max`` / ``cpu.stat`` /
   cgroup 目录 inode）与**模拟 /proc**（``<pid>/cgroup``、``<pid>/stat``）；
2. 以这些目录为 ``CGROUP_ROOT`` / ``PROC_ROOT`` 启动**真实的 uvicorn**
   （``app.main:app``）；
3. 用标准库 urllib 走真实 HTTP，复现 Docker 样例的两个诊断场景：
   - 仅祖先组限流：后台“模拟内核”推进祖先 cpu.stat，叶子不推进限流；
   - 同名组重建：在会话两次采样之间把 app 目录改名后同名重建（inode 变化）；
4. 额外验证等待期间可并发发起其他诊断；
5. 演练冻结场景（``DRILL_ENABLED=true``，同一假根上模拟 freezer 语义）：
   - 延迟确认：写入 freeze=1 后内核迟迟不置 frozen，确认超时后自动撤回；
   - 父子组交错解除：父组提前解除后，仍在暂停期的子组持续冻结、其余子组恢复；
   - 子组先解除：父组仍冻结时如实显示为冻结（frozen_by 含祖先组）；
   - 解除失败：把 cgroup.freeze 设为不可写，解除失败可查原因、恢复后可重试。

这验证的是应用全部逻辑与 HTTP 链路；真实内核的 freezer 行为由
Docker demo-lab 在真实宿主 cgroup 上补充。

用法（先装好 fastapi/uvicorn）：
    python3 scripts/fixture_selftest.py [--port 8011]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# 模拟内核：周期性推进 cpu.stat（原子替换，模拟内核写入）
# --------------------------------------------------------------------------- #
class FakeKernel:
    def __init__(self, cgdir: Path, *, throttle: bool, start_nr_periods: int = 1000) -> None:
        self.cgdir = cgdir
        self.throttle = throttle
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.counters = {
            "usage_usec": 10_000_000,
            "user_usec": 8_000_000,
            "system_usec": 2_000_000,
            "nr_periods": start_nr_periods,
            "nr_throttled": 0,
            "throttled_usec": 0,
            "nr_bursts": 0,
            "burst_usec": 0,
        }
        self._write()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _write(self) -> None:
        lines = [f"{k} {v}" for k, v in self.counters.items()]
        tmp = self.cgdir / "cpu.stat.tmp"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.cgdir / "cpu.stat")

    def _loop(self) -> None:
        while not self._stop.wait(0.1):
            with self._lock:
                # 每 100ms 一个周期；受限组几乎每个周期都被限流。
                self.counters["nr_periods"] += 1
                self.counters["usage_usec"] += 100_000
                self.counters["user_usec"] += 80_000
                self.counters["system_usec"] += 20_000
                if self.throttle:
                    self.counters["nr_throttled"] += 1
                    self.counters["throttled_usec"] += 90_000
            self._write()

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=2)


def write_cpu_max(cgdir: Path, raw: str) -> None:
    cgdir.mkdir(parents=True, exist_ok=True)
    (cgdir / "cpu.max").write_text(raw + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# 模拟 cgroup v2 freezer：freeze 标记 -> cgroup.events.frozen（含祖先继承）
# --------------------------------------------------------------------------- #
class FakeFreezerKernel:
    def __init__(self, parent_dir: Path, children: tuple[str, str]) -> None:
        self.parent_dir = parent_dir
        self.rels = {
            "parent": parent_dir,
            "child-a": parent_dir / children[0],
            "child-b": parent_dir / children[1],
        }
        self.parent_dir.parent.mkdir(parents=True, exist_ok=True)
        for path in self.rels.values():
            path.mkdir(parents=True, exist_ok=True)
            (path / "cgroup.freeze").write_text("0\n", encoding="utf-8")
            (path / "cgroup.events").write_text(
                "populated 0\nfrozen 0\n", encoding="utf-8"
            )
        self.ignore_groups: set[str] = set()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _effective(self, group: str) -> int:
        if group in self.ignore_groups:
            return 0
        targets = [group]
        if group.startswith("child"):
            targets.append("parent")
        for target in targets:
            if target in self.ignore_groups:
                continue
            try:
                flag = int(
                    (self.rels[target] / "cgroup.freeze").read_text().strip()
                )
            except (OSError, ValueError):
                continue
            if flag == 1:
                return 1
        return 0

    def _loop(self) -> None:
        while not self._stop.wait(0.02):
            for group, path in self.rels.items():
                try:
                    frozen = self._effective(group)
                    (path / "cgroup.events").write_text(
                        f"populated 0\nfrozen {frozen}\n", encoding="utf-8"
                    )
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=2)

    def events_frozen(self, group: str) -> int:
        raw = (self.rels[group] / "cgroup.events").read_text()
        for line in raw.splitlines():
            if line.startswith("frozen "):
                return int(line.split()[1])
        return -1

    def wait_until(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False


def write_fake_proc(proc_root: Path, pid: int, cg_path: str, starttime: int, comm: str) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cgroup").write_text(f"0::{cg_path}\n", encoding="utf-8")
    fields = ["R"] + ["0"] * 49  # /proc/<pid>/stat 字段 3..52
    fields[19] = str(starttime)  # 字段 22 starttime -> 下标 19
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(comm.encode() + b"\x00")
    try:
        (pdir / "exe").symlink_to("/bin/true")
    except FileExistsError:
        pass


# --------------------------------------------------------------------------- #
# HTTP  helpers
# --------------------------------------------------------------------------- #
def request(method: str, base: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode()
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_health(base: str, timeout: float = 40) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body = request("GET", base, "/healthz")
            if status == 200:
                return body
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError("server not healthy")


def create(base: str, pid: int, interval: float, note: str) -> dict:
    status, body = request("POST", base, "/api/diagnostics",
                          {"pid": pid, "interval_seconds": interval, "note": note})
    assert status == 201, f"create failed {status}: {body}"
    return body


def wait_session(base: str, sid: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, body = request("GET", base, f"/api/diagnostics/{sid}")
        if body["status"] != "waiting_second_sample":
            return body
        time.sleep(0.25)
    raise TimeoutError(sid)


def level(session: dict, suffix: str) -> dict | None:
    for lv in session["report"]["levels"]:
        if lv["path"].endswith(suffix):
            return lv
    return None


def wait_ticket(base: str, ticket: str, predicate, timeout: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, last = request("GET", base, f"/api/drill/freezes/{ticket}")
        assert status == 200, f"ticket query failed {status}: {last}"
        if predicate(last):
            return last
        time.sleep(0.05)
    raise TimeoutError(f"ticket {ticket}: {last}")


def create_freeze(base: str, group: str, pause: float, note: str) -> dict:
    status, body = request(
        "POST", base, "/api/drill/freezes",
        {"group": group, "pause_seconds": pause, "note": note},
    )
    assert status == 201, f"create freeze failed {status}: {body}"
    return body


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        self.passed += ok
        self.failed += not ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"

    tmp = Path(tempfile.mkdtemp(prefix="cgdoctor-fixture-"))
    cg_root = tmp / "cgroup"
    proc_root = tmp / "proc"
    cg_root.mkdir()
    proc_root.mkdir()
    # 模拟 cgroup v2 根自身的 cpu 文件（真实 /sys/fs/cgroup 提供这些）。
    (cg_root / "cgroup.controllers").write_text("cpuset cpu io memory pids\n", encoding="utf-8")
    write_cpu_max(cg_root, "max 100000")
    (cg_root / "cpu.stat").write_text(
        "usage_usec 1000000\nnr_periods 5000\nnr_throttled 0\nthrottled_usec 0\n",
        encoding="utf-8",
    )
    # 演练组必须在服务启动前就存在（真 cgroupfs 会自动生成 cgroup.freeze/
    # cgroup.events，普通目录需要预先建好）。
    kernel = FakeFreezerKernel(cg_root / "cgdoctor-drill", ("pause-a", "pause-b"))
    print(f"[fixture] 临时根: {tmp}")

    env = os.environ.copy()
    env.update({
        "CGROUP_ROOT": str(cg_root),
        "PROC_ROOT": str(proc_root),
        "SAMPLE_MIN_INTERVAL": "0.2",
        "SAMPLE_MAX_INTERVAL": "60",
        "DRILL_ENABLED": "true",
        "DRILL_PARENT_PATH": "/cgdoctor-drill",
        "DRILL_MIN_PAUSE_SECONDS": "0.5",
        "DRILL_MAX_PAUSE_SECONDS": "600",
        "DRILL_CONFIRM_TIMEOUT_SECONDS": "0.6",
        "DRILL_RELEASE_TIMEOUT_SECONDS": "1",
        "DRILL_POLL_INTERVAL_SECONDS": "0.05",
    })
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    try:
        health = wait_health(base)
        print(f"[fixture] uvicorn 已就绪: {health['status']} roots="
              f"{health['cgroup_root']} / {health['proc_root']}")
        r = Report()

        # ---------------- 场景 1：仅祖先组限流 ----------------
        print("\n=== 场景 1（模拟）：仅祖先组限流 ===")
        anc = cg_root / "cgdoctor-demo-ancestor"
        worker = anc / "worker"
        write_cpu_max(anc, "100000 100000")
        write_cpu_max(worker, "max 100000")
        kernel_anc = FakeKernel(anc, throttle=True)
        kernel_leaf = FakeKernel(worker, throttle=False)
        write_fake_proc(proc_root, 1001, "/cgdoctor-demo-ancestor/worker", 1234567, "fake_burn")

        s1 = create(base, 1001, 1.2, "fixture-ancestor")
        f1 = wait_session(base, s1["session_id"], 20)
        print(f"  report: {f1['report']['summary']}")
        for lv in f1["report"]["levels"]:
            print(f"    {lv['path']} ino={lv['ino']} max={lv['quota']['raw']} "
                  f"throttle_delta={lv['delta']['nr_throttled']}")
        leaf = level(f1, "ancestor/worker")
        ancestor = level(f1, "cgdoctor-demo-ancestor")
        r.check("S1 completed 且无需重测", f1["status"] == "completed", f"status={f1['status']}")
        r.check("叶子组新增限流=0", leaf and leaf["throttle_count"] == 0,
                f"got={leaf and leaf['throttle_count']}")
        r.check("祖先组新增限流>0", ancestor and (ancestor["throttle_count"] or 0) > 0,
                f"got={ancestor and ancestor['throttle_count']}")
        r.check("主限流级为祖先", f1["report"]["primary_level"] == ancestor["path"])
        r.check("祖先带整组口径说明", ancestor and "整组" in ancestor["accounting_note"])
        kernel_anc.stop()
        kernel_leaf.stop()

        # ---------------- 场景 2：同名组重建 ----------------
        print("\n=== 场景 2（模拟）：同名组重建 inode 变化 ===")
        rebuild = cg_root / "cgdoctor-demo-rebuild"
        app = rebuild / "app"
        hold = rebuild / "hold"
        write_cpu_max(app, "100000 100000")
        write_cpu_max(hold, "max 100000")
        kernel_app = FakeKernel(app, throttle=True, start_nr_periods=5000)
        write_fake_proc(proc_root, 1002, "/cgdoctor-demo-rebuild/app", 7654321, "fake_rebuild")
        ino_old = app.stat().st_ino

        s2 = create(base, 1002, 1.5, "fixture-rebuild-s1")
        ino_api_old = s2["sample1"]["levels"][0]["ino"]
        r.check("样本1 inode 与磁盘一致", ino_api_old == ino_old, f"{ino_api_old} vs {ino_old}")

        # 重建：旧目录改名保留，同名新建（新 inode），配额写回相同值
        kernel_app.stop()
        app_old = rebuild / "app.old"
        os.rename(app, app_old)
        app.mkdir(parents=True)
        write_cpu_max(app, "100000 100000")
        kernel_app = FakeKernel(app, throttle=True, start_nr_periods=9000)
        ino_new = app.stat().st_ino
        r.check("同名重建后 inode 改变", ino_new != ino_old, f"{ino_old} -> {ino_new}")

        f2 = wait_session(base, s2["session_id"], 20)
        print(f"  S1 status={f2['status']}")
        for m in f2["report"]["mismatches"]:
            print(f"    mismatch {m['code']} @ {m['level_path']}: {m['message']}")
        codes = [m["code"] for m in f2["report"]["mismatches"]]
        gid = next((m for m in f2["report"]["mismatches"]
                    if m["code"] == "group_identity_changed" and m["level_path"].endswith("/app")), None)
        r.check("S1 提示 retest_required", f2["status"] == "retest_required", f"codes={codes}")
        r.check("捕获 app 级同名重建身份不一致", gid is not None and
                gid["expected"]["ino"] == ino_old and gid["actual"]["ino"] == ino_new,
                f"codes={codes}")
        r.check("进程身份未变（无 process_identity_changed）",
                "process_identity_changed" not in codes)
        r.check("配额未变（无 quota_changed）", "quota_changed" not in codes)

        # 复测新会话
        s3 = create(base, 1002, 1.0, "fixture-rebuild-s2")
        f3 = wait_session(base, s3["session_id"], 20)
        app2 = level(f3, "rebuild/app")
        r.check("S2 复测 completed", f3["status"] == "completed", f"status={f3['status']}")
        r.check("复测报告 inode 为新 inode", app2 and app2["ino"] == ino_new)
        r.check("复测窗口 app 限流>0", app2 and (app2["throttle_count"] or 0) > 0,
                f"got={app2 and app2['throttle_count']}")
        kernel_app.stop()

        # ---------------- 并发：长会话等待时发起短会话 ----------------
        print("\n=== 并发验证：长会话等待期间发起其他诊断 ===")
        long_s = create(base, 1001, 2.5, "concurrent-long")
        time.sleep(0.6)
        short_s = create(base, 1002, 0.5, "concurrent-short")
        f_short = wait_session(base, short_s["session_id"], 10)
        _, long_mid = request("GET", base, f"/api/diagnostics/{long_s['session_id']}")
        r.check("短会话先完成", f_short["status"] == "completed", f"short={f_short['status']}")
        r.check("长会话此时仍在等待第二次采样", long_mid["status"] == "waiting_second_sample",
                f"long={long_mid['status']}")
        f_long = wait_session(base, long_s["session_id"], 10)
        r.check("长会话最终完成", f_long["status"] == "completed", f"long={f_long['status']}")

        # 错误路径
        status, body = request("POST", base, "/api/diagnostics",
                               {"pid": 99999999, "interval_seconds": 1.0})
        r.check("不存在的 PID 返回 404", status == 404 and body["detail"]["code"] == "process_not_found",
                f"http={status}")
        status, _ = request("POST", base, "/api/diagnostics",
                            {"pid": 1001, "interval_seconds": 0.01})
        r.check("间隔越界返回 422", status == 422, f"http={status}")
        status, openapi = request("GET", base, "/openapi.json")
        r.check("/openapi.json 可用且含中文标题",
                status == 200 and "cgroup" in openapi["info"]["title"],
                openapi.get("info", {}).get("title", ""))

        # ---------------- 演练冻结：延迟确认 / 父子组交错解除 ----------------
        print("\n=== 演练冻结：延迟确认 + 父子组交错解除 + 失败重试 ===")
        _, groups = request("GET", base, "/api/drill/groups")
        r.check("演练组可见且初始为解冻", groups.get("available") is True and
                all(g["effective_state"] == "thawed" for g in groups["groups"]),
                f"groups={[g['effective_state'] for g in groups.get('groups', [])]}")

        # --- 1. 延迟确认：内核不置 frozen，服务确认超时后撤回 ---
        kernel.ignore_groups.add("child-a")
        late = create_freeze(base, "child-a", 2.0, "fixture-confirm-timeout")
        late_final = wait_ticket(base, late["ticket"],
                                 lambda b: b["status"] in ("confirm_timeout", "rollback_failed"))
        r.check("延迟确认最终判为 confirm_timeout",
                late_final["status"] == "confirm_timeout", f"status={late_final['status']}")
        r.check("确认超时后未开始计时（无 confirmed/deadline）",
                late_final["confirmed_at"] is None and late_final["deadline_at"] is None)
        r.check("确认超时后已撤回 cgroup.freeze=1",
                (kernel.rels["child-a"] / "cgroup.freeze").read_text().strip() == "0" and
                late_final["observation"]["self_freeze_flag"] == 0,
                f"self_flag={late_final['observation']['self_freeze_flag']}")
        r.check("确认超时原因可查", bool(late_final["release_error"]) and
                "未从 cgroup.events 读到 frozen 1" in late_final["release_error"],
                late_final.get("release_error") or "")
        kernel.ignore_groups.discard("child-a")
        r.check("确认超时票据不占用组（可再次申请）",
                request("POST", base, "/api/drill/freezes",
                        {"group": "child-a", "pause_seconds": 1})[0] == 201)
        # 清理上面这次占位申请
        _, listing = request("GET", base, "/api/drill/freezes")
        for item in listing:
            if item["group"] == "child-a" and item["status"] in ("confirming", "frozen"):
                request("POST", base, f"/api/drill/freezes/{item['ticket']}/release")

        # --- 2. 父组先冻结，子组 A 也冻结；父组提前解除后子组 A 持续冻结、B 恢复 ---
        parent = create_freeze(base, "parent", 5.0, "fixture-parent")
        wait_ticket(base, parent["ticket"], lambda b: b["status"] == "frozen")
        child_a = create_freeze(base, "child-a", 5.0, "fixture-child-a")
        wait_ticket(base, child_a["ticket"], lambda b: b["status"] == "frozen")
        _, groups = request("GET", base, "/api/drill/groups")
        by_group = {g["group"]: g for g in groups["groups"]}
        r.check("父组冻结时未申请的子组 B 实际为冻结（来源祖先）",
                by_group["child-b"]["self_freeze_flag"] == 0 and
                by_group["child-b"]["effective_state"] == "frozen" and
                by_group["child-b"]["frozen_by"] == ["ancestor:/cgdoctor-drill"],
                f"b={by_group['child-b']['effective_state']} "
                f"from={by_group['child-b']['frozen_by']}")
        r.check("子组 A 冻结来源同时列出 self 与祖先",
                by_group["child-a"]["frozen_by"] == ["self", "ancestor:/cgdoctor-drill"],
                f"from={by_group['child-a']['frozen_by']}")

        status, _ = request("POST", base, f"/api/drill/freezes/{parent['ticket']}/release")
        parent_done = wait_ticket(base, parent["ticket"], lambda b: b["status"] == "released")
        r.check("父组提前解除成功", status == 200 and
                parent_done["release_reason"] == "early_release",
                f"reason={parent_done['release_reason']}")
        r.check("父组解除后子组 B 恢复",
                kernel.wait_until(lambda: kernel.events_frozen("child-b") == 0) and
                request("GET", base, "/api/drill/groups")[1]["groups"][2]["effective_state"] == "thawed")
        _, child_a_now = request("GET", base, f"/api/drill/freezes/{child_a['ticket']}")
        r.check("仍在暂停期的子组 A 持续冻结（来源仅 self）",
                child_a_now["status"] == "frozen" and
                child_a_now["observation"]["effective_state"] == "frozen" and
                child_a_now["observation"]["frozen_by"] == ["self"] and
                (child_a_now["remaining_seconds"] or 0) > 0,
                f"status={child_a_now['status']} from={child_a_now['observation']['frozen_by']}")
        request("POST", base, f"/api/drill/freezes/{child_a['ticket']}/release")
        wait_ticket(base, child_a["ticket"], lambda b: b["status"] == "released")

        # --- 3. 子组先解除、父组仍冻结：照实显示为冻结 ---
        parent2 = create_freeze(base, "parent", 5.0, "fixture-parent2")
        wait_ticket(base, parent2["ticket"], lambda b: b["status"] == "frozen")
        child_b = create_freeze(base, "child-b", 5.0, "fixture-child-b")
        wait_ticket(base, child_b["ticket"], lambda b: b["status"] == "frozen")
        request("POST", base, f"/api/drill/freezes/{child_b['ticket']}/release")
        child_b_done = wait_ticket(base, child_b["ticket"], lambda b: b["status"] == "released")
        r.check("子组先解除后自己冻结标记为 0",
                child_b_done["observation"]["self_freeze_flag"] == 0)
        _, child_b_now = request("GET", base, f"/api/drill/freezes/{child_b['ticket']}")
        r.check("父组仍冻结时子组如实显示 frozen 1 且来源为祖先",
                child_b_now["observation"]["events"]["frozen"] == 1 and
                child_b_now["observation"]["effective_state"] == "frozen" and
                child_b_now["observation"]["frozen_by"] == ["ancestor:/cgdoctor-drill"],
                f"events={child_b_now['observation']['events']}")
        request("POST", base, f"/api/drill/freezes/{parent2['ticket']}/release")
        wait_ticket(base, parent2["ticket"], lambda b: b["status"] == "released")

        # --- 4. 解除失败：cgroup.freeze 不可写 -> 查原因/实际状态 -> 重试成功 ---
        stuck = create_freeze(base, "child-a", 3.0, "fixture-release-failure")
        wait_ticket(base, stuck["ticket"], lambda b: b["status"] == "frozen")
        freeze_file = kernel.rels["child-a"] / "cgroup.freeze"
        freeze_file.chmod(0o444)
        request("POST", base, f"/api/drill/freezes/{stuck['ticket']}/release")
        failed = wait_ticket(base, stuck["ticket"], lambda b: b["status"] == "release_failed")
        r.check("解除失败可查失败原因", bool(failed["release_error"]) and
                "Permission denied" in failed["release_error"],
                failed.get("release_error") or "")
        r.check("解除失败时实际状态仍为冻结",
                failed["observation"]["effective_state"] == "frozen" and
                failed["observation"]["self_freeze_flag"] == 1)
        freeze_file.chmod(0o644)
        status, retried = request("POST", base, f"/api/drill/freezes/{stuck['ticket']}/retry-release")
        r.check("恢复后重试解除成功", status == 200 and retried["status"] == "released" and
                retried["release_reason"] == "retry_release",
                f"status={retried.get('status')}")
        r.check("重试解除后实际状态恢复解冻",
                kernel.wait_until(lambda: kernel.events_frozen("child-a") == 0))
        r.check("解除失败票据重试计数 >= 2", retried["release_attempts"] >= 2,
                f"attempts={retried['release_attempts']}")

        # --- 5. 同组重复申请被拒绝 ---
        busy = create_freeze(base, "child-b", 2.0, "fixture-busy")
        wait_ticket(base, busy["ticket"], lambda b: b["status"] == "frozen")
        status, body = request("POST", base, "/api/drill/freezes",
                              {"group": "child-b", "pause_seconds": 2})
        r.check("同组重复申请返回 409 group_busy",
                status == 409 and body["detail"]["code"] == "group_busy" and
                body["detail"]["ticket"] == busy["ticket"], f"http={status}")
        request("POST", base, f"/api/drill/freezes/{busy['ticket']}/release")
        wait_ticket(base, busy["ticket"], lambda b: b["status"] == "released")
        kernel.stop()

        print(f"\n[fixture] 结果：{r.passed} 通过 / {r.failed} 失败；临时目录 {tmp}")
        return 1 if r.failed else 0
    finally:
        try:
            os.killpg(server.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
        kernel.stop()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
