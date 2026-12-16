from __future__ import annotations

import datetime as dt
import platform
import shutil
import subprocess
from typing import Any, Callable, TypeVar

import psutil

from . import lighting
from .usage import collect_usage
from .workloads import collect_workloads


T = TypeVar("T")


def _safe(call: Callable[[], T], default: T) -> T:
    try:
        return call()
    except Exception:
        return default


def _percent(value: float | int | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 1)


def _gpu_status() -> dict[str, Any] | None:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return None

    try:
        result = subprocess.run(
            [
                executable,
                "--query-gpu=utilization.gpu,temperature.gpu,memory.used,memory.total,name",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0 or not result.stdout.strip():
        return None

    first_line = result.stdout.strip().splitlines()[0]
    parts = [part.strip() for part in first_line.split(",", 4)]
    if len(parts) < 5:
        return None

    try:
        usage = float(parts[0])
        temperature = float(parts[1])
        memory_used = int(parts[2])
        memory_total = int(parts[3])
    except ValueError:
        return None

    return {
        "usage": _percent(usage),
        "temperature": _percent(temperature),
        "memory_used_mb": memory_used,
        "memory_total_mb": memory_total,
        "name": parts[4],
    }


# 메인보드(acpitz)·NVMe 같은 센서가 먼저 나오는 경우가 많아 CPU 패키지 센서를 먼저 고른다.
_CPU_SENSORS = (("k10temp", "Tctl"), ("zenpower", "Tdie"), ("coretemp", "Package id 0"), ("cpu_thermal", None))


def _cpu_temperature() -> float | None:
    temperatures = _safe(psutil.sensors_temperatures, {})
    for chip, label in _CPU_SENSORS:
        for entry in temperatures.get(chip, []):
            if label is None or entry.label == label:
                return _percent(entry.current)
    for entries in temperatures.values():
        for entry in entries:
            current = getattr(entry, "current", None)
            if current is not None:
                return _percent(current)
    return None


def _network() -> dict[str, Any]:
    stats = _safe(psutil.net_if_stats, {})
    active_interfaces = sorted(
        name
        for name, interface in stats.items()
        if interface.isup and name.lower() not in {"loopback", "lo"}
    )
    counters = _safe(psutil.net_io_counters, None)
    return {
        "connected": bool(active_interfaces),
        "interfaces": active_interfaces,
        "bytes_sent": getattr(counters, "bytes_sent", None),
        "bytes_recv": getattr(counters, "bytes_recv", None),
    }


def collect_status() -> dict[str, Any]:
    now = dt.datetime.now().astimezone()
    boot_time = _safe(psutil.boot_time, None)
    uptime_seconds = None
    if boot_time is not None:
        uptime_seconds = max(0, int(now.timestamp() - boot_time))

    gpu = _safe(_gpu_status, None)
    memory = _safe(psutil.virtual_memory, None)
    disk = _safe(lambda: psutil.disk_usage("/"), None)

    return {
        "hostname": platform.node(),
        "os": platform.system(),
        "time": now.strftime("%H:%M"),
        "date": now.strftime("%Y-%m-%d"),
        "timestamp": now.isoformat(),
        "cpu": _percent(_safe(lambda: psutil.cpu_percent(interval=0.1), None)),
        "ram": _percent(memory.percent) if memory else None,
        "ram_used_mb": (memory.total - memory.available) // 2**20 if memory else None,
        "ram_total_mb": memory.total // 2**20 if memory else None,
        "disk": _percent(disk.percent) if disk else None,
        "disk_used_gb": round(disk.used / 2**30, 1) if disk else None,
        "disk_total_gb": round(disk.total / 2**30, 1) if disk else None,
        "gpu": gpu["usage"] if gpu else None,
        "cpu_temp": _safe(_cpu_temperature, None),
        "gpu_temp": gpu["temperature"] if gpu else None,
        "gpu_name": gpu["name"] if gpu else None,
        "gpu_mem_used_mb": gpu["memory_used_mb"] if gpu else None,
        "gpu_mem_total_mb": gpu["memory_total_mb"] if gpu else None,
        "pc_online": True,
        "uptime_seconds": uptime_seconds,
        "network": _network(),
        "ai_usage": collect_usage(),
        "workloads": _safe(collect_workloads, {"basalt": None, "comfyui": None}),
        "lighting": _safe(lighting.status, None),
    }
