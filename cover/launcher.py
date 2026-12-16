#!/data/data/com.termux/files/usr/bin/python3
"""커버 화면 앱 실행기: 대시보드 메뉴에서 고른 앱을 Flip5 커버 화면(display 1)에 띄운다.

Termux에서 runit 서비스 flip5-launcher로 돌고 127.0.0.1:8071에만 연다. 대시보드 서버(dashboard.py)가 중계한다.
앱은 아래 허용 목록만 띄운다. 없는 앱은 Play 스토어 상세 화면을 커버 화면에 연다(설치는 사람이 누른다).
화면 실행은 Termux adb가 폰 자신(무선 디버깅)에 붙은 연결로 한다(mobile-adb-self-connect.sh).
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path("/data/data/com.termux/files/home")
CONNECT = HOME / ".termux/bin/mobile-adb-self-connect.sh"
SERIAL = HOME / ".termux/adb-serial"
COVER_DISPLAY = "1"
# id: (화면 이름, 후보 패키지(먼저 설치된 것), 없으면 스토어에서 받을 패키지)
APPS = {
    "youtube": ("YouTube", ["app.morphe.android.youtube"], None),
    "music": ("YouTube Music", ["app.morphe.android.apps.youtube.music"], None),
    "yeolpumta": ("열품타", ["com.pallo.passiontimerscoped"], "com.pallo.passiontimerscoped"),
    "netflix": ("Netflix", ["com.netflix.mediaclient"], "com.netflix.mediaclient"),
    "settings": ("설정", ["com.android.settings"], None),
}
_installed: tuple[float, set[str]] = (0.0, set())


_connected_at = 0.0


def adb(*args: str, timeout: int = 15) -> str:
    """폰 자신에 붙은 adb로 셸 명령을 돌린다. 연결 확인 스크립트는 1분에 한 번, 또는 명령이 실패했을 때만 다시 돌린다."""
    global _connected_at
    for attempt in range(2):
        if attempt or time.monotonic() - _connected_at > 60:
            subprocess.run([str(CONNECT)], timeout=40, check=True)
            _connected_at = time.monotonic()
        serial = SERIAL.read_text().strip()
        result = subprocess.run(["adb", "-s", serial, "shell", *args], capture_output=True, text=True, errors="replace",
                                timeout=timeout)
        if result.returncode == 0:
            return result.stdout.replace("\r", "")
    raise RuntimeError((result.stderr or result.stdout).strip()[:200])


def installed() -> set[str]:
    """사용 중인 패키지 목록(30초 캐시). 사용 중지한 앱은 없는 것으로 본다."""
    global _installed
    if time.monotonic() - _installed[0] > 30:
        packages = {line.removeprefix("package:").strip() for line in adb("pm", "list", "packages", "-e").splitlines()}
        _installed = (time.monotonic(), packages)
    return _installed[1]


# ---- 지금 재생 중인 미디어(대시보드 턴테이블 화면) ----
APP_LABELS = {"app.morphe.android.apps.youtube.music": "YouTube Music", "app.morphe.android.youtube": "YouTube",
              "com.sec.android.app.music": "삼성 뮤직", "com.google.android.apps.youtube.music": "YouTube Music"}
# 동영상 앱의 재생은 음악이 아니므로 턴테이블·가사·아일랜드 원판을 띄우지 않는다
VIDEO_APPS = {"app.morphe.android.youtube", "com.google.android.youtube", "com.netflix.mediaclient",
              "com.google.android.apps.youtube.kids", "com.disney.disneyplus", "com.wavve.player", "net.cj.cjhv.gs.tving",
              "com.coupang.mobile.play", "com.amazon.avod.thirdpartyclient", "com.android.chrome", "com.sec.android.app.sbrowser"}
STATE = re.compile(r"state=PlaybackState \{state=(\w+)\(\d+\), position=(-?\d+), .*?speed=([\d.]+), updated=(\d+)")
# 알림 전체 덤프는 무겁고 다른 앱 알림 본문까지 담기므로 곡이 바뀔 때만 다시 읽고, 제목·아티스트만 남긴다
_names: dict[str, tuple[str | None, str | None]] = {}


def media() -> dict | None:
    """재생 중(없으면 일시 정지된) 미디어 세션 하나. 제목·아티스트는 미디어 알림에서, 위치는 세션에서 읽는다."""
    sessions, current, video_playing = [], None, False
    # 세션 덤프와 기기 가동 시간(세션 시각의 기준)을 adb 한 번으로 읽는다
    dump, _, uptime = adb("dumpsys media_session; echo @@UPTIME; cat /proc/uptime").partition("@@UPTIME")
    for line in dump.splitlines():
        summary = re.search(r"SUMMARY: package=([\w.]+),.*active=(true|false)", line)
        if summary:
            current = {"package": summary.group(1), "active": summary.group(2) == "true"}
            if current["package"] not in VIDEO_APPS:
                sessions.append(current)
            else:
                current = {"video": True}   # 이 세션의 상태 줄은 동영상 재생 여부만 본다
        elif current is not None:
            state = STATE.search(line)
            if state and current.get("video"):
                video_playing = video_playing or state.group(1) == "PLAYING"
            elif state:
                current.update(state=state.group(1), position=int(state.group(2)), speed=float(state.group(3)),
                               updated=int(state.group(4)))
            description = re.search(r"metadata: size=\d+, description=(.*)", line)
            if description:
                current["description"] = description.group(1).strip()
    if video_playing:   # 유튜브·넷플릭스를 보는 동안은 멈춰 둔 음악도 띄우지 않는다
        return None
    playing = [s for s in sessions if s.get("state") == "PLAYING" and s.get("description")]
    paused = [s for s in sessions if s.get("active") and s.get("state") == "PAUSED" and s.get("description")]
    session = (playing or paused or [None])[0]
    if session is None:
        return None
    # 설명은 "제목, 아티스트, 앨범"이라 쉼표가 든 제목이면 갈라진다. 미디어 알림의 제목·본문을 먼저 쓴다.
    key = f"{session['package']}|{session['description']}"
    if key not in _names:
        title = artist = None
        block = adb("dumpsys", "notification", "--noredact").split(f"pkg={session['package']}")
        for chunk in block[1:]:
            found_title = re.search(r"android\.title=\w+ \((.*)\)", chunk[:6000])
            found_text = re.search(r"android\.text=\w+ \((.*)\)", chunk[:6000])
            if found_title:
                title, artist = found_title.group(1), found_text.group(1) if found_text else None
                break
        _names.clear()
        _names[key] = (title, artist)
    title, artist = _names[key]
    parts = [p.strip() for p in session["description"].split(", ")]
    title = title or parts[0]
    artist = artist or (parts[1] if len(parts) > 1 else "")
    uptime_ms = int(float(uptime.split()[0]) * 1000)
    position = session["position"]
    if session["state"] == "PLAYING":
        position += int((uptime_ms - session["updated"]) * session["speed"])
    return {"package": session["package"], "app": APP_LABELS.get(session["package"], session["package"]),
            "state": "playing" if session["state"] == "PLAYING" else "paused",
            "title": title, "artist": artist, "album": parts[2] if len(parts) > 2 else "",
            "position_ms": max(0, position), "at": time.time()}


MEDIA_KEYS = {"previous", "play-pause", "next"}


def media_key(key: str) -> None:
    """지금 재생 중인 미디어 앱에 미디어 키(이전 곡·재생/일시 정지·다음 곡)를 보낸다."""
    adb("cmd", "media_session", "dispatch", key)


def notify(text: str) -> None:
    """경고를 폰 알림으로 올린다. 셸 알림 채널은 USAGE_NOTIFICATION이라 미디어가 아니라 알림 볼륨으로 울리고 방해 금지를 따른다.
    같은 태그로 다시 올리면 알림을 바꾸면서 다시 울린다."""
    adb("cmd", "notification", "post", "-t", shlex.quote("Flip5 경고"), "flip5-alert", shlex.quote(text[:200]))


# ---- 갤럭시 버즈 바로 연결 ----
# 셸에는 특정 기기에 연결하는 명령이 없다. 커버 화면에 블루투스 설정을 열고, 등록된 버즈 항목을 눌러 연결한 뒤 돌아온다.
BUDS_MATCH = "Buds"


def buds_status() -> dict:
    """등록된 버즈 이름과 연결 여부. 블루투스 덤프의 `주소 | 이름 |` 줄로 주소를 찾고, 그 주소의 `ACL BR/EDR:Y`로 연결을 본다."""
    dump = adb("dumpsys bluetooth_manager")
    named = re.search(r"([0-9A-FX:]{17}) \| ([^|]*" + BUDS_MATCH + r"[^|]*) \|", dump)
    if not named:
        return {"name": None, "connected": False}
    address = named.group(1)
    acl = re.search(re.escape(address) + r"\(Public \)[^\n]*\[ACL BR/EDR:([YN])", dump)
    return {"name": named.group(2).strip(), "connected": bool(acl and acl.group(1) == "Y")}


def ui_bounds(text: str) -> tuple[tuple[int, int] | None, bool]:
    """커버 화면 UI 트리에서 text가 그대로인 항목의 가운데 좌표, 그리고 그 근처에 '연결됨'이 보이는지.
    삼성 블루투스 목록은 연결된 기기를 누르면 끊으므로, 연결됨이 보이면 누르지 않는다."""
    xml = adb("uiautomator dump --display-id " + COVER_DISPLAY + " /sdcard/flip5-ui.xml >/dev/null && cat /sdcard/flip5-ui.xml")
    found = re.search(r'text="' + re.escape(text) + r'"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
    if not found:
        return None, False
    x1, y1, x2, y2 = map(int, found.groups())
    connected = bool(re.search(r'(연결됨|Connected)', xml[found.end():found.end() + 1500]))
    return ((x1 + x2) // 2, (y1 + y2) // 2), connected


def cover_top() -> str:
    """커버 화면 맨 앞 액티비티 줄."""
    dump = adb("dumpsys activity activities")
    block = dump.split("Display #" + COVER_DISPLAY, 1)[-1].split("Display #0", 1)[0]
    found = re.search(r"topResumedActivity=.*", block)
    return found.group(0) if found else ""


def connect_buds() -> dict:
    status = buds_status()
    if not status["name"]:
        return {"ok": False, "error": "등록된 버즈가 없어요"}
    if status["connected"]:
        return {"ok": True, "action": "already", "name": status["name"]}
    adb("cmd", "bluetooth_manager", "enable")
    adb("am", "start", "--display", COVER_DISPLAY, "-a", "android.settings.BLUETOOTH_SETTINGS")
    try:
        point, shown_connected = None, False
        for _ in range(6):                       # 설정 화면이 뜨고 기기 목록이 채워질 때까지
            time.sleep(1)
            point, shown_connected = ui_bounds(status["name"])
            if point:
                break
        if not point:
            return {"ok": False, "error": "블루투스 목록에서 버즈를 찾지 못했어요"}
        if shown_connected:                      # 그 사이 연결됐다. 누르면 끊긴다.
            return {"ok": True, "action": "already", "name": status["name"]}
        adb("input", "-d", COVER_DISPLAY, "tap", str(point[0]), str(point[1]))
        for _ in range(10):
            time.sleep(1)
            if buds_status()["connected"]:
                return {"ok": True, "action": "connected", "name": status["name"]}
        return {"ok": False, "error": "버즈가 응답하지 않아요(케이스를 열어 두세요)"}
    finally:
        # 커버 맨 앞이 설정일 때만 뒤로(설정이 다른 화면에 떴으면 BACK이 대시보드를 닫는다)
        if "com.android.settings" in cover_top():
            adb("input", "-d", COVER_DISPLAY, "keyevent", "KEYCODE_BACK")


def apps() -> dict:
    have = installed()
    return {app_id: {"name": name, "installed": any(p in have for p in packages), "store": bool(store)}
            for app_id, (name, packages, store) in APPS.items()}


def launch(app_id: str) -> dict:
    name, packages, store = APPS[app_id]
    have = installed()
    package = next((p for p in packages if p in have), None)
    if package:
        activity = adb("cmd", "package", "resolve-activity", "--brief", "-a", "android.intent.action.MAIN",
                       "-c", "android.intent.category.LAUNCHER", package).strip().splitlines()[-1]
        adb("am", "start", "--display", COVER_DISPLAY, "-n", activity)
        return {"ok": True, "action": "launched", "name": name}
    if store:
        adb("am", "start", "--display", COVER_DISPLAY, "-a", "android.intent.action.VIEW",
            "-d", f"market://details?id={store}")
        return {"ok": True, "action": "store", "name": name}
    return {"ok": False, "error": f"{name}이(가) 설치되어 있지 않아요"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        pass

    def reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self) -> bool:
        # 브라우저의 다른 페이지는 사전 요청 없이 이 헤더를 붙일 수 없다. 대시보드 서버만 붙여서 보낸다.
        return self.headers.get("X-Flip5") == "1"

    def do_GET(self) -> None:  # noqa: N802
        if self.path not in ("/apps", "/media") or not self.allowed():
            return self.reply(404, {"ok": False})
        try:
            if self.path == "/media":
                return self.reply(200, {"ok": True, "media": media()})
            self.reply(200, {"ok": True, "apps": apps(), "buds": buds_status()})
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self.reply(502, {"ok": False, "error": str(error)[:200]})

    def do_POST(self) -> None:  # noqa: N802
        if self.path not in ("/launch", "/notify", "/media-key", "/buds") or not self.allowed():
            return self.reply(404, {"ok": False})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024)) or b"{}")
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if self.path == "/buds":
            try:
                result = connect_buds()
                return self.reply(200 if result["ok"] else 409, result)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                return self.reply(502, {"ok": False, "error": f"버즈를 연결할 수 없어요: {str(error)[:100]}"})
        if self.path == "/media-key":
            if body.get("key") not in MEDIA_KEYS:
                return self.reply(400, {"ok": False, "error": "모르는 키"})
            try:
                media_key(body["key"])
                return self.reply(200, {"ok": True})
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                return self.reply(502, {"ok": False, "error": str(error)[:120]})
        if self.path == "/notify":
            text = str(body.get("text") or "").strip()
            if not text:
                return self.reply(400, {"ok": False, "error": "문구 없음"})
            try:
                notify(text)
                return self.reply(200, {"ok": True})
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                return self.reply(502, {"ok": False, "error": str(error)[:120]})
        app_id = body.get("app")
        if app_id not in APPS:
            return self.reply(400, {"ok": False, "error": "모르는 앱"})
        try:
            result = launch(app_id)
            self.reply(200 if result["ok"] else 404, result)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self.reply(502, {"ok": False, "error": f"앱을 열 수 없어요: {str(error)[:120]}"})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8071), Handler).serve_forever()
