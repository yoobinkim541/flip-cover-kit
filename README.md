# flip-cover-kit

**English** · [한국어](#한국어)

Turn the Galaxy Z Flip5 **cover screen (Flex Window, 748×720)** into an always-on status display for your home lab: liquid-cooler-style gauges for your PCs and servers, a spinning-vinyl music player with synced lyrics, alerts, an app/lighting menu, and a Dynamic-Island-style strip next to the cameras.

![Cover screen: music, CPU gauge, GPU gauge, menu](docs/images/hero.png)

`#GalaxyZFlip5` `#FlexWindow` `#CoverScreen` `#Termux` `#Tailscale` `#Homelab` `#Android` `#Dashboard` `#DynamicIsland` `#YouTubeMusic` `#Lyrics` `#OpenRGB`

## Features

| | |
|---|---|
| **Gauges** | One page per machine: 54-segment LED ring (color per segment by threshold), load arc, spinning "pump" ring, 4-minute sparkline, and three side stats (memory, disk, uptime / VRAM, CPU…). Pages rotate every 5–30 s. |
| **Workload pages** | Pages that appear only while something runs: local LLM (tokens/s, prefill, 576-cell expert map from Basalt `/metrics`) and ComfyUI video/image generation progress. |
| **Music** | Whatever music is playing on the phone (any media session except video apps such as YouTube/Netflix) as a picture-disc turntable: the album cover spins as the record, the tonearm moves inward as the track progresses. Synced lyrics (3 lines) from [LRCLIB](https://lrclib.net), cover art from the iTunes Search API, previous / play-pause / next buttons. |
| **Alerts** | Server offline, CPU/GPU overheat, disk/memory full, failed render job → full-screen red alert ring, one phone notification (notification volume, respects Do Not Disturb, never mixed into your music). Tap the red dot to see it again; the menu keeps an alert log. |
| **Menu** | Swipe up: launch apps on the cover screen (YouTube, YT Music, Netflix, …), one-tap Galaxy Buds connect, PC RGB lighting (effects + HSV sliders via OpenRGB), wake the desktop, rotation interval, mute, dim, screen off. |
| **Island** | A tiny Android overlay app uses the camera strip that web pages can't draw into: page name + clock while the dashboard is open, a spinning album disc or clock when another app is in front (tap → back to the dashboard). |
| **Readable on a tiny screen** | Long text never gets an ellipsis: it shrinks to fit (down to 60%) and then wraps at word boundaries (Korean/Japanese aware). Burn-in protection, night blackout, evening dimming. |

| Music | Gauge | Alert | Menu | Lighting |
|---|---|---|---|---|
| ![music](docs/images/music.png) | ![gauge](docs/images/gauge-server.png) | ![alert](docs/images/alert.png) | ![menu](docs/images/menu.png) | ![lighting](docs/images/lighting.png) |

Island: on top of another app (left) and as the dashboard title bar (right).

![island](docs/images/island.png)

## How it fits together

```mermaid
flowchart LR
  subgraph Phone["Galaxy Z Flip5"]
    PWA["Dashboard WebAPK<br/>(cover display)"] -- "127.0.0.1:8070" --> D["cover/dashboard.py"]
    I["Island app<br/>(overlay)"] -- "/api/island" --> D
    D -- "127.0.0.1:8071" --> L["cover/launcher.py<br/>(Termux + adb to itself)"]
    L -- "am start / media_session / notification" --> A["Android"]
  end
  D -- "Tailscale" --> P1["pc-agent on desktop"]
  D -- "Tailscale" --> P2["pc-agent on server"]
  D -- "HTTPS" --> X["LRCLIB · iTunes Search"]
```

Everything listens on `127.0.0.1` or your Tailscale address only. No accounts, no API keys (LRCLIB and iTunes Search are keyless).

## Requirements

- Galaxy Z Flip5 (cover display id `1`, 748×720). Other Flip models need the island coordinates adjusted.
- [Termux](https://termux.dev) with `python` and `android-tools` (adb). Wireless debugging paired **to the phone itself** once: enable Wireless debugging → "Pair device with pairing code" → `adb pair 127.0.0.1:<port> <code>` in Termux.
- Optional: PCs/servers running `pc-agent`, reachable over Tailscale.
- For building the island app: Android SDK (build-tools 36, platform 34) and a JDK 17+. No Gradle.

## Setup

```bash
# 1) In Termux
pkg install python android-tools cronie termux-services
mkdir -p ~/.termux/bin ~/.termux/logs          # scripts log to ~/.termux/logs/mobile-services-watchdog.log
cp cover/adb-self-connect.sh ~/.termux/bin/mobile-adb-self-connect.sh && chmod +x ~/.termux/bin/*.sh
~/.termux/bin/mobile-adb-self-connect.sh && cat ~/.termux/adb-serial        # finds the wireless-debugging port

# 2) Config (copy and edit addresses; keep it out of git)
cp cover/config.example.json ~/flip-cover.json
export FLIP_COVER_CONFIG=~/flip-cover.json

# 3) Run the dashboard server and the app launcher (use runit/termux-services to keep them up)
python cover/dashboard.py --port 8070 &
python cover/launcher.py &
```

4. On the cover screen open `http://127.0.0.1:8070` in Chrome and **Install app**. Find the WebAPK package (`adb shell pm list packages | grep webapk`), put it in `dashboard_package` and in `~/.termux/dashboard-webapk`.
5. Keep it on screen: `sv-enable crond` (restart Termux once after installing termux-services), then `crontab -e` → `*/5 * * * * ~/flip-cover-kit/cover/show.sh` (wakes the screen, relaunches the dashboard when the cover home is in front, handles dimming, restarts the island service).
6. Island app:
   ```bash
   bash island/build.sh                                  # → island/out/flip5-island.apk (debug-signed)
   adb install -r island/out/flip5-island.apk
   adb shell appops set io.github.flipcoverkit.island SYSTEM_ALERT_WINDOW allow
   adb shell pm grant io.github.flipcoverkit.island android.permission.POST_NOTIFICATIONS
   adb shell am start-foreground-service -n io.github.flipcoverkit.island/.IslandService
   ```
7. PCs: see [pc-agent/README.md](pc-agent/README.md).

### Using it

- Tap left/right or swipe sideways: previous/next page. Touching pauses rotation for 30 s.
- Swipe up: menu. Swipe down or **Close**: back.
- When music starts, the dashboard jumps to the turntable and stays there while playing. **Previous** restarts the current track first; press twice for the previous track (YouTube Music behavior).
- First touch on an alert acknowledges it; tap the top-right corner (red dot) to see it again.

### Notes and limits

- Chrome won't draw into the cover screen's camera cutout (it's on a long edge), so the island app draws that strip instead. Touches inside the strip belong to the system navigation bar; the island capsule therefore hangs ~12 dp below the strip, and that part is what you tap.
- Apps that hide third-party overlays (e.g. Settings) also hide the island.
- `morphe/morphe-update.sh` (optional) builds [Morphe](https://github.com/MorpheApp)-patched YouTube/YouTube Music on a Linux box, verifies the original APKs against Google's signing certificates with `apksigner`, signs them with a fixed key and installs over adb. Use it only with apps and accounts you are entitled to use.
- Code comments are in Korean.

## License

MIT

---

## 한국어

갤럭시 Z 플립5의 **커버 화면(플렉스 윈도우, 748×720)**을 홈랩 상태판으로 만듭니다. PC·서버 상태를 수랭 쿨러 LCD 같은 게이지로 돌려 보여 주고, 재생 중인 곡은 앨범 표지가 도는 턴테이블과 싱크 가사로, 문제가 생기면 경고 화면과 폰 알림으로 알려 줍니다. 카메라 옆 띠에는 다이나믹 아일랜드 같은 작은 앱이 붙습니다.

`#갤럭시Z플립5` `#플렉스윈도우` `#커버화면` `#Termux` `#Tailscale` `#홈랩` `#안드로이드` `#대시보드` `#다이나믹아일랜드` `#유튜브뮤직` `#가사` `#OpenRGB`

### 기능

| | |
|---|---|
| **게이지** | 기기마다 한 화면: 54칸 LED 링(칸마다 기준값 색), 점유율 호, 도는 "펌프" 링, 최근 4분 추이선, 오른쪽 세 수치(메모리·디스크·가동 시간 / VRAM·CPU…). 5~30초마다 넘깁니다. |
| **작업 화면** | 돌 때만 끼어드는 화면: 로컬 LLM(토큰/초, 프리필, Basalt `/metrics`의 576칸 전문가 맵), ComfyUI 영상·이미지 생성 진행률. |
| **음악** | 폰에서 재생 중인 곡(유튜브·넷플릭스 같은 동영상 앱은 제외)을 픽처 디스크 턴테이블로: 표지가 판으로 돌고 톤암이 곡 진행만큼 들어갑니다. [LRCLIB](https://lrclib.net) 싱크 가사 세 줄, iTunes 검색 표지, 이전·재생/일시 정지·다음 버튼. |
| **경고** | 서버 무응답, CPU/GPU 과열, 디스크·메모리 부족, 렌더 작업 실패 → 빨간 경고 링 화면과 폰 알림 한 번(알림 볼륨, 방해 금지 따름, 음악에 섞이지 않음). 빨간 점을 누르면 다시 보고, 메뉴에 경고 기록이 남습니다. |
| **메뉴** | 위로 밀기: 커버 화면에서 앱 열기(YouTube, YT Music, Netflix…), 갤럭시 버즈 바로 연결, PC RGB 조명(OpenRGB 효과·HSV 슬라이더), 데스크탑 켜기, 넘김 간격, 소리 끄기, 어둡게, 화면 끄기. |
| **아일랜드** | 웹 페이지가 그릴 수 없는 카메라 옆 띠를 작은 오버레이 앱이 씁니다: 대시보드가 보이면 화면 이름·시각, 다른 앱 위에서는 도는 앨범 원판이나 시각(누르면 대시보드로). |
| **작은 화면에서 읽히게** | 긴 글자는 말줄임표로 자르지 않고 60%까지 줄인 뒤 띄어쓰기 단위로 줄을 바꿉니다(한국어·일본어 고려). 번인 방지, 밤에는 화면 끔, 저녁에는 어둡게. |

### 설치 요약

1. Termux에 `python`, `android-tools`, `cronie`, `termux-services`를 설치하고, 무선 디버깅을 **폰 자신에** 한 번 페어링합니다(`adb pair 127.0.0.1:<포트> <코드>`).
2. `mkdir -p ~/.termux/bin ~/.termux/logs` 후 `cover/adb-self-connect.sh`를 `~/.termux/bin/mobile-adb-self-connect.sh`로 복사합니다(로그는 `~/.termux/logs/mobile-services-watchdog.log`).
3. `cover/config.example.json`을 복사해 주소를 고치고 `FLIP_COVER_CONFIG`로 지정합니다(설정 파일은 저장소에 넣지 않습니다).
4. `python cover/dashboard.py --port 8070`과 `python cover/launcher.py`를 띄웁니다(runit 등으로 상시 실행).
5. 커버 화면 Chrome에서 `http://127.0.0.1:8070`을 열어 **앱 설치**하고, WebAPK 패키지 이름을 설정의 `dashboard_package`와 `~/.termux/dashboard-webapk`에 적습니다.
6. `sv-enable crond`(termux-services 설치 후 Termux 한 번 재시작)로 crond를 켜고, 5분마다 `cover/show.sh`를 돌립니다(화면 깨우기, 대시보드 다시 띄우기, 밝기, 아일랜드 서비스 확인).
7. 아일랜드 앱은 위 영어 설명의 명령으로 빌드·설치합니다(Gradle 없이 Android SDK만).
8. PC에는 [pc-agent](pc-agent/README.md)를 Tailscale 주소에만 엽니다.

### 쓰는 법

- 왼쪽·오른쪽을 누르거나 옆으로 밀면 이전·다음 화면. 만지면 30초 동안 넘기지 않습니다.
- 위로 밀면 메뉴, 아래로 밀거나 **닫기**로 닫습니다.
- 음악이 시작되면 턴테이블 화면으로 가고, 재생 중에는 그 화면에 머뭅니다. **이전 곡**은 YouTube Music 규칙대로 먼저 곡 처음으로 가므로 두 번 누르면 이전 곡입니다.
- 경고는 첫 터치로 확인하고, 오른쪽 위 구석(빨간 점)을 누르면 다시 봅니다.

### 참고와 한계

- Chrome은 커버 화면 카메라 구멍(긴 변)에 페이지를 그리지 않아 아일랜드 앱이 그 띠를 그립니다. 띠 안의 터치는 시스템 버튼 창이 가져가므로, 캡슐을 띠 아래로 약 12dp 늘어뜨려 그 부분을 누릅니다.
- 설정 앱처럼 다른 앱 오버레이를 숨기는 앱이 앞에 있으면 아일랜드도 숨습니다.
- `morphe/morphe-update.sh`(선택)는 리눅스 서버에서 Morphe 패치 YouTube·YouTube Music을 만들고, 원본 APK를 Google 서명 인증서와 `apksigner`로 검증한 뒤 고정 키로 서명해 adb로 설치합니다. 쓸 권리가 있는 앱·계정에만 쓰세요.
- 코드 주석은 한국어입니다.

### 라이선스

MIT
