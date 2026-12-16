#!/data/data/com.termux/files/usr/bin/sh
# 커버 화면에 상태 대시보드 앱(설치한 WebAPK)이 떠 있게 한다. crond가 5분마다 실행한다.
# - 밤 시간대(night_hours)에는 아무것도 하지 않는다. 페이지가 화면 잠금을 놓아 화면이 꺼진다.
# - 잠들기 전 시간대(dim_hours)에는 커버 밝기를 수동 최저 근처로 낮추고, 그 밖에는 자동 밝기로 되돌린다.
# - 화면이 꺼져 있으면 깨우고, 커버 화면 맨 위가 대시보드가 아니면 다시 띄운다.
# 전제: Termux adb가 폰 자신에 붙어 있다(mobile-adb-self-connect.sh), 패키지 이름은 ~/.termux/dashboard-webapk.
set -u

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "dashboard-show: $*" >>"$HOME/.termux/logs/mobile-services-watchdog.log"; }

package=$(cat "$HOME/.termux/dashboard-webapk" 2>/dev/null) || { log "~/.termux/dashboard-webapk 없음"; exit 1; }
period=$(curl -s -m 5 http://127.0.0.1:8070/api/state | python3 -c '
import json, sys, time
state = json.load(sys.stdin)
hour = time.localtime().tm_hour
inside = lambda r: r[0] <= hour < r[1] if r[0] < r[1] else hour >= r[0] or hour < r[1]
# 메뉴에서 "화면 끄기"를 눌렀으면 그 시각까지는 밤처럼 아무것도 하지 않는다
off = time.time() < state.get("screen_off_until", 0)
print("night" if off or inside(state["night_hours"]) else "dim" if inside(state["dim_hours"]) else "day")
' 2>/dev/null) || { log "대시보드 서버 응답 없음"; exit 1; }
[ "$period" = night ] && exit 0

"$HOME/.termux/bin/mobile-adb-self-connect.sh" || { log "adb 연결 실패"; exit 1; }
serial=$(cat "$HOME/.termux/adb-serial")
ashell() { timeout 15 adb -s "$serial" shell "$@" | tr -d '\r'; }

# 커버 밝기(sub_screen_brightness, 0~255). 낮추기 전 값을 저장해 두었다가 낮에 되돌린다
# (Samsung 자동 밝기는 이 값을 기준점으로 쓰므로 12로 남기면 낮에도 어둡다). 바뀔 때만 쓰고 기록한다.
saved="$HOME/.termux/cover-brightness"
want_mode=1; [ "$period" = dim ] && want_mode=0
if [ "$(ashell settings get system sub_screen_brightness_mode)" != "$want_mode" ]; then
    if [ "$want_mode" = 0 ]; then
        ashell settings get system sub_screen_brightness >"$saved"
        ashell settings put system sub_screen_brightness 12
    elif [ -s "$saved" ]; then
        ashell settings put system sub_screen_brightness "$(cat "$saved")"
        rm -f "$saved"
    fi
    ashell settings put system sub_screen_brightness_mode "$want_mode"
    log "커버 밝기: $period"
fi

if ! ashell dumpsys power | grep -q 'mWakefulness=Awake'; then
    ashell input keyevent KEYCODE_WAKEUP
    log "화면을 깨웠습니다"
fi
# 커버 화면(Display #1)의 맨 위가 커버 홈(SubHomeActivity)이거나 비어 있을 때만 대시보드를 다시 띄운다.
# 메뉴에서 연 YouTube 같은 앱이 떠 있으면 건드리지 않는다(뒤로 가면 대시보드로 돌아온다).
top=$(ashell dumpsys activity activities | sed -n '/^Display #1/,/^Display #0/p' | grep -m1 'topResumedActivity' || true)
if [ -z "$top" ] || printf '%s' "$top" | grep -q 'SubHomeActivity'; then
    activity=$(ashell cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER "$package" | tail -n 1)
    ashell am start --display 1 -n "$activity" >/dev/null
    log "커버 화면에 대시보드를 다시 띄웠습니다"
fi
# 커버 화면 아일랜드 앱(android-island)이 설치돼 있으면 서비스가 떠 있게 한다(강제 종료·업데이트 뒤에도 5분 안에 돌아온다)
island=io.github.flipcoverkit.island
if ashell pm path "$island" | grep -q package: && ! ashell dumpsys activity services "$island" | grep -q ServiceRecord; then
    ashell am start-foreground-service -n "$island/.IslandService" >/dev/null
    log "아일랜드 서비스를 다시 띄웠습니다"
fi
