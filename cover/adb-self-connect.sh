#!/data/data/com.termux/files/usr/bin/sh

# Termux의 adb를 같은 폰의 무선 디버깅에 붙인다. 붙으면 에이전트는 `ssh flip5-termux` 안에서
# `adb -s 127.0.0.1:<포트> shell input/screencap/am/uiautomator ...`로 폰을 조작할 수 있다.
# 전제(1회): USB 승인 상태에서 무선 디버깅을 켜고 "이 네트워크에서 항상 허용",
#            Termux adb를 `adb pair 127.0.0.1:<페어링 포트> <코드>`로 페어링(README).
# 무선 디버깅 포트는 켤 때마다 바뀌므로 로컬 열린 포트를 찾아 차례로 adb connect 해 본다.
# 성공하면 serial을 ~/.termux/adb-serial 에 남기고 종료 코드 0.
set -u

GUARD_LOGDIR="$HOME/.termux/logs"
SERIAL_FILE="$HOME/.termux/adb-serial"
mkdir -p "$GUARD_LOGDIR"
log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "adb-self-connect: $*" >>"$GUARD_LOGDIR/mobile-services-watchdog.log"; }

connected() {
    serial=$(cat "$SERIAL_FILE" 2>/dev/null) || return 1
    [ -n "$serial" ] && [ "$(timeout 5 adb -s "$serial" get-state 2>/dev/null)" = "device" ]
}

if connected; then
    exit 0
fi

adb start-server >/dev/null 2>&1
ports=$(python3 - <<'PY'
import socket
from concurrent.futures import ThreadPoolExecutor

def probe(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return port if s.connect_ex(("127.0.0.1", port)) == 0 else None

# Android의 임시 포트 범위에서 무선 디버깅이 포트를 고른다.
with ThreadPoolExecutor(64) as pool:
    print(" ".join(str(p) for p in pool.map(probe, range(32768, 61000)) if p))
PY
)

for port in $ports; do
    serial="127.0.0.1:$port"
    timeout 5 adb connect "$serial" >/dev/null 2>&1
    if [ "$(timeout 5 adb -s "$serial" get-state 2>/dev/null)" = "device" ]; then
        echo "$serial" >"$SERIAL_FILE"
        log "$serial 에 연결했습니다."
        echo "$serial"
        exit 0
    fi
    adb disconnect "$serial" >/dev/null 2>&1
done

rm -f "$SERIAL_FILE"
log "무선 디버깅 포트를 찾지 못했습니다(열린 포트: ${ports:-없음}). 무선 디버깅이 꺼졌거나 페어링이 풀렸을 수 있습니다."
exit 1
