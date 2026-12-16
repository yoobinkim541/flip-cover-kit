from __future__ import annotations

import os

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from . import lighting
from .collectors import collect_status


app = FastAPI(
    title="Flip5 PC Agent",
    version="0.1.0",
    description="Local Windows status API for the Flip5 project.",
)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/status")
def status() -> dict:
    return collect_status()


class LightingRequest(BaseModel):
    effect: str
    color: str | None = None
    brightness: int | None = None


@app.post("/api/lighting")
def set_lighting(request: LightingRequest, x_flip5: str | None = Header(default=None)) -> dict:
    # 사용자 지정 헤더가 있어야 받는다. 브라우저의 다른 사이트는 CORS 사전 요청 없이 이 헤더를 붙일 수 없다.
    if x_flip5 != "1":
        raise HTTPException(status_code=403, detail="missing X-Flip5 header")
    try:
        return {"ok": True, "lighting": lighting.apply(request.effect, request.color, request.brightness)}
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="openrgb-tempglow is not installed on this PC")
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))


if __name__ == "__main__":
    import uvicorn

    # 빈 값이면 uvicorn이 모든 인터페이스에 열리므로 로컬 바인딩으로 되돌린다.
    host = os.getenv("FLIP5_API_HOST") or "127.0.0.1"
    port = int(os.getenv("FLIP5_API_PORT", "8787"))
    # 대시보드가 몇 초마다 읽으므로 요청마다 남는 접근 로그는 끈다(오류 로그는 남음).
    uvicorn.run(app, host=host, port=port, access_log=False)
