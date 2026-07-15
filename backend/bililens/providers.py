from __future__ import annotations

import asyncio
import hashlib
import json
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

import httpx

from .db import Database
from .secrets import CredentialStore
from .util import extract_bvid, json_dumps, new_id, now_ms


MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]
RISK_CODES = {-352, -412}
AUTH_CODES = {-101, -111}


def mixin_key(origin: str) -> str:
    if len(origin) < 64:
        raise ValueError("WBI key material is incomplete")
    return "".join(origin[index] for index in MIXIN_TAB)[:32]


def sign_wbi(
    params: Mapping[str, Any], img_key: str, sub_key: str, *, timestamp: int | None = None
) -> dict[str, Any]:
    signed: dict[str, Any] = {**params, "wts": timestamp or int(time.time())}
    filtered: dict[str, str] = {}
    for key, value in sorted(signed.items()):
        filtered[key] = "".join(character for character in str(value) if character not in "!'()*")
    query = urllib.parse.urlencode(filtered)
    filtered["w_rid"] = hashlib.md5(
        (query + mixin_key(img_key + sub_key)).encode(), usedforsecurity=False
    ).hexdigest()
    return filtered


class CandidateProvider(Protocol):
    name: str

    async def collect(self, *, pages: int = 2, page_size: int = 12, manual_probe: bool = False) -> list[dict[str, Any]]:
        ...


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, kind: str = "request"):
        super().__init__(message)
        self.code = code
        self.kind = kind


class CircuitOpenError(ProviderError):
    pass


class CircuitBreaker:
    def __init__(self, db: Database, provider: str = "bilibili"):
        self.db = db
        self.provider = provider

    def state(self) -> dict[str, Any]:
        row = self.db.fetch_one("SELECT * FROM provider_circuit WHERE provider=?", (self.provider,))
        if not row:
            return {
                "provider": self.provider,
                "state": "closed",
                "paused_until": None,
                "manual_probe_used": False,
                "last_code": None,
                "last_error": None,
            }
        row["manual_probe_used"] = bool(row["manual_probe_used"])
        if row["state"] == "paused" and row["paused_until"] and row["paused_until"] <= now_ms():
            self.reset()
            return self.state()
        return row

    def before_request(self, *, manual_probe: bool = False) -> None:
        state = self.state()
        if state["state"] in {"disabled", "schema_disabled"}:
            raise CircuitOpenError("实验适配器已因重复失败禁用", kind="disabled")
        if state["state"] == "auth_required":
            if manual_probe and not state["manual_probe_used"]:
                self.db.execute(
                    "UPDATE provider_circuit SET manual_probe_used=1, updated_at=? WHERE provider=?",
                    (now_ms(), self.provider),
                )
                return
            raise CircuitOpenError("Bilibili 凭证需要更新", kind="auth_required")
        if state["state"] != "paused":
            return
        if manual_probe and not state["manual_probe_used"]:
            self.db.execute(
                "UPDATE provider_circuit SET manual_probe_used=1, updated_at=? WHERE provider=?",
                (now_ms(), self.provider),
            )
            return
        raise CircuitOpenError(
            "实验适配器处于 24 小时暂停期",
            code=state.get("last_code"),
            kind="paused",
        )

    def record_failure(self, *, code: int | None, kind: str, message: str) -> dict[str, Any]:
        timestamp = now_ms()
        safe_message = message[:500]
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO provider_failures(id, provider, code, kind, message, occurred_at) "
                "VALUES(?,?,?,?,?,?)",
                (new_id("pf"), self.provider, code, kind, safe_message, timestamp),
            )
            recent_risk = connection.execute(
                "SELECT COUNT(*) FROM provider_failures WHERE provider=? AND occurred_at>=? "
                "AND code IN (-352,-412)",
                (self.provider, timestamp - 7 * 86_400_000),
            ).fetchone()[0]
            if kind == "schema":
                state = "schema_disabled"
            elif kind == "auth":
                state = "auth_required"
            else:
                state = "disabled" if recent_risk >= 3 else "paused"
            paused_until = None if state == "disabled" else timestamp + 24 * 60 * 60 * 1000
            if state in {"schema_disabled", "auth_required"}:
                paused_until = None
            connection.execute(
                "INSERT INTO provider_circuit"
                "(provider,state,paused_until,manual_probe_used,last_code,last_error,updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET "
                "state=excluded.state, paused_until=excluded.paused_until, manual_probe_used=0, "
                "last_code=excluded.last_code, last_error=excluded.last_error, updated_at=excluded.updated_at",
                (self.provider, state, paused_until, 0, code, safe_message, timestamp),
            )
        return self.state()

    def reset(self) -> None:
        self.db.execute(
            "INSERT INTO provider_circuit"
            "(provider,state,paused_until,manual_probe_used,last_code,last_error,updated_at) "
            "VALUES(?, 'closed', NULL, 0, NULL, NULL, ?) ON CONFLICT(provider) DO UPDATE SET "
            "state='closed', paused_until=NULL, manual_probe_used=0, updated_at=excluded.updated_at",
            (self.provider, now_ms()),
        )


