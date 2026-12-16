"""데스크탑에서 도는 작업(로컬 LLM Basalt, 영상 생성 ComfyUI)의 상태를 짧게 요약한다.

둘 다 localhost API만 읽는다. 꺼져 있거나 없는 PC(Windows 등)에서는 None을 돌려준다.
Basalt가 생성 중이면 /metrics가 늦을 수 있어, 백그라운드 스레드가 3초마다 모아 두고 /api/status는 그 값만 돌려준다
(느린 작업 API 때문에 대시보드가 데스크탑을 꺼짐으로 보지 않게). ComfyUI 작업 기록은 60초 동안 캐시한다.
"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
import urllib.error
import urllib.request
from typing import Any

BASALT = os.getenv("FLIP5_BASALT_URL", "http://127.0.0.1:8090")
COMFYUI = os.getenv("FLIP5_COMFYUI_URL", "http://127.0.0.1:8188")
DAY_MS = 86_400_000

REFRESH_SECONDS = 3
_comfy_first_seen: dict[str, float] = {}
_comfy_recent: tuple[float, dict[str, Any]] | None = None
_latest: dict[str, Any] = {"basalt": None, "comfyui": None}
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()


def _get(base: str, path: str, timeout: float = 1.5) -> Any:
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:  # Basalt /health는 로딩 중 503과 JSON 본문을 준다
        try:
            return json.load(error)
        except ValueError:
            return None
    except (OSError, ValueError):
        return None


def _digits(values: list, scale: float) -> str:
    """0~9 한 글자씩으로 압축한다(576칸 맵을 몇백 바이트로)."""
    out = []
    for value in values:
        number = value if isinstance(value, (int, float)) else 0
        out.append(str(max(0, min(9, round(number / scale * 9))) if scale else 0))
    return "".join(out)


def basalt_status() -> dict[str, Any] | None:
    health = _get(BASALT, "/health")
    if not health:
        return None
    if health.get("loading") or not health.get("loaded", True):
        return {"state": "loading", "model": health.get("model"), "load_percent": health.get("percent")}
    metrics = _get(BASALT, "/metrics", 3) or {}
    status = _get(BASALT, "/v1/status") or {}
    live = metrics.get("live") or {}
    slots = live.get("slots") or {}
    if status.get("asleep") or status.get("external_sleep"):
        state = "asleep"
    elif (slots.get("active") or 0) > 0 or live.get("state") not in (None, "idle"):
        state = "busy"
    else:
        state = "idle"

    totals = metrics.get("totals") or {}
    prompt, reused = totals.get("prompt") or 0, totals.get("reused") or 0
    engine = metrics.get("engine") or {}
    spill = engine.get("spill") or {}
    expert_total = engine.get("expert_total") or spill.get("total")
    on_ram = spill.get("experts")
    experts = metrics.get("experts_map") or {}
    recent = [v for v in experts.get("recent") or [] if isinstance(v, (int, float))]
    requests = [r for r in metrics.get("requests") or [] if isinstance(r, dict)]
    last_at = max((r.get("finished_at") or r.get("started_at") or 0 for r in requests), default=None)
    return {
        "state": state,
        "model": health.get("model"),
        "tok_s": live.get("tok_s"),
        "prefill_tok_s": live.get("prefill_tok_s_mean"),
        "phase": live.get("phase"),
        "queued": live.get("queued"),
        "slots_active": slots.get("active"),
        "slots_total": slots.get("total"),
        "best_tok_s": ((metrics.get("best") or {}).get("decode") or {}).get("tok_s"),
        # 프롬프트 캐시: 다시 쓴 토큰(reused) / 전체 프롬프트 토큰. 나머지가 새로 계산한 토큰(미스)이다.
        "cache_hit": round(reused / prompt * 100, 1) if prompt else None,
        "prompt_tokens": prompt,
        "reused_tokens": reused,
        "requests": totals.get("requests"),
        # 전문가(MoE expert) 중 VRAM에 올라간 비율. 나머지는 RAM에서 읽는다(spill).
        "experts_gpu": round((expert_total - on_ram) / expert_total * 100, 1)
        if expert_total and isinstance(on_ram, (int, float)) else None,
        "expert_cache_mib": engine.get("expert_cache_mib"),
        "vram_free_mib": engine.get("vram_free_mib"),
        "tiers": _digits(experts.get("tier") or [], 9),
        "heat": _digits(experts.get("recent") or [], max(recent) if recent else 0),
        "tok_history": [v for v in ((metrics.get("history") or {}).get("tok_s") or []) if isinstance(v, (int, float))][-40:],
        "last_request_at": last_at or None,
    }


def _comfy_recent_jobs() -> dict[str, Any]:
    global _comfy_recent
    if _comfy_recent and time.monotonic() - _comfy_recent[0] < 60:
        return _comfy_recent[1]
    jobs = (_get(COMFYUI, "/api/jobs?status=completed,failed&limit=30", 3) or {}).get("jobs") or []
    now_ms = time.time() * 1000
    durations, completed, failed, last_failed = [], 0, 0, None
    for job in jobs:
        start, end = job.get("execution_start_time"), job.get("execution_end_time")
        if not isinstance(end, (int, float)):
            continue
        recent = now_ms - end <= DAY_MS
        if job.get("status") == "completed":
            completed += recent
            if isinstance(start, (int, float)) and end >= start:
                durations.append((end - start) / 1000)
        elif job.get("status") == "failed":
            failed += recent
            last_failed = max(last_failed or 0, end / 1000)
    summary = {"typical_s": statistics.median(durations) if durations else None,
               "completed_24h": completed, "failed_24h": failed, "last_failed_at": last_failed}
    _comfy_recent = (time.monotonic(), summary)
    return summary


def comfyui_status() -> dict[str, Any] | None:
    queue = _get(COMFYUI, "/queue")
    if queue is None:
        _comfy_first_seen.clear()
        return None
    running, pending = queue.get("queue_running") or [], queue.get("queue_pending") or []
    elapsed = kind = None
    if running:
        item = running[0]
        prompt_id = item[1]
        started = _comfy_first_seen.setdefault(prompt_id, time.monotonic())
        for stale in [p for p in _comfy_first_seen if p != prompt_id]:
            del _comfy_first_seen[stale]
        elapsed = round(time.monotonic() - started)
        nodes = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
        classes = {str(n.get("class_type", "")) for n in nodes.values() if isinstance(n, dict)}
        kind = "video" if any("Video" in c for c in classes) else "image"
    else:
        _comfy_first_seen.clear()
    return {"state": "busy" if running else "idle", "running": len(running), "pending": len(pending),
            "elapsed_s": elapsed, "kind": kind, **_comfy_recent_jobs()}


def _refresh_forever() -> None:
    global _latest
    while True:
        started = time.monotonic()
        result = {}
        for name, read in (("basalt", basalt_status), ("comfyui", comfyui_status)):
            try:
                result[name] = read()
            except Exception:  # 한쪽이 이상한 응답을 줘도 다른 쪽과 스레드는 계속 돈다
                result[name] = None
        _latest = result
        time.sleep(max(0.5, REFRESH_SECONDS - (time.monotonic() - started)))


def collect_workloads() -> dict[str, Any]:
    """마지막으로 모아 둔 값을 바로 돌려준다. 처음 불릴 때 수집 스레드를 띄운다."""
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = threading.Thread(target=_refresh_forever, name="workloads", daemon=True)
            _worker.start()
    return _latest
