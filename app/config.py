"""运行配置。

所有路径与采样边界均可通过环境变量覆盖：

* ``CGROUP_ROOT``：cgroup v2 根目录，默认 ``/sys/fs/cgroup``。
  Docker Compose 中把宿主 cgroup v2 只读挂载到 ``/host/sys/fs/cgroup``。
* ``PROC_ROOT``：proc 根目录，默认 ``/proc``。
  Compose 中把宿主 ``/proc`` 只读挂载到 ``/host/proc``，从而可以按
  **宿主 PID** 查询进程。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _root_env(name: str, default: str) -> str:
    raw = os.environ.get(name, default)
    if raw is None:
        return default
    return raw.rstrip("/") or "/"


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    cgroup_root: str = "/sys/fs/cgroup"
    proc_root: str = "/proc"
    min_interval: float = 1.0
    max_interval: float = 300.0
    session_ttl_seconds: int = 1800
    max_sessions: int = 64
    # --- 演练冻结（cgroup v2 freezer）---
    drill_enabled: bool = False
    drill_parent_path: str = "/cgdoctor-drill"
    drill_children: tuple[str, str] = ("pause-a", "pause-b")
    drill_min_pause_seconds: float = 1.0
    drill_max_pause_seconds: float = 3600.0
    drill_confirm_timeout_seconds: float = 5.0
    drill_release_timeout_seconds: float = 3.0
    drill_poll_interval_seconds: float = 0.2

    def validate_interval(self, interval: float) -> float:
        if not isinstance(interval, (int, float)) or interval != interval:  # NaN 检查
            raise ValueError("采样间隔必须是数字")
        if interval < self.min_interval or interval > self.max_interval:
            raise ValueError(
                f"采样间隔需在 {self.min_interval:g}~{self.max_interval:g} 秒之间"
            )
        return float(interval)

    def validate_pause(self, pause_seconds: float) -> float:
        if (
            not isinstance(pause_seconds, (int, float))
            or pause_seconds != pause_seconds
        ):
            raise ValueError("暂停时长必须是数字")
        if not (self.drill_min_pause_seconds <= pause_seconds <= self.drill_max_pause_seconds):
            raise ValueError(
                f"暂停时长需在 {self.drill_min_pause_seconds:g}~"
                f"{self.drill_max_pause_seconds:g} 秒之间"
            )
        return float(pause_seconds)


def load_settings() -> Settings:
    return Settings(
        cgroup_root=_root_env("CGROUP_ROOT", "/sys/fs/cgroup"),
        proc_root=_root_env("PROC_ROOT", "/proc"),
        min_interval=_float_env("SAMPLE_MIN_INTERVAL", 1.0),
        max_interval=_float_env("SAMPLE_MAX_INTERVAL", 300.0),
        session_ttl_seconds=_int_env("SESSION_TTL_SECONDS", 1800),
        max_sessions=_int_env("MAX_SESSIONS", 64),
        drill_enabled=_bool_env("DRILL_ENABLED", False),
        drill_parent_path=_root_env("DRILL_PARENT_PATH", "/cgdoctor-drill"),
        drill_min_pause_seconds=_float_env("DRILL_MIN_PAUSE_SECONDS", 1.0),
        drill_max_pause_seconds=_float_env("DRILL_MAX_PAUSE_SECONDS", 3600.0),
        drill_confirm_timeout_seconds=_float_env("DRILL_CONFIRM_TIMEOUT_SECONDS", 5.0),
        drill_release_timeout_seconds=_float_env("DRILL_RELEASE_TIMEOUT_SECONDS", 3.0),
        drill_poll_interval_seconds=_float_env("DRILL_POLL_INTERVAL_SECONDS", 0.2),
    )
