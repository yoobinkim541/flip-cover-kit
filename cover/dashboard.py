#!/usr/bin/env python3
"""Flip5 커버 화면용 상태 대시보드: 데스크탑·서버·폰 상태를 모아 수랭 쿨러 LCD처럼 돌려 보여 준다.

로컬 LLM(Basalt)이나 영상 생성(ComfyUI)이 돌 때는 그 화면이 끼어들고, 서버에 문제가 생기면 깜빡이고 소리를 낸다.
Flip5 화면에서만 보므로 127.0.0.1에만 연다(localhost는 보안 컨텍스트라 Wake Lock이 동작한다).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG = Path(os.environ.get("FLIP_COVER_CONFIG", "/root/flip5/config/dashboard.json"))
# pc-agent(`pc-agent/deploy/pc-agent.service`)가 각 기기의 tailnet 주소 8787에 열려 있다.
# watch: 응답이 없으면 경고한다(데스크탑은 꺼 두는 게 정상이라 제외).
# 실제 주소는 CONFIG 파일(기기에만 둔다)에 쓴다. 아래는 예시 값이다.
DEFAULT_CONFIG = {
    "sources": [
        {"id": "desktop", "name": "데스크탑", "url": "http://100.64.0.10:8787/api/status", "watch": False},
        {"id": "server", "name": "서버", "url": "http://100.64.0.20:8787/api/status", "watch": True},
    ],
    # 데스크탑이 꺼져 있을 때 커버 화면의 "켜기"가 이 데스크탑 스위치(wake_switch.py)로 신호를 보낸다.
    "wake_url": "",
    # 메뉴의 "PC 조명"이 데스크탑 pc-agent로 보낸다(openrgb-tempglow 설정을 바꾼다).
    "lighting_url": "",
    # 아일랜드 앱이 누르면 여는 대시보드 WebAPK 패키지(adb shell pm list packages | grep webapk)
    "dashboard_package": "",
    # 메뉴의 앱(YouTube 등)은 Termux의 커버 화면 앱 실행기(cover/launcher.py)가 띄운다.
    "launcher_url": "http://127.0.0.1:8071",
    "poll_seconds": 3,
    # 이 시간대(시작 시, 끝 시)에는 화면을 비우고 Wake Lock을 놓아 화면이 꺼지게 한다.
    "night_hours": [1, 8],
    # 잠들기 전 시간대: 화면을 어둡게 하고 커버 밝기를 낮춘다(cover/show.sh가 시스템 밝기를 바꾼다).
    "dim_hours": [23, 1],
}
# 경고 기준
ALERT_OFFLINE_SECONDS = 30
ALERT_LIMITS = {"cpu_temp": 90, "gpu_temp": 88, "disk": 92, "ram": 95, "battery_temp": 45}
ALERT_JOB_FAILED_SECONDS = 600
# 게이지 아래 추이선용. 3초 간격 80개 = 최근 4분.
HISTORY_LEN = 80
HISTORY_KEYS = ("cpu_temp", "gpu_temp", "cpu")
STALE_SECONDS = 12
# 화면에 쓰는 값만 넘긴다(네트워크 카운터 같은 큰 값은 뺀다).
PASS_KEYS = ("os", "cpu", "cpu_temp", "ram", "ram_used_mb", "ram_total_mb", "disk", "disk_used_gb", "disk_total_gb",
             "gpu", "gpu_temp", "gpu_name", "gpu_mem_used_mb", "gpu_mem_total_mb", "uptime_seconds", "battery_temp",
             "workloads", "lighting")
# 서버가 다시 시작되면(새 버전 배포) 커버 화면의 페이지가 이 값이 바뀐 것을 보고 스스로 새로 고친다.
SERVER_STARTED = time.time()
SERVER_VERSION = str(SERVER_STARTED)
THERMAL = Path("/sys/class/thermal")

state_lock = threading.Lock()
latest: dict[str, dict] = {}
# 메뉴의 "화면 끄기"가 정한 시각까지 cover/show.sh가 화면을 깨우지 않는다(만지면 0으로 돌아온다)
screen_off_until = 0.0
# 대시보드 페이지가 화면에 보이는지와 지금 화면 이름(페이지가 /api/presence로 알려 준다).
# 커버 화면 아일랜드 앱이 이걸 보고, 대시보드가 보이면 위쪽 띠에 화면 이름·시각을, 안 보이면 작은 아일랜드를 띄운다.
presence = {"visible": False, "at": 0.0, "who": "", "dim": False, "night": False}
PRESENCE_SECONDS = 10
island_seen = 0.0   # 아일랜드 앱이 마지막으로 물어본 시각. 앱이 돌고 있으면 페이지는 자기 제목 줄을 숨긴다.
history: dict[str, deque] = {}


def load_config() -> dict:
    config = dict(DEFAULT_CONFIG)
    if CONFIG.exists():
        config.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    return config


def thermal_zones() -> tuple[list[Path], Path | None]:
    cpu, battery = [], None
    for zone in sorted(THERMAL.glob("thermal_zone*")):
        try:
            kind = (zone / "type").read_text().strip()
        except OSError:
            continue
        if kind.startswith("cpu-"):
            cpu.append(zone / "temp")
        elif kind == "battery":
            battery = zone / "temp"
    return cpu, battery


def read_millidegrees(path: Path) -> float | None:
    try:
        return round(int(path.read_text()) / 1000, 1)
    except (OSError, ValueError):
        return None


def flip5_status(cpu_zones: list[Path], battery_zone: Path | None) -> dict:
    """PRoot 안에서는 /proc/stat이 가려져 CPU 점유율을 못 읽는다. 온도·메모리·저장공간만 본다."""
    temps = [t for t in (read_millidegrees(p) for p in cpu_zones) if t is not None]
    memory: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            memory[key] = int(value.split()[0]) // 1024
    except (OSError, ValueError):
        pass
    total, available = memory.get("MemTotal"), memory.get("MemAvailable")
    disk = None
    try:
        stat = os.statvfs("/sdcard")
        disk = round((1 - stat.f_bavail / stat.f_blocks) * 100, 1)
    except OSError:
        pass
    return {
        "cpu": None,
        "cpu_temp": max(temps) if temps else None,
        "battery_temp": read_millidegrees(battery_zone) if battery_zone else None,
        "ram": round((total - available) / total * 100, 1) if total and available is not None else None,
        "ram_used_mb": total - available if total and available is not None else None,
        "ram_total_mb": total,
        "disk": disk,
    }


def fetch(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=2.5) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def poll_forever(config: dict) -> None:
    sources = config["sources"]
    cpu_zones, battery_zone = thermal_zones()
    with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
        while True:
            started = time.time()
            results = list(pool.map(lambda s: fetch(s["url"]), sources))
            local = flip5_status(cpu_zones, battery_zone)
            with state_lock:
                for device_id, data in [(s["id"], d) for s, d in zip(sources, results)] + [("flip5", local)]:
                    if data is None:
                        continue
                    latest[device_id] = {"data": {k: data[k] for k in PASS_KEYS if k in data}, "at": started}
                    history.setdefault(device_id, deque(maxlen=HISTORY_LEN)).append(
                        {key: data.get(key) for key in HISTORY_KEYS})
            time.sleep(max(0.5, config["poll_seconds"] - (time.time() - started)))


def find_alerts(devices: list[dict], watched: set[str], now: float) -> list[dict]:
    """경고 목록. id가 같으면 같은 문제로 보고, 화면은 새 id가 생길 때만 소리를 낸다."""
    labels = {"cpu_temp": ("CPU 과열", "°"), "gpu_temp": ("GPU 과열", "°"), "disk": ("디스크 부족", "%"),
              "ram": ("메모리 부족", "%"), "battery_temp": ("배터리 과열", "°")}
    alerts = []
    for d in devices:
        if not d["online"]:
            # 한 번도 응답을 못 받았으면 서버가 시작한 때부터 센다(배포 직후 잘못 울리지 않게)
            silent_for = now - (d["last_seen"] or SERVER_STARTED)
            if d["id"] in watched and silent_for > ALERT_OFFLINE_SECONDS:
                alerts.append({"id": f"{d['id']}:offline", "device": d["id"], "text": f"{d['name']} 응답 없음"})
            continue
        for key, limit in ALERT_LIMITS.items():
            value = d.get(key)
            if isinstance(value, (int, float)) and value >= limit:
                label, unit = labels[key]
                alerts.append({"id": f"{d['id']}:{key}", "device": d["id"],
                               "text": f"{d['name']} {label} {round(value)}{unit}"})
        comfy = (d.get("workloads") or {}).get("comfyui") or {}
        failed_at = comfy.get("last_failed_at")
        if isinstance(failed_at, (int, float)) and now - failed_at < ALERT_JOB_FAILED_SECONDS:
            alerts.append({"id": f"{d['id']}:job:{int(failed_at)}", "device": d["id"], "text": "영상 작업 실패"})
    return alerts


def snapshot(config: dict) -> dict:
    now = time.time()
    devices = []
    with state_lock:
        entries = [(s["id"], s["name"]) for s in config["sources"]] + [("flip5", "Flip5")]
        for device_id, name in entries:
            entry = latest.get(device_id)
            age = now - entry["at"] if entry else None
            online = age is not None and age < STALE_SECONDS
            devices.append({
                "id": device_id,
                "name": name,
                "online": online,
                "last_seen": entry["at"] if entry else None,
                **(entry["data"] if entry and online else {}),
                "history": {key: [s[key] for s in history.get(device_id, ())] for key in HISTORY_KEYS},
            })
    watched = {s["id"] for s in config["sources"] if s.get("watch")}
    return {
        "now": now,
        "version": SERVER_VERSION,
        "night_hours": config["night_hours"],
        "dim_hours": config["dim_hours"],
        "screen_off_until": screen_off_until,
        "devices": devices,
        "alerts": find_alerts(devices, watched, now),
    }


def icon_png(size: int) -> bytes:
    """검은 바탕에 게이지 호 하나를 그린 앱 아이콘(설치용)."""
    center, outer, inner = size / 2, size * 0.40, size * 0.31
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            dx, dy = x + 0.5 - center, y + 0.5 - center
            r = math.hypot(dx, dy)
            # 화면 좌표에서 아래쪽 90도를 비운 270도 호(게이지와 같은 모양), 60%까지 채움
            angle = (math.degrees(math.atan2(dy, dx)) - 135) % 360
            on_ring = inner <= r <= outer and angle <= 270
            rows += bytes((0x4F, 0xB8, 0xB0) if on_ring and angle <= 162 else (0x1C, 0x1C, 0x1C) if on_ring else (0, 0, 0))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b"")


# 홈 화면에 설치하면 주소창 없이 전체 화면으로 열린다.
MANIFEST = json.dumps({
    "name": "상태 대시보드",
    "short_name": "상태",
    "start_url": "/",
    "scope": "/",
    "display": "fullscreen",
    "orientation": "any",
    "background_color": "#000000",
    "theme_color": "#000000",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
    ],
}, ensure_ascii=False).encode("utf-8")
ICONS: dict[str, bytes] = {}


# ---- 지금 재생 중인 곡: 가사(LRCLIB)와 앨범 표지(iTunes 검색). 곡마다 한 번만 찾고 기억한다. ----
# 둘 다 키가 필요 없는 공개 API다. 찾는 동안 화면을 막지 않도록 백그라운드에서 찾고, 그동안은 pending을 돌려준다.
UA = {"User-Agent": "flip-cover-kit (+https://github.com/yoobinkim541/flip-cover-kit)"}
LRC_LINE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")
tracks: dict[tuple[str, str], dict] = {}
tracks_lock = threading.Lock()


class LookupFailed(Exception):
    """네트워크 문제 등으로 묻지 못했다(결과 없음과 구분해 나중에 다시 찾는다)."""


def get_json(url: str) -> object:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=8) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise LookupFailed from error
    except (OSError, ValueError) as error:
        raise LookupFailed from error


def bare_title(title: str) -> str:
    """'水平線 - Suiheisen', '곡 (Live)' → '水平線', '곡'. 검색이 빗나갈 때 다시 찾는 데 쓴다."""
    return re.sub(r"\s*[(\[（【].*?[)\]）】]", "", title).split(" - ")[0].strip() or title


def parse_lrc(text: str) -> list[list]:
    lines = []
    for raw in text.splitlines():
        stamps = LRC_LINE.findall(raw)
        words = LRC_LINE.sub("", raw).strip()
        lines += [[int((int(m) * 60 + float(s)) * 1000), words] for m, s in stamps]
    return sorted(lines)


def look_up_track(title: str, artist: str, album: str) -> dict:
    query = urllib.parse.urlencode
    # 표지와 곡 길이: 한국·일본·미국 스토어 순서로 찾고, 제목이 맞는 결과를 고른다
    art, itunes_ms = None, None
    for country in ("KR", "JP", "US"):
        found = get_json("https://itunes.apple.com/search?" + query(
            {"term": f"{artist} {bare_title(title)}", "entity": "song", "limit": 5, "country": country}))
        results = (found or {}).get("results") or []
        if results:
            best = next((r for r in results if bare_title(r.get("trackName", "")).casefold() == bare_title(title).casefold()), results[0])
            art = (best.get("artworkUrl100") or "").replace("100x100bb", "600x600bb") or None
            itunes_ms = best.get("trackTimeMillis")
            break
    # 가사: 시간이 붙은 가사 > 같은 앨범 > 곡 길이가 가까운 것
    candidates = []
    for name in dict.fromkeys((title, bare_title(title))):
        candidates += get_json("https://lrclib.net/api/search?" + query({"track_name": name, "artist_name": artist})) or []
        if any(c.get("syncedLyrics") for c in candidates):
            break

    def score(c: dict) -> float:
        closeness = abs((c.get("duration") or 0) * 1000 - itunes_ms) / 1000 if itunes_ms else 0
        return (8 if c.get("syncedLyrics") else 0) + (3 if (c.get("albumName") or "").casefold() == album.casefold() else 0) - min(closeness, 30) / 10

    best = max(candidates, key=score, default=None)
    duration = (best or {}).get("duration")
    return {"pending": False, "art": art if art and art.startswith("https://") else None,
            "duration_ms": int(duration * 1000) if duration else itunes_ms,
            "instrumental": bool((best or {}).get("instrumental")),
            "lyrics": parse_lrc(best["syncedLyrics"]) if best and best.get("syncedLyrics") else None,
            "plain": bool(best and best.get("plainLyrics") and not best.get("syncedLyrics"))}


def track_info(media: dict) -> dict:
    key = (media.get("title") or "", media.get("artist") or "")
    with tracks_lock:
        # 표지도 가사도 못 찾았으면(네트워크 문제일 수 있음) 5분 뒤 다시 찾는다
        if key in tracks and tracks[key].get("retry_at", math.inf) > time.time():
            return tracks[key]
        if len(tracks) > 20:
            tracks.clear()
        tracks[key] = {"pending": True}

    def work() -> None:
        try:
            info = look_up_track(key[0], key[1], media.get("album") or "")
        except LookupFailed:   # 출구 VPN이 잠깐 끊긴 경우 등: 1분 뒤 다시 묻는다
            info = {"pending": False, "art": None, "duration_ms": None, "instrumental": False, "lyrics": None, "plain": False,
                    "retry_at": time.time() + 60}
        if not info["art"] and not info["lyrics"] and not info["plain"] and not info["instrumental"]:
            info.setdefault("retry_at", time.time() + 300)
        with tracks_lock:
            tracks[key] = info

    threading.Thread(target=work, daemon=True).start()
    return tracks[key]


class Handler(BaseHTTPRequestHandler):
    config: dict = DEFAULT_CONFIG

    def log_message(self, *_args: object) -> None:  # 몇 초마다 읽으므로 접근 로그는 남기지 않는다
        pass

    def send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        # 쿼리는 무시하고 경로로만 고른다. 예전 페이지가 붙여 보내는 쿼리 때문에 404가 나면 새 버전으로 새로고침도 못 한다.
        path, _, query = self.path.partition("?")
        self.path = path
        if path == "/api/presence":
            params = urllib.parse.parse_qs(query)
            presence.update(visible=params.get("v") == ["1"], at=time.time(), who=(params.get("who") or [""])[0][:80],
                            dim=params.get("d") == ["1"], night=params.get("n") == ["1"])
            self.send(204, b"", "text/plain")
        elif self.path == "/api/island":
            self.island()
        elif self.path == "/":
            self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/manifest.json":
            self.send(200, MANIFEST, "application/manifest+json")
        elif self.path in ("/icon-192.png", "/icon-512.png"):
            if self.path not in ICONS:
                ICONS[self.path] = icon_png(int(self.path[6:9]))
            self.send(200, ICONS[self.path], "image/png")
        elif self.path == "/api/apps":
            request = urllib.request.Request(self.config["launcher_url"] + "/apps", headers={"X-Flip5": "1"})
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    self.send(200, response.read(), "application/json; charset=utf-8")
            except (OSError, urllib.error.HTTPError):
                self.send(502, '{"ok": false, "error": "앱 실행기에 연결할 수 없어요"}'.encode("utf-8"), "application/json; charset=utf-8")
        elif self.path == "/api/media":
            request = urllib.request.Request(self.config["launcher_url"] + "/media", headers={"X-Flip5": "1"})
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    media = json.load(response).get("media")
            except (OSError, ValueError, urllib.error.HTTPError):
                self.send(502, '{"ok": false}'.encode(), "application/json")
                return
            body = {"ok": True, "media": media, "track": track_info(media) if media and media.get("title") else None}
            self.send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif self.path == "/api/state":
            body = {**snapshot(self.config), "island_bar": time.time() - island_seen < 6}
            self.send(200, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        else:
            self.send(404, b"not found", "text/plain")

    def island(self) -> None:
        """커버 화면 아일랜드 앱용. 대시보드가 보이면 bar(화면 이름), 안 보이면 show(작은 아일랜드)와 재생 중인 곡의 표지."""
        global island_seen
        now = island_seen = time.time()
        visible = presence["visible"] and now - presence["at"] < PRESENCE_SECONDS
        # 밤(화면을 비우는 시간·화면 끄기)에는 띠도 비운다. 어둡게일 때는 띠도 흐리게(번인·눈부심).
        body = {"show": not visible, "bar": visible and not presence["night"], "who": presence["who"] if visible else "",
                "dim": presence["dim"],
                "dashboard_package": self.config.get("dashboard_package", ""),
                "alerts": len(snapshot(self.config)["alerts"]), "playing": False, "art": None}
        if not visible:
            request = urllib.request.Request(self.config["launcher_url"] + "/media", headers={"X-Flip5": "1"})
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    media = json.load(response).get("media")
            except (OSError, ValueError, urllib.error.HTTPError):
                media = None
            if media and media.get("title"):
                body["playing"] = media.get("state") == "playing"
                body["art"] = track_info(media).get("art")
        self.send(200, json.dumps(body).encode(), "application/json")

    def do_POST(self) -> None:  # noqa: N802
        global screen_off_until
        if self.path == "/api/screen-off":
            if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_address[1]}":
                self.send(403, b'{"ok": false}', "application/json")
                return
            try:
                minutes = float(json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 256)) or b"{}").get("minutes", 0))
            except (ValueError, AttributeError):
                minutes = 0
            screen_off_until = time.time() + max(0.0, min(minutes, 24 * 60)) * 60
            self.send(200, json.dumps({"ok": True, "screen_off_until": screen_off_until}).encode(), "application/json")
            return
        targets = {"/api/wake": ("wake_url", "데스크탑 스위치"), "/api/lighting": ("lighting_url", "데스크탑"),
                   "/api/launch": ("launcher_url", "앱 실행기"), "/api/notify": ("launcher_url", "앱 실행기"),
                   "/api/media-key": ("launcher_url", "앱 실행기"), "/api/buds": ("launcher_url", "앱 실행기")}
        if self.path not in targets:
            self.send(404, b"not found", "text/plain")
            return
        # 폰의 다른 웹페이지가 127.0.0.1로 몰래 보내는 요청을 막는다. 이 화면의 fetch만 받는다.
        if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_address[1]}":
            self.send(403, b'{"ok": false, "error": "forbidden"}', "application/json")
            return
        key, label = targets[self.path]
        if not self.config.get(key):   # 예: 데스크탑 스위치·조명을 안 쓰는 설정
            self.send(501, json.dumps({"ok": False, "error": f"{label} 주소가 설정되지 않았어요"}, ensure_ascii=False).encode("utf-8"),
                      "application/json; charset=utf-8")
            return
        url = self.config[key] + {"/api/launch": "/launch", "/api/notify": "/notify", "/api/media-key": "/media-key",
                                  "/api/buds": "/buds"}.get(self.path, "")
        payload = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096))
        request = urllib.request.Request(url, method="POST", data=payload,
                                         headers={"Content-Type": "application/json", "X-Flip5": "1"})
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                body, code = response.read(), response.status
        except urllib.error.HTTPError as error:
            body, code = error.read(), error.code
        except OSError:
            body, code = json.dumps({"ok": False, "error": f"{label}에 연결할 수 없어요"}, ensure_ascii=False).encode("utf-8"), 502
        self.send(code, body, "application/json; charset=utf-8")


# 원시 문자열이라 JS의 \n 같은 이스케이프가 그대로 브라우저에 간다.
PAGE = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#000000">
<link rel="manifest" href="/manifest.json">
<title>상태</title>
<style>
  :root {
    --bg: #000;
    --fg: #f2f2f2;
    --fg-2: #b8b8b8;
    --fg-3: #8a8a8a;
    --track: #1f1f1f;
    --seg-off: #141414;          /* 꺼진 LED 칸: 하루 종일 같은 자리라 번인을 줄이려고 더 어둡게 */
    --tick: #333;
    --cool: #4fb8b0;
    --warm: #d9a441;
    --hot: #e0703a;
    --crit: #e5484d;
    --ram: #c98a3a;
    --ease: cubic-bezier(.2, .7, .2, 1);
    /* 숫자는 Android 기본 Roboto Condensed: 키가 커서 같은 자리에 더 크게 들어간다 */
    --num: "Roboto Condensed", "sans-serif-condensed", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; background: var(--bg); color: var(--fg); overflow: hidden; }
  body {
    font-family: Roboto, "Noto Sans KR", "Samsung One", system-ui, sans-serif;
    font-variant-numeric: tabular-nums;
    -webkit-font-smoothing: antialiased;
    user-select: none;
    touch-action: none;          /* 밀기를 브라우저 스크롤·뒤로 가기 대신 페이지 넘김으로 받는다 */
  }
  /* 720×720 기준으로 그리고 실제로 보이는 영역에 맞춰 줄인다(커버 화면은 CSS 374×327 정도). */
  .stage {
    position: absolute; left: 50%; top: 50%;
    width: 720px; height: 720px;
    display: grid;
    grid-template-rows: auto 1fr auto;
    padding: 24px 28px;
    transform: translate(-50%, -50%) translate(var(--dx, 0px), var(--dy, 0px)) scale(var(--s, 1));
  }
  .stage.ready { transition: transform 2s var(--ease), opacity 2s var(--ease); }
  /* 가로가 넉넉하면(커버 화면 기본) 게이지는 왼쪽, 세 수치는 오른쪽에 세로로 쌓는다 */
  .stage > :first-child { grid-area: top; }
  .stage > .view { grid-area: main; }
  .stage > .stats { grid-area: side; }
  .stage { grid-template-areas: "top" "main" "side"; }
  .stage.wide { grid-template-columns: 1fr 220px; grid-template-rows: auto 1fr; column-gap: 24px;
                grid-template-areas: "top top" "main side"; }
  .stage.wide .dial { width: 510px; height: 510px; }
  .stage.wide .stats { grid-template-columns: 1fr; gap: 28px; align-self: center; }
  .stage.wide .stats dd { font-size: 60px; }
  body.llm-page .stage.wide { grid-template-columns: 1fr; grid-template-rows: auto 1fr auto; grid-template-areas: "top" "main" "side"; }
  body.llm-page .stage.wide .stats { grid-template-columns: repeat(3, 1fr); gap: 16px; }
  body.llm-page .stage.wide .stats dd { font-size: 52px; }
  body.music-page .stage.wide { grid-template-columns: minmax(0, 1fr); grid-template-areas: "top" "main"; }
  body.music-page .stats { display: none; }
  body.dim .stage { opacity: .45; }
  body.night .stage { display: none; }

  header { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; }
  .who { font-size: 40px; font-weight: 500; white-space: nowrap; min-width: 0; }
  .who span { font-size: 28px; color: var(--fg-3); font-weight: 400; margin-left: 4px; }
  .clock { font-family: var(--num); font-size: 56px; font-weight: 500; line-height: 1; color: var(--fg); white-space: nowrap; }
  .pager { display: flex; gap: 8px; margin-top: 12px; height: 5px; }
  body.island-head #head { display: none; }
  body.island-head .pager { margin-top: 0; }
  .pager i { width: 32px; border-radius: 3px; background: var(--tick); transition: background-color .4s var(--ease); }
  .pager i.on { background: var(--fg-2); }
  .pager i.live { background: var(--cool); }

  /* 경고: 확인 전까지 경고 화면이 판 전체를 덮는다. 빨간 LED 링이 돌아가며 켜지고 가운데서 파동이 퍼진다.
     누르면 확인 처리되어 원래 화면으로 돌아가고, 문제가 남아 있는 동안 시계 옆에 빨간 점만 남긴다. */
  body.alert .clock::before { content: ''; display: inline-block; width: 14px; height: 14px; border-radius: 7px;
                              margin-right: 12px; vertical-align: middle; background: var(--crit); }
  /* 제목 줄이 띠(아일랜드 앱)로 올라가면 빨간 점은 페이지 오른쪽 위에 따로 둔다. 띠는 터치를 받을 수 없어서 여기를 누른다. */
  .alert-dot { display: none; position: absolute; top: 14px; right: 30px; width: 18px; height: 18px; border-radius: 9px; background: var(--crit); }
  body.island-head.alert:not(.unacked) .alert-dot { display: block; }
  .alertbar { display: none; font-size: 36px; font-weight: 500; color: var(--crit); white-space: nowrap; }
  body.unacked .alertbar { display: block; }
  body.unacked #head { display: none; }
  .alert-view { display: none; position: absolute; inset: 100px 0 0; background: var(--bg); place-items: center; }
  body.unacked .alert-view { display: grid; }
  body.unacked .view, body.unacked .stats { visibility: hidden; }
  .alert-view .ring { position: relative; width: 540px; height: 540px; }
  .alert-view svg { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; }
  .alert-seg { stroke: var(--crit); stroke-width: 9; stroke-linecap: round; opacity: .15;
               animation: chase 1.2s linear infinite; }
  @keyframes chase { 0% { opacity: 1; } 45%, 100% { opacity: .15; } }
  .ripple { fill: none; stroke: var(--crit); stroke-width: 4; transform-box: view-box; transform-origin: 220px 220px;
            opacity: 0; animation: ripple 2.4s var(--ease) infinite; }
  .ripple:nth-of-type(2) { animation-delay: .8s; }
  .ripple:nth-of-type(3) { animation-delay: 1.6s; }
  @keyframes ripple { from { transform: scale(.3); opacity: .9; } to { transform: scale(.95); opacity: 0; } }
  .alert-text { position: absolute; inset: 0; display: grid; grid-template-columns: minmax(0, 1fr); align-content: center;
                justify-items: center; text-align: center; padding: 0 96px; }
  .alert-text > * { max-width: 100%; }
  .alert-who { font-size: 40px; color: var(--fg-2); white-space: nowrap; }
  .alert-what { font-size: 72px; font-weight: 500; line-height: 1.1; color: var(--crit); margin-top: 8px; }
  .alert-hint { font-size: 26px; color: var(--fg-3); margin-top: 20px; }

  /* 위로 밀면 올라오는 앱 메뉴 */
  .menu { display: none; position: absolute; inset: 0; background: var(--bg); padding: 24px 28px;
          grid-template-rows: auto 1fr; gap: 16px; }
  body.menu-open .menu { display: grid; animation: rise .28s var(--ease); }
  @keyframes rise { from { transform: translateY(40px); opacity: 0; } }
  .menu-head { display: flex; align-items: baseline; justify-content: space-between; }
  .menu-head b { font-size: 40px; font-weight: 500; }
  .menu-head span { font-size: 24px; color: var(--fg-3); }
  .menu button { font: inherit; color: var(--fg); background: #111; border: 1px solid #262626; cursor: pointer; }
  .menu button:active { background: #1c1c1c; }
  .menu button:disabled { opacity: .35; }
  .close { font-size: 28px !important; border-radius: 28px; padding: 10px 28px; }
  /* 칸은 4열 고정 크기로 두고, 넘치면 메뉴 안에서 위아래로 스크롤한다(맨 위에서 아래로 밀면 메뉴가 닫힌다) */
  .tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); grid-auto-rows: 186px; gap: 14px; min-height: 0;
           overflow-y: auto; overscroll-behavior: contain; scrollbar-width: none; padding-bottom: 8px;
           touch-action: pan-y; }   /* 페이지 전체는 touch-action: none이라 여기만 세로 스크롤을 허용한다 */
  .tiles::-webkit-scrollbar { display: none; }
  .tile { border-radius: 20px; padding: 18px 20px; text-align: left; display: grid; align-content: space-between; min-width: 0; }
  .tile { grid-template-columns: minmax(0, 1fr); }
  .tile b { font-size: 30px; font-weight: 500; white-space: nowrap; overflow: hidden; }
  .tile span { font-size: 22px; color: var(--fg-3); }
  .tile.app b { color: var(--fg); }
  .tile.app { background: #161616 !important; }
  .tile.on span { color: var(--cool); }
  .tile.warn span { color: var(--crit); }
  /* 메뉴 > 경고 목록: 지금 경고(빨강, 누르면 경고 화면) + 최근에 해소된 경고(회색) */
  .alertlist { display: none; align-content: start; gap: 10px; min-height: 0; overflow: hidden; }
  body.alerts-open .tiles { display: none; }
  body.alerts-open .alertlist { display: grid; }
  .arow { display: grid; grid-template-columns: 14px minmax(0, 1fr) auto; gap: 18px; align-items: center;
          padding: 14px 22px; border-radius: 18px; background: #111; border: 1px solid #1c1c1c; text-align: left; }
  .arow i { width: 14px; height: 14px; border-radius: 7px; background: #3a3a3a; }
  .arow.live i { background: var(--crit); }
  .arow span { min-width: 0; }
  .arow b { display: block; font-size: 28px; font-weight: 500; white-space: nowrap; }
  .arow.live b { color: var(--crit); }
  .arow small { display: block; font-size: 22px; color: var(--fg-3); white-space: nowrap; }
  .arow time { font-family: var(--num); font-size: 24px; color: var(--fg-3); white-space: nowrap; }
  .alertlist .empty { font-size: 28px; color: var(--fg-3); text-align: center; padding-top: 80px; }
  .lightpanel { display: none; grid-template-columns: 280px 1fr; gap: 36px; align-items: center; }
  body.light-open .tiles { display: none; }
  body.light-open .lightpanel { display: grid; }
  .swatch { width: 280px; height: 280px; border-radius: 50%; background: var(--sw, #fff); opacity: var(--sb, 1);
            -webkit-mask: radial-gradient(circle, transparent 104px, #000 106px); mask: radial-gradient(circle, transparent 104px, #000 106px); }
  .swatch.breathing { animation: breathe 3s ease-in-out infinite; }
  @keyframes breathe { 50% { opacity: calc(var(--sb, 1) * .25); } }
  .swatch.rainbow { background: conic-gradient(#e5484d, #d9a441, #8fd14f, #4fb8b0, #4f7fd9, #b04fd9, #e5484d); animation: spin 6s linear infinite; }
  .swatch.off { background: #1a1a1a; }
  .lightpanel .note { font-size: 24px; color: var(--fg-3); margin-top: 16px; text-align: center; }
  .chips { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
  .chip { font-size: 30px !important; border-radius: 16px; padding: 20px 8px; }
  .chip.on { border-color: var(--cool) !important; color: var(--cool) !important; }
  .chips + .label { margin-top: 24px; }
  .label { font-size: 24px; color: var(--fg-3); margin-bottom: 10px; display: flex; justify-content: space-between; }
  .label output { color: var(--fg-2); font-family: var(--num); }
  .chips.four { grid-template-columns: repeat(4, 1fr); }
  /* 색상·채도·밝기 슬라이더: 막대 자체가 고를 수 있는 색을 보여 준다 */
  .slider { -webkit-appearance: none; appearance: none; width: 100%; height: 48px; margin: 0 0 18px; border-radius: 24px;
            background: var(--track-bg); outline: none; touch-action: none; }
  .slider::-webkit-slider-thumb { -webkit-appearance: none; width: 48px; height: 48px; border-radius: 50%;
            background: var(--thumb, #fff); border: 4px solid #000; box-shadow: 0 0 0 2px var(--fg); }
  #hue { --track-bg: linear-gradient(90deg, #f00, #ff0, #0f0, #0ff, #00f, #f0f, #f00); }

  .view { align-self: center; justify-self: center; }
  .view[hidden] { display: none; }

  /* 게이지 화면 */
  .dial { position: relative; width: 472px; height: 472px; }
  .dial svg { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; }
  .seg { stroke-width: 9; stroke-linecap: round; transition: stroke .25s var(--ease); }
  .arc { fill: none; stroke-linecap: round; transition: stroke-dashoffset .9s var(--ease), stroke .9s var(--ease), opacity .4s; }
  .pump { transform-box: view-box; transform-origin: 220px 220px; animation: spin var(--pump, 10s) linear infinite; }
  .pump.still { animation-play-state: paused; }
  @keyframes spin { to { transform: rotate(360deg); } }
  #spark { fill: none; stroke-width: 3; stroke-linejoin: round; stroke-linecap: round; transition: stroke .9s; }
  /* 링 안쪽 폭(약 70%)을 넘지 않게 한 칸으로 묶는다. 넘으면 fitText가 글자를 줄인다 */
  .reading { position: absolute; inset: 0; display: grid; grid-template-columns: minmax(0, 1fr); align-content: center;
             justify-items: center; padding: 0 76px; text-align: center; pointer-events: none; }
  .reading > * { max-width: 100%; }
  .metric { font-size: 32px; color: var(--fg-2); }
  .value { font-family: var(--num); font-size: 220px; font-weight: 500; line-height: .95; letter-spacing: -2px; }
  .value sup { font-size: 72px; font-weight: 400; vertical-align: top; position: relative; top: 26px; margin-left: 2px; letter-spacing: 0; color: var(--fg-2); }
  .value.small { font-size: 150px; }
  .value.off { font-family: inherit; font-size: 88px; font-weight: 400; letter-spacing: 0; color: var(--fg-2); }
  /* 링 아래쪽은 폭이 좁아서 보조 문구는 가운데 80%만 쓴다 */
  .sub { margin-top: 8px; font-size: 30px; color: var(--fg-3); white-space: nowrap; max-width: 80% !important; }
  .sub b { font-weight: 500; margin-right: 8px; }
  .wake { margin-top: 20px; justify-self: center; pointer-events: auto;
          font: inherit; font-size: 32px; font-weight: 500; color: #000; background: var(--fg);
          border: 0; border-radius: 40px; padding: 16px 48px; }
  .wake:active { transform: scale(.97); }
  .wake:disabled { background: var(--track); color: var(--fg-2); }
  .wake[hidden] { display: none; }

  /* 로컬 LLM 화면: 왼쪽 속도, 오른쪽 전문가(expert) 맵 */
  .llm { display: grid; grid-template-columns: minmax(0, 1fr) 312px; gap: 36px; align-items: center; width: 100%; }
  .llm .state { font-size: 30px; color: var(--fg-2); min-width: 0; }
  .llm .state .model { display: block; font-size: 26px; color: var(--fg-3); white-space: nowrap; margin-top: 2px; }
  .llm .state b { font-weight: 500; color: var(--cool); }
  .llm .speed { font-family: var(--num); font-size: 184px; font-weight: 500; line-height: 1; letter-spacing: -2px; margin-top: 4px; }
  .llm .speed small { font-family: Roboto, sans-serif; font-size: 36px; font-weight: 400; letter-spacing: 0; color: var(--fg-2); margin-left: 8px; }
  .llm .prefill { font-size: 28px; color: var(--fg-3); margin-top: 8px; }
  #tokline { width: 100%; height: 72px; margin-top: 16px; overflow: visible; }
  #tokline polyline { fill: none; stroke: var(--cool); stroke-width: 3; stroke-linejoin: round; }
  .map { display: grid; grid-template-columns: repeat(24, 11px); gap: 2px; }
  .map i { width: 11px; height: 11px; border-radius: 2px; background: var(--cool); opacity: .18; transition: opacity .6s var(--ease); }
  .map i.ram { background: var(--ram); }
  .map i.hot { animation: flash .9s var(--ease); }
  @keyframes flash { 0% { opacity: 1; } }
  .legend { display: flex; gap: 20px; margin-top: 12px; font-size: 22px; color: var(--fg-3); }
  .legend i { display: inline-block; width: 12px; height: 12px; border-radius: 2px; margin-right: 8px; background: var(--cool); }
  .legend i.ram { background: var(--ram); }

  .stats { margin: 0; display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }
  .stats div { min-width: 0; }
  .stats dt { font-size: 24px; color: var(--fg-3); }
  .stats dd { margin: 0; font-family: var(--num); font-size: 52px; font-weight: 500; line-height: 1.1; color: var(--fg); white-space: nowrap; }
  .stats small { display: block; font-size: 22px; color: var(--fg-3); white-space: nowrap; }
  /* fitText가 줄여도 안 들어가면 두 줄로 넘긴다(잘라서 숨기지 않는다) */
  .fit-wrap { white-space: normal !important; word-break: keep-all; overflow-wrap: anywhere; line-height: 1.15; }
  /* 한국어는 글자 단위가 아니라 띄어쓰기 단위로 줄을 바꾼다 */
  body { word-break: keep-all; }

  /* 음악 화면: 왼쪽 턴테이블(앨범 표지가 가운데 라벨로 돈다), 오른쪽 곡 정보와 가사 세 줄 */
  .music { display: grid; grid-template-columns: 360px minmax(0, 1fr); gap: 28px; align-items: center; width: 100%; }
  .deck { position: relative; width: 360px; height: 360px; }
  .record, .sheen { position: absolute; left: 0; top: 20px; width: 310px; height: 310px; border-radius: 50%; }
  /* 픽처 디스크: 앨범 표지가 판 전체에 찍혀 판과 한 몸으로 돈다. 그 위에 홈·가장자리·가운데 고리를 얹는다.
     홈 간격이 화면 화소보다 촘촘하면 물결무늬가 생겨서 6px 간격으로 부드럽게 그린다 */
  .record { background: #121212; border: 2px solid #262626; overflow: hidden;
            animation: spin 3.2s linear infinite; animation-play-state: paused; }
  .record::after { content: ''; position: absolute; inset: 0; border-radius: 50%; pointer-events: none;
                   background: radial-gradient(circle, transparent 0 15%, rgba(0,0,0,.6) 15.5% 17%, transparent 17.5%),
                               repeating-radial-gradient(circle, rgba(0,0,0,.18) 0 1px, transparent 3px 4px, rgba(0,0,0,.18) 6px);
                   box-shadow: inset 0 0 0 10px #0c0c0c; }
  .music.playing .record { animation-play-state: running; }
  /* 홈의 빛 반사: 돌지 않으므로 레코드가 도는 느낌이 살아난다 */
  .sheen { pointer-events: none; background: conic-gradient(from 20deg, transparent 0deg 18deg, rgba(255,255,255,.07) 38deg, transparent 58deg 198deg,
                                                         rgba(255,255,255,.05) 218deg, transparent 238deg); }
  .disc-art { position: absolute; inset: 0; display: grid; place-items: center; }
  .disc-art img { width: 100%; height: 100%; object-fit: cover; filter: brightness(.85); }
  .disc-art i { position: absolute; z-index: 1; width: 12px; height: 12px; border-radius: 50%; background: #000; border: 2px solid #555; }
  .arm { position: absolute; left: 290px; top: 0; width: 60px; height: 360px; transform-origin: 30px 30px;
         transform: rotate(var(--arm, 0deg)); transition: transform 1.2s var(--ease); }
  .song { min-width: 0; display: grid; grid-template-columns: minmax(0, 1fr); }
  .song-title { font-size: 44px; font-weight: 500; white-space: nowrap; }
  .song-artist { font-size: 26px; color: var(--fg-2); white-space: nowrap; margin-top: 4px; }
  .lyrics { margin-top: 16px; height: 210px; display: grid; grid-template-columns: minmax(0, 1fr); align-content: center; gap: 14px; overflow: hidden; }
  /* 한국어는 띄어쓰기에서 줄을 바꾸고, 띄어쓰기 없는 일본어·중국어 줄은 칸 끝에서 글자 단위로 바꾼다 */
  .lyrics p { margin: 0; overflow-wrap: anywhere; }
  .lyrics .prev, .lyrics .next { font-size: 26px; color: var(--fg-3); white-space: nowrap; }
  .lyrics .cur { font-size: 38px; font-weight: 500; line-height: 1.2; color: var(--fg); }
  .lyrics .cur.dim { font-size: 28px; font-weight: 400; color: var(--fg-3); }
  .lyrics.shift { animation: lyric .45s var(--ease); }
  @keyframes lyric { from { transform: translateY(28px); opacity: .3; } }
  .progress { height: 4px; border-radius: 2px; background: var(--track); overflow: hidden; margin-top: 16px; }
  .progress i { display: block; height: 100%; width: 0; background: var(--cool); transition: width .25s linear; }
  .ptime { display: flex; justify-content: space-between; margin-top: 8px; font-family: var(--num); font-size: 24px; color: var(--fg-3); }
  .controls { display: flex; justify-content: center; align-items: center; gap: 28px; margin-top: 10px; }
  .controls button { display: grid; place-items: center; width: 80px; height: 80px; border-radius: 50%; padding: 0;
                     color: var(--fg); background: none; border: 1px solid #2a2a2a; }
  .controls button:active { background: #1c1c1c; }
  .controls button.main { width: 96px; height: 96px; background: #161616; }
  .controls svg { width: 34px; height: 34px; fill: currentColor; }
  .controls button.main svg { width: 40px; height: 40px; }
  .controls .pause { display: none; }
  .music.playing .controls .pause { display: block; }
  .music.playing .controls .play { display: none; }

  .fade { transition: opacity .35s var(--ease); }
  .fade.out { opacity: 0; }
</style>
</head>
<body>
<div class="stage" id="stage">
  <div>
    <header class="fade" id="head"><div class="who" id="who">연결 중</div><div class="clock" id="clock"></div></header>
    <i class="alert-dot" aria-hidden="true"></i>
    <div class="alertbar" id="alertbar"></div>
    <div class="pager" id="pager"></div>
  </div>

  <div class="view fade" id="gauge-view">
    <div class="dial">
      <svg viewBox="0 0 440 440" aria-hidden="true">
        <g id="ticks"></g>
        <g id="segs"></g>
        <circle class="arc" id="load-track" cx="220" cy="220" r="160" stroke="var(--track)" stroke-width="8"></circle>
        <circle class="arc" id="load" cx="220" cy="220" r="160" stroke="var(--fg-2)" stroke-width="8"></circle>
        <g class="pump still" id="pump"><circle cx="220" cy="220" r="144" fill="none" stroke="var(--tick)" stroke-width="3" stroke-dasharray="2 10"></circle></g>
        <line x1="150" y1="418" x2="290" y2="418" stroke="var(--track)" stroke-width="2"></line>
        <polyline id="spark" points=""></polyline>
      </svg>
      <div class="reading" id="reading">
        <div class="metric" id="metric"></div>
        <div class="value" id="value">--</div>
        <div class="sub" id="sub"></div>
        <button type="button" class="wake" id="wake" hidden>켜기</button>
      </div>
    </div>
  </div>

  <div class="view fade llm" id="llm-view" hidden>
    <div>
      <div class="state" id="llm-state"></div>
      <div class="speed" id="llm-speed"></div>
      <div class="prefill" id="llm-prefill"></div>
      <svg id="tokline" viewBox="0 0 300 72" preserveAspectRatio="none" aria-hidden="true"><polyline points=""></polyline></svg>
    </div>
    <div>
      <div class="map" id="map"></div>
      <div class="legend"><span><i></i>GPU</span><span><i class="ram"></i>RAM</span><span id="map-note"></span></div>
    </div>
  </div>

  <div class="view fade music" id="music-view" hidden>
    <div class="deck">
      <div class="record"><div class="disc-art"><img id="art" alt="" hidden><i></i></div></div>
      <div class="sheen"></div>
      <svg class="arm" id="arm" viewBox="0 0 60 360" aria-hidden="true">
        <rect x="20" y="0" width="20" height="14" rx="3" fill="#2a2a2a"></rect>
        <circle cx="30" cy="30" r="22" fill="#161616" stroke="#333" stroke-width="2"></circle>
        <line x1="30" y1="30" x2="30" y2="318" stroke="#9a9a9a" stroke-width="5" stroke-linecap="round"></line>
        <rect x="21" y="312" width="18" height="40" rx="4" fill="#d0d0d0"></rect>
        <circle cx="30" cy="30" r="8" fill="#555"></circle>
      </svg>
    </div>
    <div class="song">
      <div class="song-title" id="song-title"></div>
      <div class="song-artist" id="song-artist"></div>
      <div class="lyrics" id="lyrics"><p class="prev" id="ly-prev"></p><p class="cur" id="ly-cur"></p><p class="next" id="ly-next"></p></div>
      <div class="progress"><i id="prog"></i></div>
      <div class="ptime"><span id="t-pos"></span><span id="t-dur"></span></div>
      <div class="controls" id="controls">
        <button type="button" data-media="previous" aria-label="이전 곡"><svg viewBox="0 0 24 24"><path d="M6 5h2v14H6zM20 5v14L9 12z"/></svg></button>
        <button type="button" class="main" data-media="play-pause" aria-label="재생·일시 정지">
          <svg class="play" viewBox="0 0 24 24"><path d="M7 4v16l13-8z"/></svg>
          <svg class="pause" viewBox="0 0 24 24"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>
        </button>
        <button type="button" data-media="next" aria-label="다음 곡"><svg viewBox="0 0 24 24"><path d="M16 5h2v14h-2zM4 5v14l11-7z"/></svg></button>
      </div>
    </div>
  </div>

  <dl class="stats fade" id="stats"></dl>

  <div class="menu" id="menu">
    <div class="menu-head"><div><b id="menu-title">메뉴</b> <span>아래로 밀면 닫혀요</span></div><button type="button" class="close" id="menu-close">닫기</button></div>
    <div class="tiles" id="tiles">
      <button type="button" class="tile app" data-app="youtube"><b>YouTube</b><span id="a-youtube">Morphe</span></button>
      <button type="button" class="tile app" data-app="music"><b>YT Music</b><span id="a-music">Morphe</span></button>
      <button type="button" class="tile app" data-app="yeolpumta"><b>열품타</b><span id="a-yeolpumta"></span></button>
      <button type="button" class="tile app" data-app="netflix"><b>Netflix</b><span id="a-netflix"></span></button>
      <button type="button" class="tile app" data-app="settings"><b>설정</b><span id="a-settings">폰 설정</span></button>
      <button type="button" class="tile" data-act="light"><b>PC 조명</b><span id="t-light"></span></button>
      <button type="button" class="tile" data-act="wake"><b>데스크탑 켜기</b><span id="t-wake"></span></button>
      <button type="button" class="tile" data-act="buds"><b>버즈 연결</b><span id="t-buds"></span></button>
      <button type="button" class="tile" data-act="rotate"><b>자동 넘김</b><span id="t-rotate"></span></button>
      <button type="button" class="tile" data-act="alerts"><b>경고 목록</b><span id="t-alerts"></span></button>
      <button type="button" class="tile" data-act="mute"><b>경고 소리</b><span id="t-mute"></span></button>
      <button type="button" class="tile" data-act="dim"><b>어둡게</b><span id="t-dim"></span></button>
      <button type="button" class="tile" data-act="off"><b>화면 끄기</b><span>만지면 다시 켜져요</span></button>
    </div>
    <div class="alertlist" id="alertlist"></div>
    <div class="lightpanel">
      <div><div class="swatch" id="swatch"></div><div class="note" id="light-note"></div></div>
      <div>
        <div class="label">효과</div>
        <div class="chips four" id="light-effects"></div>
        <div class="label" style="margin-top: 24px">색상 <output id="hue-out"></output></div>
        <input type="range" class="slider" id="hue" min="0" max="359" step="1">
        <div class="label">채도 <output id="sat-out"></output></div>
        <input type="range" class="slider" id="sat" min="0" max="100" step="1">
        <div class="label">밝기 <output id="bri-out"></output></div>
        <input type="range" class="slider" id="bri" min="5" max="100" step="5">
      </div>
    </div>
  </div>

  <div class="alert-view" id="alert-view">
    <div class="ring">
      <svg viewBox="0 0 440 440" aria-hidden="true">
        <g id="alert-segs"></g>
        <circle class="ripple" cx="220" cy="220" r="200"></circle>
        <circle class="ripple" cx="220" cy="220" r="200"></circle>
        <circle class="ripple" cx="220" cy="220" r="200"></circle>
      </svg>
      <div class="alert-text">
        <div class="alert-who" id="alert-who"></div>
        <div class="alert-what" id="alert-what"></div>
        <div class="alert-hint">눌러서 확인</div>
      </div>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
const NS = 'http://www.w3.org/2000/svg';
const SWEEP = 270, SEGS = 54;           // 아래쪽 90도를 비운 270도 링을 54칸으로 나눈다
let state = null, pages = [], index = 0, rotateTimer = null, loadedVersion = null;

// ---- 게이지 그리기 ----
const polar = (r, a) => [220 + r * Math.cos(a), 220 + r * Math.sin(a)];
const segs = [];
for (let i = 0; i < SEGS; i++) {
  const a = (135 + SWEEP * (i + .5) / SEGS) * Math.PI / 180;
  const [x1, y1] = polar(184, a), [x2, y2] = polar(204, a);
  const line = document.createElementNS(NS, 'line');
  Object.entries({ x1, y1, x2, y2, class: 'seg', stroke: 'var(--seg-off)' }).forEach(([k, v]) => line.setAttribute(k, v));
  line.style.transitionDelay = `${i * 10}ms`;   // 값이 바뀌면 칸이 차례로 켜진다
  $('segs').appendChild(line);
  segs.push(line);
}
// 경고 링: 한 바퀴(360도)를 54칸으로, 칸마다 늦게 시작해 빨간 불이 돌아간다
for (let i = 0; i < SEGS; i++) {
  const a = (-90 + 360 * i / SEGS) * Math.PI / 180;
  const [x1, y1] = polar(196, a), [x2, y2] = polar(216, a);
  const line = document.createElementNS(NS, 'line');
  Object.entries({ x1, y1, x2, y2, class: 'alert-seg' }).forEach(([k, v]) => line.setAttribute(k, v));
  line.style.animationDelay = `${(i / SEGS * 1.2).toFixed(3)}s`;
  $('alert-segs').appendChild(line);
}
for (let i = 0; i <= 10; i++) {
  const a = (135 + SWEEP * i / 10) * Math.PI / 180, major = i % 5 === 0;
  const [x1, y1] = polar(214, a), [x2, y2] = polar(major ? 226 : 220, a);
  const line = document.createElementNS(NS, 'line');
  Object.entries({ x1, y1, x2, y2, stroke: major ? 'var(--fg-3)' : 'var(--tick)', 'stroke-width': major ? 3 : 2 })
    .forEach(([k, v]) => line.setAttribute(k, v));
  $('ticks').appendChild(line);
}
function setupArc(el, r) {
  const length = 2 * Math.PI * r * SWEEP / 360;
  el.style.strokeDasharray = `${length} ${2 * Math.PI * r}`;
  el.setAttribute('transform', 'rotate(135 220 220)');
  el.dataset.length = length;
  el.style.strokeDashoffset = length;
}
const setArc = (el, ratio) => { el.style.strokeDashoffset = el.dataset.length * (1 - Math.max(0, Math.min(1, ratio ?? 0))); };
setupArc($('load-track'), 160); setupArc($('load'), 160); setArc($('load-track'), 1);

const tempColor = t => t == null ? 'var(--fg-3)' : t < 55 ? 'var(--cool)' : t < 72 ? 'var(--warm)' : t < 85 ? 'var(--hot)' : 'var(--crit)';
const loadColor = p => p == null ? 'var(--fg-3)' : p < 60 ? 'var(--cool)' : p < 85 ? 'var(--warm)' : 'var(--crit)';
// 칸마다 자기 위치의 색을 갖는다: 온도 눈금(0~100℃)이나 점유율 눈금. 진행률은 한 색.
const segColor = (scale, t) => scale === 'temp' ? tempColor(t * 100) : scale === 'load' ? loadColor(t * 100) : 'var(--cool)';
// 숫자를 해석하지 않아도 되게 상태를 한 단어로. 색은 링과 같다.
const tempStatus = t => t < 55 ? ['여유', 'var(--cool)'] : t < 72 ? ['보통', 'var(--warm)'] : t < 85 ? ['뜨거움', 'var(--hot)'] : ['위험', 'var(--crit)'];
const loadStatus = p => p < 60 ? ['여유', 'var(--cool)'] : p < 85 ? ['바쁨', 'var(--warm)'] : ['포화', 'var(--crit)'];
function statusOf(page) {
  if (page.status !== undefined) return page.status;
  if (page.main == null) return null;
  return page.scale === 'temp' ? tempStatus(page.main * 100) : page.scale === 'load' ? loadStatus(page.main * 100) : null;
}

function drawGauge(page) {
  const lit = Math.round(Math.max(0, Math.min(1, page.main ?? 0)) * SEGS);
  segs.forEach((line, i) => line.setAttribute('stroke', i < lit ? segColor(page.scale, (i + .5) / SEGS) : 'var(--seg-off)'));
  const showLoad = page.load != null;
  $('load').style.opacity = $('load-track').style.opacity = showLoad ? 1 : 0;
  setArc($('load'), page.load);
  // 펌프: 점유율이 높을수록 빨리 돈다(0%면 멈춤)
  const spin = page.spin ?? page.load;
  $('pump').classList.toggle('still', !spin);
  $('pump').style.setProperty('--pump', `${(12 - 10.8 * Math.min(1, spin || 0)).toFixed(2)}s`);
  const series = (page.spark || []).filter(v => typeof v === 'number');
  if (series.length > 1) {
    const lo = Math.min(...series), hi = Math.max(...series), span = Math.max(hi - lo, 8);
    const mid = (hi + lo) / 2;
    $('spark').setAttribute('points', series.map((v, i) =>
      `${(150 + 140 * i / (series.length - 1)).toFixed(1)},${(394 - (v - mid) / span * 40).toFixed(1)}`).join(' '));
    $('spark').setAttribute('stroke', page.sparkColor || 'var(--fg-3)');
  } else {
    $('spark').setAttribute('points', '');
  }
}

// ---- LLM 전문가 맵 ----
const cells = [];
for (let i = 0; i < 576; i++) { const c = document.createElement('i'); $('map').appendChild(c); cells.push(c); }
function drawLlm(page) {
  const b = page.llm;
  $('llm-state').innerHTML = '';
  const st = document.createElement('b');
  st.textContent = { busy: '생성 중', idle: '대기', asleep: '잠듦', loading: '불러오는 중' }[b.state] || b.state;
  // 모델 이름은 따로 한 줄. GGUF 양자화 꼬리표(-ud-q4_k_xl, .gguf 등)는 작은 화면에서 의미가 적어 뺀다
  const model = document.createElement('span');
  model.className = 'model';
  model.textContent = (b.model || '').replace(/\.gguf$/i, '').replace(/[-_.](ud[-_])?(i?q\d[\w-]*|bf16|f16|fp8)$/i, '');
  $('llm-state').append(st, model);
  const speed = b.state === 'busy' && b.tok_s ? Math.round(b.tok_s) : null;
  $('llm-speed').innerHTML = speed == null ? '–' : `${speed}<small>tok/s</small>`;
  $('llm-prefill').textContent = b.state === 'loading' ? `불러오기 ${pct(b.load_percent)}`
    : b.prefill_tok_s ? `프리필 ${fmt(b.prefill_tok_s)} tok/s` : `최고 ${fmt(b.best_tok_s)} tok/s`;
  const hist = b.tok_history || [];
  const top = Math.max(1, ...hist);
  $('tokline').querySelector('polyline').setAttribute('points',
    hist.map((v, i) => `${(300 * i / Math.max(1, hist.length - 1)).toFixed(1)},${(68 - v / top * 64).toFixed(1)}`).join(' '));
  const tiers = b.tiers || '', heat = b.heat || '';
  cells.forEach((c, i) => {
    c.classList.toggle('ram', tiers[i] > '0');
    const h = +(heat[i] || 0);
    c.style.opacity = (.18 + h / 9 * .82).toFixed(2);
    if (h >= 5) { c.classList.remove('hot'); void c.offsetWidth; c.classList.add('hot'); }   // 방금 라우팅된 전문가가 번쩍인다
  });
  $('map-note').textContent = b.experts_gpu == null ? '' : `GPU ${pct(b.experts_gpu)}`;
}

// ---- 형식 ----
const pct = v => v == null ? '–' : `${Math.round(v)}%`;
const gb = (used, total) => used == null || !total ? '–' : `${(used / 1024).toFixed(1)} / ${(total / 1024).toFixed(1)} GB`;
const deg = v => v == null ? '–' : `${Math.round(v)}°`;
const fmt = v => v == null ? '–' : v >= 1e4 ? `${(v / 1000).toFixed(1)}k` : Math.round(v).toLocaleString('ko-KR');
const mmss = s => s == null ? '–' : `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, '0')}`;
// 가동 시간은 큰 단위만 값으로, 나머지는 작은 글씨로("32일" / "12시간")
function uptime(s) {
  if (s == null) return ['–', ''];
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return d ? [`${d}일`, `${h}시간`] : h ? [`${h}시간`, `${m}분`] : [`${m}분`, ''];
}
const hhmm = epoch => { const t = new Date(epoch * 1000); return `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`; };
const osLabel = d => d.os === 'Linux' ? 'Ubuntu' : d.os === 'Windows' ? 'Windows' : '';

// ---- 화면 목록: 돌고 있는 작업이 먼저, 꺼진 기기는 한 장 ----
function buildPages(devices) {
  const live = [], out = [];
  for (const d of devices) {
    if (!d.online) {
      out.push({ key: d.id + ':off', device: d.id, off: true, wake: d.id === 'desktop', who: d.name, value: '꺼짐', metric: '응답 없음',
        sub: d.last_seen ? `마지막 응답 ${hhmm(d.last_seen)}` : '아직 응답한 적 없음', main: 0, scale: 'none', load: null, stats: [] });
      continue;
    }
    const os = osLabel(d), h = d.history || {};
    const memory = ['메모리', pct(d.ram), gb(d.ram_used_mb, d.ram_total_mb)];
    const vram = ['VRAM', d.gpu_mem_total_mb ? pct(d.gpu_mem_used_mb / d.gpu_mem_total_mb * 100) : '–', gb(d.gpu_mem_used_mb, d.gpu_mem_total_mb)];
    const w = d.workloads || {};
    const b = w.basalt, c = w.comfyui;
    // 작은 화면이라 필요할 때만 끼운다: ComfyUI는 생성 중일 때, Basalt는 떠 있을 때(쉬면 꺼지는 서버).
    // 둘 중 하나라도 화면에 나오면 같은 GPU 정보가 거기 있으니 GPU 화면은 뺀다.
    let busyGpu = false;
    if (c && (c.running || c.pending)) {
      busyGpu = true;
      const progress = c.elapsed_s != null && c.typical_s ? Math.min(.99, c.elapsed_s / c.typical_s) : null;
      live.push({ key: d.id + ':video', device: d.id, who: c.kind === 'image' ? '이미지 생성' : '영상 생성', os: 'ComfyUI',
        value: progress == null ? mmss(c.elapsed_s) : String(Math.round(progress * 100)), unit: progress == null ? '' : '%',
        small: progress == null, metric: progress == null ? '경과 시간' : '진행률',
        sub: c.running ? `${mmss(c.elapsed_s)}${c.typical_s ? ` / ${mmss(c.typical_s)}` : ''}` : '',
        main: progress ?? 0, scale: 'progress', status: c.running ? ['생성 중', 'var(--cool)'] : ['대기', 'var(--fg-2)'],
        load: (d.gpu ?? 0) / 100, spark: h.gpu_temp, sparkColor: tempColor(d.gpu_temp),
        stats: [['대기열', `${c.running} · ${c.pending}`, '실행 · 대기'], ['GPU', deg(d.gpu_temp), `점유율 ${pct(d.gpu)}`], vram] });
    }
    if (b) {
      busyGpu = true;
      live.push({ key: d.id + ':llm', device: d.id, kind: 'llm', who: '로컬 LLM', os: 'Basalt', llm: b,
        stats: [['캐시 적중', pct(b.cache_hit), b.prompt_tokens ? `${fmt(b.reused_tokens)} / ${fmt(b.prompt_tokens)} 토큰` : ''],
                vram, ['요청', fmt(b.requests), b.queued ? `대기 ${b.queued}` : `슬롯 ${b.slots_active ?? 0}/${b.slots_total ?? 1}`]] });
    }
    if (d.id === 'flip5') {
      out.push({ key: 'flip5', device: d.id, who: d.name, value: d.cpu_temp == null ? '–' : String(Math.round(d.cpu_temp)), unit: '°',
        metric: 'CPU 온도', sub: '', main: (d.cpu_temp ?? 0) / 100, scale: 'temp', load: null,
        spark: h.cpu_temp, sparkColor: tempColor(d.cpu_temp),
        stats: [memory, ['배터리', deg(d.battery_temp), '온도'], ['저장공간', pct(d.disk), '']] });
      continue;
    }
    const base = [memory, ['디스크', pct(d.disk), d.disk_used_gb == null ? '' : `${Math.round(d.disk_used_gb)} / ${Math.round(d.disk_total_gb)} GB`],
                  ['가동', ...uptime(d.uptime_seconds)]];
    if (d.cpu_temp != null) {
      out.push({ key: d.id + ':cpu', device: d.id, who: d.name, os, value: String(Math.round(d.cpu_temp)), unit: '°', metric: 'CPU 온도',
        sub: `점유율 ${pct(d.cpu)}`, main: d.cpu_temp / 100, scale: 'temp', load: (d.cpu ?? 0) / 100,
        spark: h.cpu_temp, sparkColor: tempColor(d.cpu_temp), stats: base });
    } else {
      out.push({ key: d.id + ':cpu', device: d.id, who: d.name, os, value: d.cpu == null ? '–' : String(Math.round(d.cpu)), unit: '%',
        metric: 'CPU 점유율', sub: d.ram == null ? '' : `메모리 ${pct(d.ram)}`, main: (d.cpu ?? 0) / 100, scale: 'load',
        load: (d.ram ?? 0) / 100, spin: (d.cpu ?? 0) / 100, spark: h.cpu, sparkColor: loadColor(d.cpu), stats: base });
    }
    // GPU가 작업 화면에 이미 나오면 GPU 화면은 뺀다
    if (d.gpu_temp != null && !busyGpu) {
      out.push({ key: d.id + ':gpu', device: d.id, who: d.name, os, value: String(Math.round(d.gpu_temp)), unit: '°',
        metric: `${(d.gpu_name || 'GPU').replace(/^NVIDIA (GeForce )?/, '')} 온도`, sub: `점유율 ${pct(d.gpu)}`,
        main: d.gpu_temp / 100, scale: 'temp', load: (d.gpu ?? 0) / 100, spark: h.gpu_temp, sparkColor: tempColor(d.gpu_temp),
        stats: [vram, ['CPU', deg(d.cpu_temp), `점유율 ${pct(d.cpu)}`], memory] });
    }
  }
  const music = media ? [{ key: 'music', kind: 'music', who: media.state === 'playing' ? '재생 중' : '일시 정지', os: media.app }] : [];
  return [...music, ...live, ...out];
}

function draw(page, animate) {
  const kind = page.kind || 'gauge';
  const apply = () => {
    $('who').textContent = page.who;
    if (page.os) { const s = document.createElement('span'); s.textContent = ` · ${page.os}`; $('who').append(s); }
    reportPresence();   // 위쪽 띠(아일랜드 앱)의 화면 이름이 바로 바뀌게
    $('gauge-view').hidden = kind !== 'gauge';
    $('llm-view').hidden = kind !== 'llm';
    $('music-view').hidden = kind !== 'music';
    document.body.classList.toggle('llm-page', kind === 'llm');
    document.body.classList.toggle('music-page', kind === 'music');
    if (kind === 'llm') drawLlm(page);
    else if (kind === 'music') drawMusic();
    else {
      $('value').textContent = page.value;
      $('value').classList.toggle('off', !!page.off);
      $('value').classList.toggle('small', !!page.small);
      if (page.unit) { const u = document.createElement('sup'); u.textContent = page.unit; $('value').append(u); }
      $('metric').textContent = page.metric;
      $('sub').textContent = '';
      const status = page.off ? null : statusOf(page);
      if (status) { const b = document.createElement('b'); b.textContent = status[0]; b.style.color = status[1]; $('sub').append(b); }
      $('sub').append(page.sub || '');
      $('wake').hidden = !page.wake;
      const waiting = Date.now() - wakeSentAt < 120000;
      $('wake').disabled = waiting;
      $('wake').textContent = waiting ? '켜는 중' : '켜기';
    }
    $('stats').innerHTML = (page.stats || []).map(([k, v, more]) =>
      `<div><dt>${k}</dt><dd>${v}</dd><small>${more || '&nbsp;'}</small></div>`).join('');
    for (const id of VIEWS) $(id).classList.remove('out');
    fitText($('stage'));
  };
  if (kind === 'gauge') drawGauge(page);
  $('pager').innerHTML = pages.map((p, i) => `<i class="${i === index ? 'on' : p.kind || p.key.endsWith(':video') ? 'live' : ''}"></i>`).join('');
  if (!animate) return apply();
  for (const id of VIEWS) $(id).classList.add('out');
  setTimeout(apply, 350);
}

const VIEWS = ['head', 'gauge-view', 'llm-view', 'music-view', 'stats'];

// ---- 음악: 폰에서 재생 중인 곡(앱 실행기의 미디어 세션)과 가사·표지(대시보드 서버가 찾음) ----
let media = null, track = null, lyricIndex = -2, mediaTimer = 0;
// 실행기가 읽은 시각(at) 이후 흐른 시간만큼 더해 지금 위치를 어림한다
const posNow = () => !media ? 0 : media.position_ms + (media.state === 'playing' ? Math.max(0, Date.now() - media.at * 1000) : 0);
const playingKey = () => media && media.state === 'playing' ? `${media.title}|${media.artist}` : '';
async function pollMedia() {
  let next = 4000;
  try {
    const r = await fetch('/api/media', { cache: 'no-store' });
    const s = await r.json();
    const before = playingKey();
    if (s.ok) { media = s.media || null; track = s.track || null; }
    if (media) next = 2000;
    if (state && s.ok) {
      const key = pages[index]?.key;
      pages = buildPages(state.devices);
      let target = pages.findIndex(p => p.key === key);
      // 재생을 시작하거나 곡이 바뀌면 음악 화면으로 간다(메뉴·경고 화면 중에는 그대로)
      if (playingKey() && playingKey() !== before && !document.body.classList.contains('menu-open')
          && !document.body.classList.contains('unacked')) target = 0;
      index = Math.max(0, target);
      if (pages.length && pages[index].key !== key) draw(pages[index], true);
      else if (pages[index]?.kind === 'music') drawMusic();
    }
  } catch (e) { /* 실행기가 없으면 음악 화면 없이 돈다 */ }
  clearTimeout(mediaTimer);
  mediaTimer = setTimeout(pollMedia, next);
}
// 이전 곡·재생/일시 정지·다음 곡: 폰에 미디어 키를 보낸다(지금 재생 중인 앱이 받는다). 바뀐 곡은 곧바로 다시 읽는다.
$('controls').addEventListener('click', async e => {
  const key = e.target.closest('[data-media]')?.dataset.media;
  if (!key) return;
  pausedUntil = Date.now() + PAUSE_MS;
  if (key === 'play-pause' && media) {      // 다시 읽기 전에 레코드·톤암부터 바로 반응
    media = { ...media, state: media.state === 'playing' ? 'paused' : 'playing', position_ms: posNow(), at: Date.now() / 1000 };
    drawMusic();
  }
  try { await post('/api/media-key', { key }); } catch (err) { /* 다음 갱신에서 실제 상태로 돌아온다 */ }
  clearTimeout(mediaTimer);
  mediaTimer = setTimeout(pollMedia, 600);
});
function drawMusic() {
  $('music-view').classList.toggle('playing', media?.state === 'playing');
  if (!media) return;
  // YouTube Music은 "水平線 - Suiheisen"처럼 로마자 표기를 붙인다. 큰 제목에는 원제만, 표기는 아래 줄로.
  const [title, ...reading] = media.title.split(' - ');
  $('song-title').textContent = title;
  $('song-artist').textContent = [reading.join(' - '), media.artist, media.album].filter(Boolean).join(' · ');
  const art = track?.art || '';
  if ($('art').dataset.src !== art) {
    $('art').dataset.src = art;
    $('art').hidden = !art;
    if (art) $('art').src = art;
  }
  lyricIndex = -2;
  updateLyrics();
  fitText($('music-view'));
}
function setLyric(prev, cur, next, dim, animate) {
  $('ly-prev').textContent = prev;
  $('ly-cur').textContent = cur;
  $('ly-next').textContent = next;
  $('ly-cur').classList.toggle('dim', dim);
  const box = $('lyrics');
  box.classList.remove('shift');
  if (animate) { void box.offsetWidth; box.classList.add('shift'); }
  fitText(box);
}
function updateLyrics() {
  if (!media || pages[index]?.kind !== 'music') return;
  const pos = posNow(), dur = track?.duration_ms;
  $('prog').style.width = dur ? `${Math.min(100, pos / dur * 100)}%` : '0%';
  $('t-pos').textContent = mmss(Math.floor(pos / 1000));
  $('t-dur').textContent = dur ? mmss(Math.floor(dur / 1000)) : '';
  // 톤암: 재생 중이면 레코드 위로 내려오고 곡이 진행될수록 안쪽으로 들어간다. 멈추면 받침대로 돌아간다.
  // 레코드(지름 310) 기준으로 24°면 바깥 홈, 34°면 가운데 고리 바깥쪽이다
  $('arm').style.setProperty('--arm', media.state === 'playing' ? `${24 + 10 * Math.min(1, dur ? pos / dur : 0)}deg` : '0deg');
  const lines = track?.lyrics;
  if (!lines) {
    if (lyricIndex === -1) return;
    lyricIndex = -1;
    setLyric('', !track || track.pending ? '가사 찾는 중' : track.instrumental ? '연주곡'
      : track.plain ? '시간이 붙은 가사가 없어요' : '가사를 찾지 못했어요', '', true, false);
    return;
  }
  let i = -1;
  while (i + 1 < lines.length && lines[i + 1][0] <= pos + 250) i++;
  if (i === lyricIndex) return;
  const forward = i === lyricIndex + 1;
  lyricIndex = i;
  const text = k => k >= 0 && k < lines.length ? lines[k][1] || '♪' : '';
  setLyric(text(i - 1), i < 0 ? '♪' : text(i), text(i + 1), false, forward);
}
setInterval(updateLyrics, 250);

// 글자가 칸보다 길면 잘라 숨기지 않고 글자 크기를 줄여 맞춘다(원래 크기의 60%까지). 그래도 넘치면 두 줄로 넘긴다.
const FIT = '.who, .metric, .sub, .stats dd, .stats small, .tile b, .tile span, .alert-who, .alert-what, .alertbar, ' +
            '.llm .model, .llm .prefill, .chip, .arow b, .arow small, .song-title, .song-artist, .lyrics .prev, .lyrics .next';
function fitText(root = document) {
  for (const el of root.querySelectorAll(FIT)) {
    if (!el.offsetParent) continue;
    el.classList.remove('fit-wrap');
    el.style.fontSize = '';
    const base = parseFloat(getComputedStyle(el).fontSize);
    let size = base;
    while (el.scrollWidth > el.clientWidth + 1 && size > base * .6) {
      size -= 2;
      el.style.fontSize = `${size}px`;
    }
    if (el.scrollWidth > el.clientWidth + 1) el.classList.add('fit-wrap');
  }
}
addEventListener('resize', () => fitText());

let lastRotate = Date.now();
function rotate(step = 1) {
  lastRotate = Date.now();
  if (!pages.length) return;
  index = (index + step + pages.length) % pages.length;
  draw(pages[index], true);
}

// ---- 데스크탑 켜기 ----
let wakeSentAt = 0;
async function post(path, body) {
  try {
    const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    const s = await r.json();
    if (!r.ok || s.ok === false) throw new Error(s.error || s.detail || '실패했어요');
    return s;
  } catch (e) {
    throw new Error(e.message === 'Failed to fetch' ? '대시보드 서버에 연결할 수 없어요' : e.message);
  }
}
async function sendWake() {
  await post('/api/wake');
  wakeSentAt = Date.now();
}
$('wake').addEventListener('click', async () => {
  $('wake').disabled = true;
  try {
    await sendWake();
    $('wake').textContent = '켜는 중';
    $('sub').textContent = '보통 30초~1분 걸려요';
  } catch (e) {
    $('wake').disabled = false;
    $('sub').textContent = e.message;
  }
});

// ---- 앱 메뉴(위로 밀기) ----
// rotateSeconds: 0이면 자동 넘김 끔. 메뉴의 "자동 넘김"을 누를 때마다 다음 값으로 바뀐다.
const ROTATE_CHOICES = [5, 8, 15, 30, 0];
// muteUntil: 경고 소리를 끈 시각 + 1시간. 끈 걸 잊어도 장애 알림이 영영 조용해지지 않게 저절로 다시 켜진다.
const MUTE_MS = 3600000;
const settings = { rotateSeconds: 8, muteUntil: 0, dim: false, ...JSON.parse(localStorage.getItem('settings') || '{}') };
delete settings.mute;
const muted = () => Date.now() < settings.muteUntil;
if ('autoRotate' in settings) { if (!settings.autoRotate) settings.rotateSeconds = 0; delete settings.autoRotate; }   // 이전 설정 옮기기
const saveSettings = () => localStorage.setItem('settings', JSON.stringify(settings));
let forceOff = false, lightNote = '';
const desktop = () => (state?.devices || []).find(d => d.id === 'desktop') || {};
const LIGHT_EFFECTS = [['꺼짐', 'off'], ['고정', 'static'], ['숨쉬기', 'breathing'], ['무지개', 'rainbow']];
const EFFECT_NAMES = { off: '꺼짐', static: '고정', breathing: '숨쉬기', rainbow: '무지개' };
// 색은 HSV로 고른다(명도는 100%로 두고, 어둡기는 조명 밝기로 따로 조절)
function hsvToHex(h, s) {
  const f = n => { const k = (n + h / 60) % 6; return Math.round(255 * (1 - s * Math.max(0, Math.min(k, 4 - k, 1)))); };
  return '#' + [f(5), f(3), f(1)].map(v => v.toString(16).padStart(2, '0')).join('');
}
function hexToHs(hex) {
  const [r, g, b] = [1, 3, 5].map(i => parseInt((hex || '#ffffff').slice(i, i + 2), 16) / 255);
  const max = Math.max(r, g, b), d = max - Math.min(r, g, b);
  const h = d === 0 ? 0 : max === r ? 60 * (((g - b) / d) % 6) : max === g ? 60 * ((b - r) / d + 2) : 60 * ((r - g) / d + 4);
  return [Math.round((h + 360) % 360), max ? Math.round(d / max * 100) : 0];
}

function openMenu() {
  document.body.classList.add('menu-open');
  renderMenu();
  loadApps();
}
// 앱 칸: 설치 여부를 앱 실행기에 물어 표시한다(없는 열품타는 스토어로 연결)
async function loadApps() {
  try {
    const r = await fetch('/api/apps', { cache: 'no-store' });
    const s = await r.json();
    for (const [id, app] of Object.entries(s.apps || {})) {
      const label = $('a-' + id);
      if (!label) continue;
      label.textContent = app.installed ? (id === 'settings' ? '폰 설정' : '열기') : app.store ? '스토어에서 받기' : '설치 대기 중';
      document.querySelector(`[data-app="${id}"]`).disabled = !app.installed && !app.store;
    }
    showBuds(s.buds);
  } catch (e) { /* 실행기가 없으면 칸 이름만 보인다 */ }
}
// 버즈 칸: 등록된 버즈 이름과 연결 상태. 누르면 실행기가 커버 화면의 블루투스 설정에서 그 버즈를 눌러 연결한다.
function showBuds(buds) {
  const tile = document.querySelector('[data-act="buds"]');
  tile.disabled = !buds?.name;
  tile.classList.toggle('on', !!buds?.connected);
  $('t-buds').textContent = !buds?.name ? '등록된 버즈 없음' : buds.connected ? `연결됨 · ${buds.name}` : '눌러서 연결';
}
function closeMenu() {
  document.body.classList.remove('menu-open', 'light-open', 'alerts-open');
  $('menu-title').textContent = '메뉴';
  pausedUntil = Date.now() + PAUSE_MS;
}
function renderMenu() {
  if (!document.body.classList.contains('menu-open')) return;
  const d = desktop(), light = d.lighting;
  $('t-light').textContent = !d.online ? '데스크탑 꺼짐' : !light ? '조명 데몬 없음'
    : `${EFFECT_NAMES[light.effect] || light.effect} · ${light.brightness ?? '–'}%`;
  const waking = Date.now() - wakeSentAt < 120000;
  $('t-wake').textContent = d.online ? '켜져 있어요' : waking ? '켜는 중' : '눌러서 켜기';
  document.querySelector('[data-act="wake"]').disabled = !!d.online || waking;
  document.querySelector('[data-act="light"]').disabled = !d.online || !light;
  const toggles = { rotate: settings.rotateSeconds > 0, mute: !muted(), dim: settings.dim };
  $('t-rotate').textContent = settings.rotateSeconds ? `${settings.rotateSeconds}초마다 · 눌러서 바꾸기` : '꺼짐 · 이 화면 고정';
  $('t-mute').textContent = muted() ? `꺼짐 · ${hhmm(settings.muteUntil / 1000)}에 다시 켜짐` : '켜짐';
  $('t-dim').textContent = settings.dim ? '켜짐' : `꺼짐 · ${state?.dim_hours?.join('~')}시엔 자동`;
  for (const [act, on] of Object.entries(toggles)) document.querySelector(`[data-act="${act}"]`).classList.toggle('on', on);
  const live = (state?.alerts || []).length;
  $('t-alerts').textContent = live ? `${live}건 · 눌러서 보기` : '지금은 없음';
  document.querySelector('[data-act="alerts"]').classList.toggle('warn', live > 0);
  if (document.body.classList.contains('light-open')) renderLight();
  if (document.body.classList.contains('alerts-open')) renderAlertList();
  fitText($('menu'));
}
// 지금 경고를 위에, 최근에 해소된 경고를 아래에 둔다. 한 화면(6줄)에 들어가게 자른다.
function renderAlertList() {
  const list = $('alertlist'), live = state?.alerts || [];
  const row = (tag, cls, who, what, when) => {
    const el = document.createElement(tag);
    el.className = cls;
    if (tag === 'button') el.type = 'button';
    const dot = document.createElement('i'), text = document.createElement('span'), b = document.createElement('b'),
          small = document.createElement('small'), time = document.createElement('time');
    b.textContent = who; small.textContent = what; time.textContent = when;
    text.append(b, small);
    el.append(dot, text, time);
    return el;
  };
  const rows = live.map(a => {
    const [who, what] = splitAlert(a), since = alertLog.find(l => l.id === a.id && !l.end);
    const el = row('button', 'arow live', who, what, since ? `${hhmm(since.at / 1000)}부터` : '지금');
    el.dataset.alert = a.id;
    return el;
  });
  for (const l of alertLog.filter(l => l.end).slice(-Math.max(0, 6 - rows.length)).reverse()) {
    const [who, what] = splitAlert(l);
    rows.push(row('div', 'arow', who, what, `${hhmm(l.at / 1000)}~${hhmm(l.end / 1000)}`));
  }
  if (!rows.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = '경고 없음';
    rows.push(empty);
  }
  list.replaceChildren(...rows);
}
function renderLight() {
  const light = desktop().lighting || {};
  const sw = $('swatch');
  sw.className = `swatch ${light.effect || ''}`;
  sw.style.setProperty('--sw', light.color || '#ffffff');
  sw.style.setProperty('--sb', Math.max(.15, (light.brightness ?? 100) / 100));
  $('light-effects').innerHTML = LIGHT_EFFECTS.map(([name, effect]) =>
    `<button type="button" class="chip${light.effect === effect ? ' on' : ''}" data-effect="${effect}">${name}</button>`).join('');
  if (!dragging) {                        // 끄는 중에는 서버 값으로 되돌리지 않는다
    const [h, s] = hexToHs(light.color);
    $('hue').value = h; $('sat').value = s; $('bri').value = light.brightness ?? 100;
  }
  paintSliders();
  const schedule = (light.schedules || []).find(s => s.action === 'off');
  $('light-note').textContent = lightNote || (!light.running ? '조명 데몬이 응답하지 않아요'
    : schedule ? `${schedule.start}~${schedule.end}에는 예약으로 꺼져요` : '');
}
async function setLight(change) {
  const light = desktop().lighting || {};
  const body = { effect: change.effect ?? (light.effect === 'off' ? 'static' : light.effect), color: change.color ?? light.color,
                 brightness: change.brightness ?? light.brightness };
  try {
    const s = await post('/api/lighting', body);
    desktop().lighting = s.lighting;       // 다음 상태 갱신 전에도 바로 보이게
    lightNote = '';
  } catch (e) {
    lightNote = e.message;
  }
  renderLight();
}
$('menu-close').addEventListener('click', closeMenu);
$('tiles').addEventListener('click', async e => {
  const app = e.target.closest('[data-app]')?.dataset.app;
  if (app) {
    const label = $('a-' + app);
    label.textContent = '여는 중';
    try { await post('/api/launch', { app }); closeMenu(); }   // 앱에서 뒤로 가면 대시보드로 돌아온다
    catch (err) { label.textContent = err.message; }
    return;
  }
  const act = e.target.closest('[data-act]')?.dataset.act;
  if (act === 'light') { document.body.classList.add('light-open'); $('menu-title').textContent = 'PC 조명'; lightNote = ''; renderLight(); }
  if (act === 'alerts') { document.body.classList.add('alerts-open'); $('menu-title').textContent = '경고 목록'; renderAlertList(); fitText($('menu')); return; }
  if (act === 'wake') { try { await sendWake(); } catch (err) { $('t-wake').textContent = err.message; return; } }
  if (act === 'buds') {
    $('t-buds').textContent = '연결하는 중(최대 15초)';
    try { const s = await post('/api/buds'); showBuds({ name: s.name, connected: true }); }
    catch (err) { $('t-buds').textContent = err.message; }
    return;
  }
  if (act === 'rotate') {
    const next = ROTATE_CHOICES[(ROTATE_CHOICES.indexOf(settings.rotateSeconds) + 1) % ROTATE_CHOICES.length];
    settings.rotateSeconds = next;
    lastRotate = Date.now();
  }
  if (act === 'mute') settings.muteUntil = muted() ? 0 : Date.now() + MUTE_MS;
  if (act === 'dim') settings.dim = !settings.dim;
  if (act === 'off') {
    closeMenu(); forceOff = true; applyTimeOfDay();
    post('/api/screen-off', { minutes: 12 * 60 }).catch(() => {});   // 점검 스크립트가 다시 깨우지 않게(최대 12시간, 만지면 해제)
    return;
  }
  saveSettings();
  applyTimeOfDay();
  renderMenu();
});
$('alertlist').addEventListener('click', e => {
  const id = e.target.closest('[data-alert]')?.dataset.alert;
  if (id) showAlerts(id);
});
$('light-effects').addEventListener('click', e => { const effect = e.target.closest('[data-effect]')?.dataset.effect; if (effect) setLight({ effect }); });
let dragging = false;
function paintSliders() {
  const h = +$('hue').value, s = +$('sat').value / 100, color = hsvToHex(h, s), pure = hsvToHex(h, 1);
  $('sat').style.setProperty('--track-bg', `linear-gradient(90deg, #fff, ${pure})`);
  $('bri').style.setProperty('--track-bg', `linear-gradient(90deg, #111, ${color})`);
  for (const id of ['hue', 'sat', 'bri']) $(id).style.setProperty('--thumb', id === 'hue' ? pure : color);
  $('hue-out').textContent = `${h}°`; $('sat-out').textContent = `${$('sat').value}%`; $('bri-out').textContent = `${$('bri').value}%`;
  // 미리보기 링은 끄는 동안 바로 따라온다
  const sw = $('swatch');
  if (dragging) { sw.style.setProperty('--sw', color); sw.style.setProperty('--sb', Math.max(.15, $('bri').value / 100)); }
}
for (const id of ['hue', 'sat', 'bri']) {
  $(id).addEventListener('input', () => { dragging = true; paintSliders(); });
  $(id).addEventListener('change', async () => {
    const light = desktop().lighting || {};
    const change = id === 'bri' ? { brightness: +$('bri').value }
      : { color: hsvToHex(+$('hue').value, +$('sat').value / 100),
          effect: light.effect === 'breathing' ? 'breathing' : 'static' };   // 꺼짐·무지개에서 색을 고르면 고정 색으로
    await setLight(change);
    dragging = false;
  });
}

// ---- 경고: 새 문제가 생기면 그 화면으로 가서 깜빡이고 폰 알림을 한 번 올린다. 누르면 확인(깜빡임 멈춤). ----
// 확인한 경고는 페이지를 새로 고쳐도(새 버전 배포) 다시 울리지 않게 저장한다.
const acked = new Set(JSON.parse(localStorage.getItem('acked') || '[]'));
const saveAcked = () => localStorage.setItem('acked', JSON.stringify([...acked].slice(-50)));
// 경고음은 웹 오디오(미디어 볼륨, 듣던 음악에 섞임)가 아니라 폰 알림으로 낸다: 알림 볼륨·방해 금지를 따르고 알림 창에도 남는다.
// 알림은 알림 창에 남으므로 되풀이하지 않고, 새 경고가 처음 보일 때 한 번만 올린다(다시 보기로는 울리지 않는다).
function alertSound(alerts) {
  if (!alerts.length || muted() || inHours(state.night_hours)) return;
  post('/api/notify', { text: alerts.map(a => a.text).join(' · ') }).catch(() => { /* 실행기가 없으면 화면 경고만 */ });
}
// 경고 기록: 처음 본 시각과 해소된 시각을 남긴다(이 화면이 켜져 있는 동안만, 최근 30건)
const alertLog = JSON.parse(localStorage.getItem('alert-log') || '[]');
function logAlerts(alerts) {
  const now = Date.now(), ids = new Set(alerts.map(a => a.id)), added = [];
  let changed = false;
  for (const a of alerts) {
    const open = alertLog.find(l => l.id === a.id && !l.end);
    if (!open) { alertLog.push({ id: a.id, device: a.device, text: a.text, at: now }); added.push(a); changed = true; }
    else if (open.text !== a.text) { open.text = a.text; changed = true; }   // "GPU 과열 89°"처럼 값이 바뀐다
  }
  for (const l of alertLog) if (!l.end && !ids.has(l.id)) { l.end = now; changed = true; }
  if (changed) {
    alertLog.splice(0, Math.max(0, alertLog.length - 30));
    localStorage.setItem('alert-log', JSON.stringify(alertLog));
  }
  return added;
}
// "Hermes 서버 응답 없음" → ["Hermes 서버", "응답 없음"]
function splitAlert(a) {
  const name = (state.devices.find(d => d.id === a.device) || {}).name || a.device;
  return [name, a.text.startsWith(name) ? a.text.slice(name.length).trim() : a.text];
}
// 확인한 경고를 다시 띄운다(빨간 점이나 경고 목록에서 누를 때). 알림은 새 경고에만 울리므로 다시 볼 때는 조용하다.
function showAlerts(id) {
  for (const a of state.alerts || []) if (!id || a.id === id) acked.delete(a.id);
  saveAcked();
  closeMenu();
  handleAlerts();
}
function handleAlerts() {
  const alerts = state.alerts || [];
  alertSound(logAlerts(alerts).filter(a => !acked.has(a.id)));
  // 해소된 경고의 확인 기록은 지운다. 같은 문제가 다시 생기면 다시 깜빡이고 울린다.
  const current = new Set(alerts.map(a => a.id));
  let changed = false;
  for (const id of [...acked]) if (!current.has(id)) { acked.delete(id); changed = true; }
  if (changed) saveAcked();
  const fresh = alerts.filter(a => !acked.has(a.id));
  document.body.classList.toggle('alert', alerts.length > 0);
  document.body.classList.toggle('unacked', fresh.length > 0);
  if (!fresh.length) return;
  // 경고 문구 "Hermes 서버 응답 없음" → 기기 이름과 문제를 나눠 크게 보여 준다
  [$('alert-who').textContent, $('alert-what').textContent] = splitAlert(fresh[0]);
  $('alertbar').textContent = fresh.length > 1 ? `경고 ${fresh.length}건` : '경고';
  fitText($('alert-view'));
  const target = pages.findIndex(p => p.device === fresh[0].device);
  if (target >= 0 && target !== index) { index = target; draw(pages[index], true); }
  pausedUntil = Date.now() + PAUSE_MS;
}

// ---- 터치: 왼쪽·오른쪽 누르기 또는 밀기로 넘김. 만진 뒤 30초는 자동으로 넘기지 않는다. ----
let pausedUntil = 0, touchStart = null, nightShowUntil = 0, touchScrolled = false;
const PAUSE_MS = 30000;
addEventListener('pointerdown', e => {
  touchStart = { x: e.clientX, y: e.clientY };
  touchScrolled = false;
  if (document.body.classList.contains('unacked')) {        // 첫 터치는 경고 확인
    (state.alerts || []).forEach(a => acked.add(a.id));
    saveAcked();
    document.body.classList.remove('unacked');
    touchStart = null;
  }
  if (document.body.classList.contains('night')) {          // 밤이나 "화면 끄기" 중에 만지면 다시 보여 준다
    nightShowUntil = Date.now() + PAUSE_MS;
    if (forceOff) post('/api/screen-off', { minutes: 0 }).catch(() => {});
    forceOff = false;
    document.body.classList.remove('night');
    holdScreen();
    touchStart = null;
  }
});
addEventListener('pointercancel', () => { touchStart = null; });
$('tiles').addEventListener('scroll', () => { touchScrolled = true; }, { passive: true });
// 칸 목록 위에서는 브라우저가 세로 밀기를 스크롤로 가져가 pointerup이 오지 않는다. 목록이 맨 위일 때 아래로 끌면 닫는다.
let tilesTouch = null;
$('tiles').addEventListener('touchstart', e => { tilesTouch = { y: e.touches[0].clientY, top: $('tiles').scrollTop }; }, { passive: true });
$('tiles').addEventListener('touchend', e => {
  const dy = tilesTouch ? e.changedTouches[0].clientY - tilesTouch.y : 0;
  if (tilesTouch && tilesTouch.top <= 0 && $('tiles').scrollTop <= 0 && dy > 60) closeMenu();
  tilesTouch = null;
}, { passive: true });
addEventListener('pointerup', e => {
  if (!touchStart || e.target.closest('input')) { touchStart = null; return; }   // 슬라이더를 끄는 동작은 넘기기·닫기가 아니다
  const dx = e.clientX - touchStart.x, dy = e.clientY - touchStart.y;
  touchStart = null;
  const vertical = Math.abs(dy) > 60 && Math.abs(dy) > Math.abs(dx);
  if (document.body.classList.contains('menu-open')) {     // 메뉴에서는 아래로 밀면 닫기만
    // 칸 목록을 스크롤해 둔 상태면 아래로 미는 건 목록을 올리는 것이다. 맨 위에서만 닫는다.
    if (vertical && dy > 0 && $('tiles').scrollTop <= 0 && !touchScrolled) closeMenu();
    return;
  }
  if (vertical && dy < 0) { openMenu(); return; }           // 위로 밀면 메뉴
  // 시계 옆 빨간 점을 누르면 확인한 경고를 다시 띄운다. 점과 시계는 작아서 오른쪽 위 구석 전체를 누를 자리로 쓴다.
  const cornerY = document.body.classList.contains('island-head') ? 40 : 70;   // 띠 모드면 오른쪽 위 점 근처만
  if (Math.abs(dx) < 40 && document.body.classList.contains('alert') && e.clientY < cornerY && e.clientX > innerWidth * .55) {
    showAlerts();
    return;
  }
  if (e.target.closest('button')) return;
  const step = Math.abs(dx) > 40 ? (dx < 0 ? 1 : -1) : (e.clientX < innerWidth / 2 ? -1 : 1);
  pausedUntil = Date.now() + PAUSE_MS;
  rotate(step);
});

function inHours(range) {
  if (!range) return false;
  const [from, to] = range, h = new Date().getHours();
  return from < to ? h >= from && h < to : h >= from || h < to;
}
const isNight = () => forceOff || (Date.now() >= nightShowUntil && inHours(state?.night_hours));
function applyTimeOfDay() {
  document.body.classList.toggle('night', isNight());
  document.body.classList.toggle('dim', settings.dim || inHours(state?.dim_hours));
  holdScreen();
}

// 서버는 응답하는데 상태를 못 읽는 일이 이어지면(배포 중 서버·페이지 버전이 어긋난 경우) 페이지를 새로 받는다.
// 서버가 아예 꺼져 있을 때(fetch 실패)는 새로고침하지 않는다. 오류 페이지에 갇히기 때문이다.
let badReplies = 0;
async function refresh() {
  let r;
  try {
    r = await fetch('/api/state', { cache: 'no-store' });
  } catch (e) {
    $('who').textContent = '대시보드 서버에 연결할 수 없어요';
    return;
  }
  try {
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    state = await r.json();
    badReplies = 0;
    reportPresence();
    // 아일랜드 앱이 위쪽 띠에 화면 이름·시각을 그리면 이 페이지의 제목 줄은 숨겨 본문을 넓힌다
    document.body.classList.toggle('island-head', !!state.island_bar);
  } catch (e) {
    if (++badReplies >= 3) return location.reload();
    $('who').textContent = '대시보드 서버 응답을 읽지 못했어요';
    return;
  }
  if (loadedVersion && state.version !== loadedVersion) return location.reload();
  loadedVersion = state.version;
  const key = pages[index]?.key;
  pages = buildPages(state.devices);
  const keep = pages.findIndex(p => p.key === key);
  index = keep >= 0 ? keep : 0;
  if (pages.length) draw(pages[index], false);
  // 1초마다 보고 설정한 간격이 지났으면 넘긴다(간격을 바꾸면 바로 반영된다)
  if (!rotateTimer) rotateTimer = setInterval(() => {
    const now = Date.now();
    // 음악이 재생 중이고 음악 화면을 보고 있으면 넘기지 않는다(밀어서 다른 화면은 볼 수 있다)
    const listening = pages[index]?.kind === 'music' && media?.state === 'playing';
    if (settings.rotateSeconds && now - lastRotate >= settings.rotateSeconds * 1000 && now >= pausedUntil
        && !listening && !document.body.classList.contains('menu-open')) rotate();
  }, 1000);
  applyTimeOfDay();
  handleAlerts();
  renderMenu();
}

// ---- 화면 켜짐 유지. 밤에는 놓아서 화면이 꺼지게 한다. ----
let wakeLock = null;
async function holdScreen() {
  const want = !isNight() && document.visibilityState === 'visible';
  try {
    if (want && !wakeLock && 'wakeLock' in navigator) {
      wakeLock = await navigator.wakeLock.request('screen');
      wakeLock.addEventListener('release', () => { wakeLock = null; });
    } else if (!want && wakeLock) {
      await wakeLock.release();
    }
  } catch (e) { /* 절전 모드 등으로 거절되면 다음 갱신에서 다시 시도 */ }
}
document.addEventListener('visibilitychange', holdScreen);
// 보이는지와 지금 화면 이름을 서버에 알린다. 커버 화면 아일랜드 앱이 이걸 보고 띠에 이름을 쓰거나 작은 아일랜드를 띄운다.
function reportPresence() {
  const page = pages[index], who = page ? page.who + (page.os ? ` · ${page.os}` : '') : '';
  const cls = document.body.classList;
  fetch(`/api/presence?v=${document.visibilityState === 'visible' ? 1 : 0}&d=${cls.contains('dim') ? 1 : 0}`
        + `&n=${cls.contains('night') ? 1 : 0}&who=${encodeURIComponent(who)}`,
        { cache: 'no-store', keepalive: true }).catch(() => {});
}
document.addEventListener('visibilitychange', reportPresence);

// ---- 번인 방지: 1분마다 판 전체를 최대 10px 옮긴다 ----
setInterval(() => {
  $('stage').style.setProperty('--dx', `${Math.round(Math.random() * 20 - 10)}px`);
  $('stage').style.setProperty('--dy', `${Math.round(Math.random() * 20 - 10)}px`);
}, 60000);

// 짧은 변을 720으로 맞추고, 남는 쪽은 판을 늘려 화면을 꽉 채운다.
// innerWidth는 넘친 내용까지 포함해 커질 수 있으므로 실제로 보이는 clientWidth/Height를 쓴다.
function fit() {
  const w = document.documentElement.clientWidth, h = document.documentElement.clientHeight;
  const s = Math.min(w / 720, h / 720);
  $('stage').style.setProperty('--s', s);
  $('stage').style.width = `${w / s}px`;
  $('stage').style.height = `${h / s}px`;
  $('stage').classList.toggle('wide', w / s >= 780);
}
addEventListener('resize', fit); fit();
requestAnimationFrame(() => requestAnimationFrame(() => $('stage').classList.add('ready')));

function tick() {
  const t = new Date();
  $('clock').textContent = `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`;
}
setInterval(tick, 10000); tick();

refresh();
setInterval(refresh, 3000);
pollMedia();
</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8070)
    args = parser.parse_args()

    config = load_config()
    Handler.config = config
    threading.Thread(target=poll_forever, args=(config,), daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"dashboard on http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
