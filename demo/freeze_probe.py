#!/usr/bin/env python3
"""演练冻结观察进程：纯 CPU 忙等，可自移入演练组。

仅用标准库。用于 demo/freeze_scenario.py：进程被 cgroup freezer 冻结后
CPU 时间完全停止增长，演示据此验证“实际冻结/恢复”。

    python3 demo/freeze_probe.py --cgroup /sys/fs/cgroup/cgdoctor-drill/pause-a
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="演练冻结观察进程（CPU 忙等）")
    parser.add_argument("--cgroup", default=None, help="启动时把自身移入的 cgroup 目录")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.cgroup:
        with open(os.path.join(args.cgroup, "cgroup.procs"), "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    x = 0
    while True:
        for _ in range(2_000_000):
            x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        time.sleep(0.0)


if __name__ == "__main__":
    raise SystemExit(main())
