#!/usr/bin/env python3
"""演练冻结演示的无特权自测入口。

在临时目录模拟 cgroup v2 freezer（含 SIGSTOP/SIGCONT 让观察进程真实“停住”），
启动真实 uvicorn（``app.main:app``），再运行 ``demo/freeze_scenario.py``，
用与 Docker demo-lab 相同的 HTTP 断言验证：

* 延迟确认/计时到点自动解除；
* 父组解除后仍在暂停期的子组持续冻结、其余子组恢复；
* 子组先解除时父组仍冻结则如实显示 frozen；
* 解除失败可查原因并可重试。

用法：
    python3 scripts/freeze_demo_fixture.py [--port 8017]
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class FakeFreezerKernel:
    """模拟父组/子组的 freeze 标记 -> events.frozen，并对 cgroup.procs 里的进程发信号。"""

    def __init__(self, parent: Path, children: tuple[str, str]) -> None:
        self.rels = {
            "parent": parent,
            "child-a": parent / children[0],
            "child-b": parent / children[1],
        }
        parent.parent.mkdir(parents=True, exist_ok=True)
        for path in self.rels.values():
            path.mkdir(parents=True, exist_ok=True)
            (path / "cgroup.freeze").write_text("0\n", encoding="utf-8")
            (path / "cgroup.events").write_text("populated 0\nfrozen 0\n", encoding="utf-8")
            (path / "cgroup.procs").write_text("", encoding="utf-8")
        self._stop = threading.Event()
        self._stopped: set[int] = set()
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # 与真内核一致：本组 freeze=1 或任一祖先 freeze=1 即 frozen 1。
    def _effective(self, group: str) -> int:
        targets = [group] + (["parent"] if group.startswith("child") else [])
        for target in targets:
            try:
                flag = int((self.rels[target] / "cgroup.freeze").read_text().strip())
            except (OSError, ValueError):
                continue
            if flag == 1:
                return 1
        return 0

    def _pids(self, group: str) -> set[int]:
        try:
            raw = (self.rels[group] / "cgroup.procs").read_text()
        except OSError:
            return set()
        pids = set()
        for token in raw.split():
            try:
                pids.add(int(token))
            except ValueError:
                continue
        return pids

    def _loop(self) -> None:
        while not self._stop.wait(0.02):
            with self._lock:
                for group, path in self.rels.items():
                    frozen = self._effective(group)
                    try:
                        (path / "cgroup.events").write_text(
                            f"populated 1\nfrozen {frozen}\n", encoding="utf-8"
                        )
                    except OSError:
                        pass
                    pids = self._pids(group)
                    if self._effective(group) == 1:
                        for pid in pids - self._stopped:
                            try:
                                os.kill(pid, signal.SIGSTOP)
                                self._stopped.add(pid)
                            except OSError:
                                pass
                    else:
                        for pid in pids & self._stopped:
                            try:
                                os.kill(pid, signal.SIGCONT)
                            except OSError:
                                pass
                            try:
                                self._stopped.discard(pid)
                            except KeyError:
                                pass
                    # 组内进程退出后清理记录
                    self._stopped &= set().union(*(self._pids(g) for g in self.rels))

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=2)
        for pid in list(self._stopped):
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8017)
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"

    tmp = Path(tempfile.mkdtemp(prefix="cgdoctor-freeze-fixture-"))
    cg_root = tmp / "cgroup"
    cg_root.mkdir()
    (cg_root / "cgroup.controllers").write_text("cpu cpuset io memory pids\n", encoding="utf-8")
    kernel = FakeFreezerKernel(cg_root / "cgdoctor-drill", ("pause-a", "pause-b"))
    print(f"[freeze-fixture] 临时根: {tmp}")

    env = os.environ.copy()
    env.update({
        "CGROUP_ROOT": str(cg_root),
        "PROC_ROOT": "/proc",
        "DRILL_ENABLED": "true",
        "DRILL_PARENT_PATH": "/cgdoctor-drill",
        "DRILL_MIN_PAUSE_SECONDS": "1",
        "DRILL_MAX_PAUSE_SECONDS": "600",
        "DRILL_CONFIRM_TIMEOUT_SECONDS": "0.8",
        "DRILL_RELEASE_TIMEOUT_SECONDS": "1",
        "DRILL_POLL_INTERVAL_SECONDS": "0.05",
        "DRILL_DEMO_LONG_PAUSE": "12",
        "DRILL_DEMO_SHORT_PAUSE": "3",
    })
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                import urllib.request

                with urllib.request.urlopen(base + "/healthz", timeout=2) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                time.sleep(0.3)
        else:
            print("[freeze-fixture][FATAL] uvicorn 未就绪")
            return 2

        demo_env = env.copy()
        demo_env["API_BASE"] = base
        demo = subprocess.run(
            [sys.executable, str(REPO / "demo" / "freeze_scenario.py"),
             "--base-url", base, "--root", str(cg_root),
             "--long-pause", "12", "--short-pause", "3"],
            cwd=str(REPO), env=demo_env, text=True,
        )
        return demo.returncode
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
