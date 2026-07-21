from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..db import Database
from ..models import ManualCandidate
from ..util import json_dumps, json_loads, new_id, now_ms


class VideoRepository:
    def __init__(self, db: Database):
        self.db = db

    def upsert(self, candidate: Mapping[str, Any], source: str | None = None) -> dict[str, Any]:
        timestamp = now_ms()
        bvid = str(candidate["bvid"])
        normalized = {
            "bvid": bvid,
            "avid": candidate.get("avid"),
            "cid": candidate.get("cid"),
            "title": str(candidate.get("title") or f"视频 {bvid}"),
            "up_mid": candidate.get("up_mid"),
            "up_name": str(candidate.get("up_name") or ""),
            "duration": max(0, int(candidate.get("duration") or 0)),
            "tname": str(candidate.get("tname") or ""),
            "tags": [str(tag) for tag in candidate.get("tags", []) if str(tag).strip()],
            "pubdate": candidate.get("pubdate"),
            "cover_url": str(candidate.get("cover_url") or candidate.get("pic") or ""),
            "stat": dict(candidate.get("stat") or {}),
            "source": source or str(candidate.get("source") or "manual"),
            "official_position": int(candidate.get("official_position") or 0),
        }
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO videos"
                "(bvid,avid,cid,title,up_mid,up_name,duration,tname,tags_json,pubdate,cover_url,"
                "stat_json,source,first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(bvid) DO UPDATE SET "
                "avid=COALESCE(excluded.avid,videos.avid), cid=COALESCE(excluded.cid,videos.cid), "
                "title=excluded.title, up_mid=COALESCE(excluded.up_mid,videos.up_mid), "
                "up_name=CASE WHEN excluded.up_name='' THEN videos.up_name ELSE excluded.up_name END, "
                "duration=CASE WHEN excluded.duration=0 THEN videos.duration ELSE excluded.duration END, "
                "tname=CASE WHEN excluded.tname='' THEN videos.tname ELSE excluded.tname END, "
                "tags_json=CASE WHEN excluded.tags_json='[]' THEN videos.tags_json ELSE excluded.tags_json END, "
                "pubdate=COALESCE(excluded.pubdate,videos.pubdate), "
                "cover_url=CASE WHEN excluded.cover_url='' THEN videos.cover_url ELSE excluded.cover_url END, "
                "stat_json=CASE WHEN excluded.stat_json='{}' THEN videos.stat_json ELSE excluded.stat_json END, "
                "source=excluded.source,last_seen_at=excluded.last_seen_at",
                (
                    bvid, normalized["avid"], normalized["cid"], normalized["title"],
                    normalized["up_mid"], normalized["up_name"], normalized["duration"],
                    normalized["tname"], json_dumps(normalized["tags"]), normalized["pubdate"],
                    normalized["cover_url"], json_dumps(normalized["stat"]), normalized["source"],
                    timestamp, timestamp,
                ),
            )
            row = connection.execute(
                "SELECT * FROM videos WHERE bvid=?", (bvid,)
            ).fetchone()
        if row is None:  # pragma: no cover - guarded by the successful upsert
            raise RuntimeError(f"video upsert lost row: {bvid}")
        merged = self.from_row(dict(row))
        # Position belongs to this collection attempt rather than the mutable
        # video entity, so retain it from the incoming provider envelope.
        merged["official_position"] = normalized["official_position"]
        return merged

    def get(self, bvid: str) -> dict[str, Any] | None:
        row = self.db.fetch_one("SELECT * FROM videos WHERE bvid=?", (bvid,))
        return self.from_row(row) if row else None

    @staticmethod
    def from_row(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "bvid": row["bvid"], "cid": row.get("cid"), "title": row["title"],
            "up_mid": row.get("up_mid"), "up_name": row.get("up_name", ""),
            "duration": row.get("duration", 0), "tname": row.get("tname", ""),
            "tags": json_loads(row.get("tags_json"), []), "pubdate": row.get("pubdate"),
            "cover_url": row.get("cover_url", ""), "stat": json_loads(row.get("stat_json"), {}),
            "source": row.get("source", "manual"),
        }

    @staticmethod
    def feature_snapshot(video: Mapping[str, Any]) -> dict[str, Any]:
        """Return the immutable feature envelope used by one recommendation."""
        return {
            "bvid": str(video.get("bvid") or ""),
            "cid": video.get("cid"),
            "title": str(video.get("title") or ""),
            "up_mid": video.get("up_mid"),
            "up_name": str(video.get("up_name") or ""),
            "duration": max(0, int(video.get("duration") or 0)),
            "tname": str(video.get("tname") or ""),
            "tags": [
                str(tag)
                for tag in video.get("tags", []) or []
                if str(tag).strip()
            ],
            "pubdate": video.get("pubdate"),
            "cover_url": str(video.get("cover_url") or ""),
            "stat": dict(video.get("stat") or {}),
            "source": str(video.get("source") or "unknown"),
        }

    @staticmethod
    def from_run_row(row: Mapping[str, Any]) -> dict[str, Any]:
        """Restore the immutable feature snapshot captured for a run candidate.

        Runs created before the snapshot field existed intentionally fall back to
        the current video row. New behavior replay must not silently move historic
        evidence when later detail enrichment changes tags, duration, or uploader.
        """
        fallback = VideoRepository.from_row(row)
        payload = json_loads(
            row.get("candidate_payload_json")
            or row.get("run_candidate_payload_json")
            or row.get("payload_json"),
            {},
        )
        snapshot = payload.get("feature_snapshot") if isinstance(payload, Mapping) else None
        if not isinstance(snapshot, Mapping):
            return fallback
        restored = dict(fallback)
        for key in (
            "bvid",
            "cid",
            "title",
            "up_mid",
            "up_name",
            "duration",
            "tname",
            "pubdate",
            "cover_url",
            "source",
        ):
            if key in snapshot:
                restored[key] = snapshot[key]
        if "tags" in snapshot:
            restored["tags"] = [str(tag) for tag in snapshot.get("tags") or []]
        if "stat" in snapshot:
            restored["stat"] = dict(snapshot.get("stat") or {})
        restored["bvid"] = str(
            restored.get("bvid") or row.get("candidate_bvid") or row["bvid"]
        )
        return restored

    def manual_import(self, items: Sequence[ManualCandidate]) -> list[str]:
        bvids: list[str] = []
        for position, item in enumerate(items):
            candidate = item.model_dump()
            candidate.update(source="manual", official_position=position)
            video = self.upsert(candidate, "manual")
            self.db.execute(
                "INSERT INTO candidate_cache(id,bvid,source,official_position,fetched_at,expires_at,payload_json) "
                "VALUES(?,?,?,?,?,NULL,?)",
                (new_id("cache"), video["bvid"], "manual", position, now_ms(), json_dumps(video)),
            )
            bvids.append(video["bvid"])
        return bvids
