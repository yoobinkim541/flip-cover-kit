# pc-agent

**English** · [한국어](#한국어)

A small FastAPI service that exposes a PC's status as JSON for the cover dashboard: CPU/GPU load and temperature, memory, disk, uptime, plus optional summaries of a local LLM server (Basalt `/metrics`) and ComfyUI, and an OpenRGB lighting endpoint ([openrgb-tempglow](https://github.com/yoobinkim541/openrgb-tempglow) config). Runs on Linux and Windows.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
FLIP5_API_HOST=127.0.0.1 FLIP5_API_PORT=8787 .venv/bin/python -m app.main
curl http://127.0.0.1:8787/api/status
python -m unittest discover -s tests
```

- Bind it to your Tailscale address only. `deploy/pc-agent.service` (systemd user unit) refuses to start with an empty address so it never listens on the LAN.
- `POST /api/lighting` requires the header `X-Flip5: 1` and only edits effect/color/brightness in `~/.config/openrgb-tempglow/config.json` (atomic write).
- Usage reporting for OpenAI/Anthropic is off unless `FLIP5_ENABLE_USAGE=1` and the admin keys are set in the environment.

---

## 한국어

커버 대시보드가 읽는 PC 상태 API입니다. CPU·GPU 점유율과 온도, 메모리, 디스크, 가동 시간을 JSON으로 주고, 있으면 로컬 LLM 서버(Basalt `/metrics`)와 ComfyUI 요약, OpenRGB 조명 설정 API도 줍니다. Linux와 Windows에서 같은 코드가 돕니다.

- 위 명령으로 설치·실행·테스트합니다. 주소는 Tailscale 주소에만 여세요. `deploy/pc-agent.service`(systemd 사용자 서비스)는 주소가 비면 시작하지 않아 집 LAN에 열리지 않습니다.
- `POST /api/lighting`은 `X-Flip5: 1` 헤더가 있어야 하고, openrgb-tempglow 설정의 효과·색·밝기만 원자적으로 바꿉니다.
- OpenAI·Anthropic 사용량은 `FLIP5_ENABLE_USAGE=1`과 관리자 키 환경 변수가 있을 때만 읽습니다.
