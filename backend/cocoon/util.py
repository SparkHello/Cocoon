from __future__ import annotations

import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any


BVID_RE = re.compile(r"(?i)(BV[0-9A-Za-z]{10})")


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def now_s() -> int:
    return int(time.time())


def utc_iso(timestamp_ms: int | None = None) -> str:
    timestamp_ms = now_ms() if timestamp_ms is None else timestamp_ms
    return datetime.fromtimestamp(timestamp_ms / 1000, UTC).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def json_loads(value: str | bytes | None, default: Any = None) -> Any:
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def extract_bvid(value: str | None) -> str | None:
    if not value:
        return None
    match = BVID_RE.search(value)
    return match.group(1) if match else None


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))