@dataclass(slots=True)
class FixtureProvider:
    path: Path | None
    name: str = "fixture"

    async def collect(
        self, *, pages: int = 2, page_size: int = 12, manual_probe: bool = False
    ) -> list[dict[str, Any]]:
        del manual_probe
        if not self.path or not self.path.exists():
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        items = raw.get("items", raw) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise ProviderError("fixture schema invalid", kind="schema")
        return [dict(item) for item in items[: min(4, pages) * min(12, page_size)]]


class BiliReadProvider:
    """Low-frequency, read-only experimental adapter; it never bypasses risk controls."""

    name = "bilibili-experimental"
    base_url = "https://api.bilibili.com"

    def __init__(
        self,
        db: Database,
        credentials: CredentialStore | None = None,
        client: httpx.AsyncClient | None = None,
        enabled: bool = True,
    ):
        self.db = db
        self.credentials = credentials or CredentialStore()
        cookie = self.credentials.get("bili_cookie") or "" if enabled else ""
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(15),
            headers={
                "User-Agent": "BiliLens/0.1 (local personal read-only experiment)",
                "Referer": "https://www.bilibili.com/",
                **({"Cookie": cookie} if cookie else {}),
            },
        )
        self.breaker = CircuitBreaker(db)
        self._wbi_keys: tuple[str, str, float] | None = None
        self._request_lock = asyncio.Lock()
        self._last_request = 0.0

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def _rate_limit(self) -> None:
        async with self._request_lock:
            delay = 1.0 - (time.monotonic() - self._last_request)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_request = time.monotonic()

    async def _keys(self) -> tuple[str, str]:
        if self._wbi_keys and time.monotonic() - self._wbi_keys[2] < 86_400:
            return self._wbi_keys[0], self._wbi_keys[1]
        payload = await self._request("/x/web-interface/nav", {}, signed=False)
        try:
            image = payload["data"]["wbi_img"]
            pick = lambda url: str(url).rsplit("/", 1)[1].split(".", 1)[0]
            keys = pick(image["img_url"]), pick(image["sub_url"])
        except (KeyError, TypeError, IndexError) as exc:
            self.breaker.record_failure(code=None, kind="schema", message="nav WBI schema drift")
            raise ProviderError("nav WBI schema drift", kind="schema") from exc
        self._wbi_keys = keys[0], keys[1], time.monotonic()
        return keys

    async def _request(
        self, path: str, params: Mapping[str, Any], *, signed: bool = True
    ) -> dict[str, Any]:
        actual = dict(params)
        if signed:
            img, sub = await self._keys()
            actual = sign_wbi(actual, img, sub)
        try:
            async with self._request_lock:
                delay = 1.0 - (time.monotonic() - self._last_request)
                if delay > 0:
                    await asyncio.sleep(delay)
                self._last_request = time.monotonic()
                response = await self.client.get(path, params=actual)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderError("Bilibili read request failed", kind="network") from exc
        if not isinstance(payload, dict) or "code" not in payload:
            self.breaker.record_failure(code=None, kind="schema", message="response envelope drift")
            raise ProviderError("Bilibili response schema drift", kind="schema")
        code = int(payload.get("code", 0))
        if code:
            kind = "risk" if code in RISK_CODES else "auth" if code in AUTH_CODES else "api"
            if kind in {"risk", "auth"}:
                self.breaker.record_failure(code=code, kind=kind, message=str(payload.get("message", "")))
            raise ProviderError(str(payload.get("message") or f"Bilibili code {code}"), code=code, kind=kind)
        return payload

    def _record_filtered(self, item: Any, reason: str) -> None:
        self.db.execute(
            "INSERT INTO candidate_filter_events(id,provider,reason,item_json,occurred_at) VALUES(?,?,?,?,?)",
            (new_id("filter"), self.name, reason, json_dumps(item), now_ms()),
        )

    @staticmethod
    def _parse_item(item: Mapping[str, Any], position: int) -> dict[str, Any]:
        owner, stat = item.get("owner") or {}, item.get("stat") or {}
        bvid = extract_bvid(str(item.get("bvid") or ""))
        if not bvid:
            raise KeyError("bvid")
        return {
            "bvid": str(bvid),
            "cid": item.get("cid"),
            "title": str(item.get("title") or "未命名视频"),
            "up_mid": owner.get("mid") or item.get("mid"),
            "up_name": str(owner.get("name") or item.get("name") or ""),
            "duration": max(0, int(item.get("duration") or 0)),
            "tname": str(item.get("tname") or ""),
            "tags": list(item.get("tags") or []),
            "cover_url": str(item.get("pic") or item.get("cover_url") or ""),
            "stat": dict(stat) if isinstance(stat, dict) else {},
            "pubdate": item.get("pubdate"),
            "source": "rcmd",
            "official_position": position,
        }

    async def collect(
        self, *, pages: int = 2, page_size: int = 12, manual_probe: bool = False
    ) -> list[dict[str, Any]]:
        self.breaker.before_request(manual_probe=manual_probe)
        pages, page_size = min(2, max(1, pages)), min(12, max(1, page_size))
        output: list[dict[str, Any]] = []
        ordinary_seen = 0
        for page in range(pages):
            payload = await self._request(
                "/x/web-interface/wbi/index/top/feed/rcmd",
                {
                    "fresh_type": 4,
                    "ps": page_size,
                    "fresh_idx": page + 1,
                    "fresh_idx_1h": page + 1,
                    "brush": page + 1,
                },
            )
            items = (payload.get("data") or {}).get("item")
            if not isinstance(items, list):
                self.breaker.record_failure(code=None, kind="schema", message="recommendation item missing")
                raise ProviderError("recommendation schema drift", kind="schema")
            for item in items:
                if not isinstance(item, dict):
                    self._record_filtered(item, "invalid_item")
                    continue
                goto = str(item.get("goto") or "av")
                if item.get("ad_info") or item.get("business_info") or goto not in {"av", "video"}:
                    self._record_filtered(item, "non_video_or_ad")
                    continue
                ordinary_seen += 1
                try:
                    output.append(self._parse_item(item, len(output)))
                except (KeyError, TypeError, ValueError):
                    self._record_filtered(item, "schema_item")
        if ordinary_seen and not output:
            self.breaker.record_failure(
                code=None, kind="schema", message="all ordinary recommendation items failed parsing"
            )
            raise ProviderError("recommendation item schema drift", kind="schema")
        self.breaker.reset()
        return output[:24]

    async def fetch_detail(self, bvid: str) -> dict[str, Any]:
        self.breaker.before_request()
        payload = await self._request("/x/web-interface/wbi/view/detail", {"bvid": bvid})
        data = payload.get("data") or {}
        view = data.get("View") or data.get("view") or data
        tags = data.get("Tags") or data.get("tags") or []
        parsed = self._parse_item({**view, "tags": [tag.get("tag_name", tag) if isinstance(tag, dict) else tag for tag in tags]}, 0)
        self.breaker.reset()
        return parsed

    async def fetch_history(self, page_size: int = 30) -> list[dict[str, Any]]:
        self.breaker.before_request()
        payload = await self._request(
            "/x/web-interface/history/cursor", {"business": "archive", "ps": min(30, page_size)}, signed=False
        )
        items = (payload.get("data") or {}).get("list")
        if not isinstance(items, list):
            self.breaker.record_failure(code=None, kind="schema", message="history list missing")
            raise ProviderError("history schema drift", kind="schema")
        output = []
        for item in items:
            history = item.get("history") or {}
            bvid = history.get("bvid") or item.get("bvid")
            if bvid:
                output.append(
                    {
                        "bvid": bvid,
                        "cid": history.get("cid") or item.get("cid"),
                        "progress": int(item.get("progress") or 0),
                        "duration": int(item.get("duration") or 0),
                        "viewed_at": int(item.get("view_at") or 0) * 1000,
                        "source_id": f"history:{bvid}:{history.get('cid') or item.get('cid')}:{item.get('view_at')}",
                        "raw": item,
                    }
                )
        self.breaker.reset()
        return output
