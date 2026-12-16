from __future__ import annotations

import datetime as dt
import json
import os
import urllib.parse
import urllib.request
from typing import Any


OPENAI_USAGE_URL = "https://api.openai.com/v1/organization/usage/completions"
OPENAI_COSTS_URL = "https://api.openai.com/v1/organization/costs"
ANTHROPIC_USAGE_URL = "https://api.anthropic.com/v1/organizations/usage_report/messages"


def _enabled() -> bool:
    return os.getenv("FLIP5_ENABLE_USAGE", "0").lower() in {"1", "true", "yes"}


def _today_range() -> tuple[int, int]:
    now = dt.datetime.now(dt.UTC)
    start = dt.datetime(now.year, now.month, now.day, tzinfo=dt.UTC)
    return int(start.timestamp()), int(now.timestamp())


def _get_json(url: str, headers: dict[str, str], params: dict[str, Any]) -> dict[str, Any]:
    query = urllib.parse.urlencode(params, doseq=True)
    request = urllib.request.Request(
        f"{url}?{query}",
        headers=headers,
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=4) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("usage response is not an object")
    return payload


def _openai_usage(key: str) -> dict[str, Any]:
    start, end = _today_range()
    headers = {"Authorization": f"Bearer {key}"}
    params = {"start_time": start, "end_time": end, "bucket_width": "1d", "limit": 1}
    usage = _get_json(OPENAI_USAGE_URL, headers, params)
    input_tokens = 0
    output_tokens = 0
    requests = 0
    for bucket in usage.get("data", []):
        for result in bucket.get("results", []):
            input_tokens += int(result.get("input_tokens") or 0)
            output_tokens += int(result.get("output_tokens") or 0)
            requests += int(result.get("num_model_requests") or 0)

    cost = None
    try:
        costs = _get_json(OPENAI_COSTS_URL, headers, params)
        amount = 0.0
        found = False
        for bucket in costs.get("data", []):
            for result in bucket.get("results", []):
                value = result.get("amount", {}).get("value")
                if value is not None:
                    amount += float(value)
                    found = True
        cost = round(amount, 6) if found else None
    except Exception:
        # Token usage remains useful when the costs endpoint is unavailable.
        pass

    return {
        "available": True,
        "source": "openai-api",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "requests": requests,
        "cost": cost,
    }


def _anthropic_usage(key: str) -> dict[str, Any]:
    start, _ = _today_range()
    start_at = dt.datetime.fromtimestamp(start, tz=dt.UTC).isoformat().replace("+00:00", "Z")
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }
    params = {
        "starting_at": start_at,
        "bucket_width": "1d",
        "limit": 1,
    }
    usage = _get_json(ANTHROPIC_USAGE_URL, headers, params)
    input_tokens = 0
    output_tokens = 0
    for bucket in usage.get("data", []):
        for result in bucket.get("results", []):
            input_tokens += int(result.get("uncached_input_tokens") or 0)
            input_tokens += int(result.get("cache_read_input_tokens") or 0)
            cache_creation = result.get("cache_creation") or {}
            input_tokens += int(cache_creation.get("ephemeral_5m_input_tokens") or 0)
            input_tokens += int(cache_creation.get("ephemeral_1h_input_tokens") or 0)
            output_tokens += int(result.get("output_tokens") or 0)

    return {
        "available": True,
        "source": "anthropic-api",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost": None,
    }


def collect_usage() -> dict[str, Any]:
    """Return opt-in API usage data without exposing keys or raw responses."""
    if not _enabled():
        return {"enabled": False, "providers": {}}

    providers: dict[str, Any] = {}
    openai_key = os.getenv("OPENAI_ADMIN_KEY")
    if openai_key:
        try:
            providers["openai"] = _openai_usage(openai_key)
        except Exception:
            providers["openai"] = {"available": False, "source": "openai-api"}

    anthropic_key = os.getenv("ANTHROPIC_ADMIN_KEY")
    if anthropic_key:
        try:
            providers["anthropic"] = _anthropic_usage(anthropic_key)
        except Exception:
            providers["anthropic"] = {"available": False, "source": "anthropic-api"}

    return {"enabled": True, "providers": providers}
