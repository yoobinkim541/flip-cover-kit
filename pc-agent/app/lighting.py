"""PC 조명(openrgb-tempglow) 상태 읽기와 바꾸기.

tempglowd는 ~/.config/openrgb-tempglow/config.json이 바뀌면 바로 다시 읽어 하드웨어에 적용한다.
여기서는 그 파일의 파트별 효과·색·밝기만 원자적으로 바꾼다(겹침 경고·예약·장치 배정은 건드리지 않는다).
tempglow가 없는 PC(Windows 등)에서는 status()가 None이다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

CONFIG = Path(os.getenv("FLIP5_TEMPGLOW_CONFIG", Path.home() / ".config/openrgb-tempglow/config.json"))
STATUS = CONFIG.with_name("status.json")
EFFECTS = ("static", "breathing", "rainbow", "off")
PARTS = ("case", "fans", "gpu", "ram")
HEARTBEAT_SECONDS = 30
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _read(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def status() -> dict[str, Any] | None:
    config = _read(CONFIG)
    if config is None:
        return None
    parts = config.get("parts") or {}
    # 화면에는 대표 파트 하나만 보여 준다(바꿀 때는 모든 파트를 같이 바꾼다)
    current = parts.get("fans") or next(iter(parts.values()), {})
    daemon = _read(STATUS) or {}
    alive = time.time() - (daemon.get("heartbeat") or 0) < HEARTBEAT_SECONDS
    return {
        "effect": current.get("effect"),
        "color": current.get("color"),
        "brightness": current.get("brightness"),
        "running": alive and bool((daemon.get("openrgb") or {}).get("connected")),
        "schedules": [
            {"start": s.get("start"), "end": s.get("end"), "action": s.get("action")}
            for s in config.get("schedules") or [] if s.get("enabled")
        ],
    }


def apply(effect: str, color: str | None = None, brightness: int | None = None) -> dict[str, Any]:
    """모든 파트에 같은 효과를 적용한다. 잘못된 값이면 ValueError."""
    if effect not in EFFECTS:
        raise ValueError(f"effect must be one of {EFFECTS}")
    if color is not None and not _COLOR.match(color):
        raise ValueError("color must look like #rrggbb")
    if brightness is not None and not (isinstance(brightness, int) and 0 <= brightness <= 100):
        raise ValueError("brightness must be 0..100")
    config = _read(CONFIG)
    if config is None:
        raise FileNotFoundError(str(CONFIG))
    parts = config.setdefault("parts", {})
    for name in PARTS:
        part = parts.setdefault(name, {})
        part["effect"] = effect
        if color is not None:
            part["color"] = color.lower()
        if brightness is not None:
            part["brightness"] = brightness
    # 같은 폴더의 임시 파일에 쓰고 바꿔치기한다(데몬이 반쯤 쓴 파일을 읽지 않게)
    fd, tmp = tempfile.mkstemp(dir=CONFIG.parent, prefix=".config.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(config, stream, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)
    return status() or {}
