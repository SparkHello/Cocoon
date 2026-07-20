from __future__ import annotations

import asyncio
import json
import math
import random
from datetime import datetime
from typing import Any, Mapping, Sequence

from .attribution import attribute_history
from .config import SHANGHAI, Settings
from .db import Database
from .llm import DeepSeekAdapter, DeterministicLLM, KimiAdapter, LLMError, parse_with_fallback
from .models import (
    ClientEvent,
    EventBatchResponse,
    EventError,
    EventType,
    FeedRunRequest,
    InstructionAction,
    ManualCandidate,
)
from .preferences import PreferenceService
from .providers import BiliReadProvider, FixtureProvider, ProviderError
from .recommender import (
    Posterior,
    Recommender,
    apply_hard_filters,
    candidate_similarity,
    posterior_updates,
    preference_matches,
    satisfaction_reward,
    team_draft_interleave,
)
from .util import clamp, json_dumps, json_loads, new_id, now_ms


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
        self.db.execute(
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
        return normalized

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


class FeedService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        preferences: PreferenceService,
        bili: BiliReadProvider,
        fixture: FixtureProvider,
        deepseek: DeepSeekAdapter | None = None,
    ):
        self.db, self.settings, self.preferences = db, settings, preferences
        self.bili, self.fixture = bili, fixture
        self.deepseek = deepseek
        self.videos = VideoRepository(db)
        self._tasks: set[asyncio.Task[Any]] = set()

    async def _apply_semantic_matches(
        self,
        candidates: Sequence[dict[str, Any]],
        preferences: Sequence[Mapping[str, Any]],
    ) -> None:
        semantic = [
            preference
            for preference in preferences
            if preference.get("scope_type") == "semantic"
            and preference.get("active", True)
            and not preference.get("shadow", False)
            and float(preference.get("confidence", 0)) >= 0.55
        ][:3]
        if not semantic or not self.deepseek or not self.deepseek.enabled or not candidates:
            return
        public_fields = ("bvid", "title", "up_name", "duration", "tname", "tags")
        try:
            payload = await self.deepseek.complete_json(
                [
                    {
                        "role": "system",
                        "content": (
                            "只判断每个候选是否命中给定语义条件，不排序、不推荐、不生成新偏好。"
                            "返回JSON {matches:[{bvid,preference_id,strength}]}；"
                            "strength为0到1，未命中可省略。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": json_dumps(
                            {
                                "conditions": [
                                    {
                                        "preference_id": item["id"],
                                        "label": item.get("scope_value"),
                                        "condition": item.get("condition", ""),
                                    }
                                    for item in semantic
                                ],
                                "candidates": [
                                    {key: candidate.get(key) for key in public_fields}
                                    for candidate in candidates[:24]
                                ],
                            }
                        ),
                    },
                ],
                max_tokens=900,
            )
        except LLMError:
            return
        allowed_bvids = {str(candidate.get("bvid")) for candidate in candidates}
        allowed_preferences = {str(preference["id"]) for preference in semantic}
        by_bvid = {str(candidate.get("bvid")): candidate for candidate in candidates}
        matches = payload.get("matches", [])
        if not isinstance(matches, list):
            return
        for match in matches[:72]:
            if not isinstance(match, Mapping):
                continue
            bvid = str(match.get("bvid", ""))
            preference_id = str(match.get("preference_id", ""))
            if bvid not in allowed_bvids or preference_id not in allowed_preferences:
                continue
            try:
                strength = clamp(float(match.get("strength", 0)))
            except (TypeError, ValueError):
                continue
            by_bvid[bvid].setdefault("_semantic_matches", {})[preference_id] = strength

    def _posteriors(self) -> dict[str, Posterior]:
        return {
            row["feature_key"]: Posterior(row["alpha"], row["beta"], row["evidence_count"])
            for row in self.db.fetch_all("SELECT * FROM feature_posteriors")
        }

    def _auto_mode(self) -> str:
        impressions = int(self.db.scalar("SELECT COUNT(*) FROM impressions") or 0)
        watches = int(self.db.scalar(
            "SELECT COUNT(DISTINCT impression_id) FROM watch_observations WHERE impression_id IS NOT NULL AND ambiguous=0"
        ) or 0)
        active_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(occurred_at/1000,'unixepoch','+8 hours')) FROM impressions"
        ) or 0)
        if impressions < 300 or watches < 30 or active_days < 5:
            return "shadow"
        interleaved = int(self.db.scalar(
            "SELECT COUNT(DISTINCT w.impression_id) FROM watch_observations w "
            "JOIN run_candidates r ON r.impression_id=w.impression_id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE f.mode='interleaving' AND w.ambiguous=0"
        ) or 0)
        interleaving_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(i.occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE f.mode='interleaving'"
        ) or 0)
        if interleaved < 200 or interleaving_days < 14:
            return "interleaving"
        metrics = MetricsService(self.db).summary(30)
        gate = metrics["promotion_gate"]
        return "mine" if gate["eligible"] else "interleaving"

    async def _collect(self, request: FeedRunRequest) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if request.manual_bvids:
            items = [self.videos.get(bvid) for bvid in request.manual_bvids]
            return [item for item in items if item], {"name": "manual", "fallback": False}
        provider_meta: dict[str, Any] = {"name": "cache", "fallback": True}
        candidates: list[dict[str, Any]] = []
        contract = self.db.fetch_one(
            "SELECT value_json FROM app_settings WHERE key='bili_contract_verified'"
        )
        contract_verified = bool(contract and json_loads(contract["value_json"], {}).get("verified_at"))
        if self.settings.experimental_bili_enabled and contract_verified:
            try:
                candidates = await self.bili.collect(pages=2, page_size=12, manual_probe=False)
                provider_meta = {"name": self.bili.name, "fallback": False, "circuit": self.bili.breaker.state()}
            except ProviderError as exc:
                provider_meta = {
                    "name": "fallback", "fallback": True, "reason": exc.kind,
                    "circuit": self.bili.breaker.state(),
                }
        elif self.settings.experimental_bili_enabled:
            provider_meta = {
                "name": "fallback",
                "fallback": True,
                "state": "probe_required",
                "reason": "contract_unverified",
            }
        if not candidates:
            try:
                candidates = await self.fixture.collect(pages=2, page_size=12)
                if candidates:
                    provider_meta.update(name="fixture")
            except (ProviderError, OSError, ValueError, json.JSONDecodeError):
                candidates = []
        manual_rows = self.db.fetch_all(
            "SELECT v.* FROM candidate_cache c JOIN videos v ON v.bvid=c.bvid "
            "WHERE c.source='manual' AND (c.expires_at IS NULL OR c.expires_at>?) "
            "ORDER BY c.fetched_at DESC LIMIT 24", (now_ms(),)
        )
        manual_candidates: list[dict[str, Any]] = []
        manual_seen: set[str] = set()
        for row in manual_rows:
            if row["bvid"] not in manual_seen:
                manual_candidates.append(self.videos.from_row(row))
                manual_seen.add(row["bvid"])
        if manual_candidates and provider_meta.get("fallback", True):
            candidates = (
                manual_candidates
                + [item for item in candidates if str(item.get("bvid")) not in manual_seen]
            )[:24]
            provider_meta["manual_injected"] = len(manual_candidates)
        if not candidates:
            rows = self.db.fetch_all(
                "SELECT v.*,c.official_position FROM candidate_cache c JOIN videos v ON v.bvid=c.bvid "
                "WHERE c.expires_at IS NULL OR c.expires_at>? ORDER BY c.fetched_at DESC LIMIT 100",
                (now_ms(),),
            )
            seen: set[str] = set()
            for row in rows:
                if row["bvid"] not in seen:
                    candidate = self.videos.from_row(row)
                    candidate["official_position"] = row.get("official_position", len(candidates))
                    candidates.append(candidate)
                    seen.add(row["bvid"])
                if len(candidates) >= 24:
                    break
        normalized: list[dict[str, Any]] = []
        for position, candidate in enumerate(candidates[:24]):
            candidate["official_position"] = position
            video = self.videos.upsert(candidate, str(candidate.get("source") or provider_meta["name"]))
            video["official_position"] = position
            normalized.append(video)
            self.db.execute(
                "INSERT INTO candidate_cache(id,bvid,source,official_position,fetched_at,expires_at,payload_json) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    new_id("cache"), video["bvid"], video["source"], position, now_ms(),
                    now_ms() + 7 * 86_400_000, json_dumps(video),
                ),
            )
        return normalized, provider_meta

    async def _enrich(self, bvid: str) -> None:
        try:
            detail = await self.bili.fetch_detail(bvid)
            self.videos.upsert(detail, "rcmd")
        except ProviderError:
            return

    async def create_run(self, request: FeedRunRequest) -> dict[str, Any]:
        candidates, provider_meta = await self._collect(request)
        mode = self._auto_mode() if request.mode == "auto" else request.mode
        seed = random.SystemRandom().randrange(1, 2**63)
        timestamp = now_ms()
        at = datetime.fromtimestamp(timestamp / 1000, SHANGHAI)
        preferences = self.preferences.list(active_only=True)
        temporary_ids = [item["id"] for item in preferences if item.get("consume_after_run")]
        # Interleaving must evaluate the same ranker that "mine" later runs,
        # so semantic matching applies to both, never to shadow observation.
        if mode in {"mine", "interleaving"}:
            await self._apply_semantic_matches(candidates, preferences)
        recommender = Recommender(self._posteriors())
        display_limit = min(request.limit, 12)
        scored_all = recommender.rank(candidates, preferences, seed=seed, at=at, limit=display_limit)
        score_by_bvid = {score.candidate["bvid"]: score for score in scored_all}
        filtered, filter_status = apply_hard_filters(candidates, preferences)
        if recommender.last_filter_status:
            filter_status = recommender.last_filter_status
        selected: list[tuple[dict[str, Any], str]] = []
        if mode == "shadow":
            selected = [(dict(item), "bili") for item in candidates[:display_limit]]
            filter_status = {**filter_status, "state": "shadow_observed_only"}
        elif mode == "mine":
            selected = [(score.candidate, "mine") for score in scored_all[:display_limit]]
        else:
            selected = team_draft_interleave(
                filtered,
                [score.candidate for score in scored_all],
                seed=seed,
                limit=display_limit,
            )
            mode = "interleaving"
        run_id = new_id("run")
        response_candidates: list[dict[str, Any]] = []
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO feed_runs(id,created_at,mode,seed,algorithm_version,provider,candidate_count,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    run_id, timestamp, mode, seed, self.settings.algorithm_version,
                    provider_meta.get("name", "fallback"), len(selected),
                    json_dumps({
                        "filter_status": filter_status,
                        "candidate_snapshot": [
                            {
                                "bvid": candidate.get("bvid"),
                                "official_position": candidate.get("official_position", index),
                                "source": candidate.get("source"),
                                "up_mid": candidate.get("up_mid"),
                                "up_name": candidate.get("up_name"),
                                "duration": candidate.get("duration"),
                                "tname": candidate.get("tname"),
                                "tags": candidate.get("tags", []),
                            }
                            for index, candidate in enumerate(candidates[:24])
                        ],
                        "applied_preferences": [
                            {
                                key: preference.get(key)
                                for key in (
                                    "id", "polarity", "scope_type", "scope_value", "condition",
                                    "exceptions", "weight", "confidence", "hard_filter",
                                )
                            }
                            for preference in preferences
                            if preference.get("active") and not preference.get("shadow")
                        ],
                    }),
                ),
            )
            for position, (candidate, owner) in enumerate(selected):
                impression_id = new_id("imp")
                official_position = int(candidate.get("official_position", position))
                score = score_by_bvid.get(candidate["bvid"])
                base_score = score.base_score if score else clamp(1 - official_position / max(1, len(candidates)))
                model_score = score.model_score if score else base_score
                final_score = score.final_score if score else base_score
                exploration = bool(score and score.exploration and owner == "mine")
                reason = score.reason if score and owner == "mine" else "B 站原始顺序"
                connection.execute(
                    "INSERT INTO run_candidates(impression_id,run_id,bvid,position,official_position,source,"
                    "ranker,base_score,model_score,final_score,exploration,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        impression_id, run_id, candidate["bvid"], position, official_position,
                        candidate.get("source", "unknown"), owner, base_score, model_score, final_score,
                        int(exploration), json_dumps({"reason": reason}),
                    ),
                )
                video = {
                    **{key: value for key, value in candidate.items() if not key.startswith("_")},
                    "url": f"https://www.bilibili.com/video/{candidate['bvid']}",
                }
                response_candidates.append(
                    {
                        "impression_id": impression_id, "position": position, "ranker": owner,
                        "score": final_score, "exploration": exploration, "reason": reason,
                        "official_position": official_position, "video": video,
                    }
                )
        self.preferences.consume_next_run(temporary_ids, run_id)
        provider_meta["filter_status"] = filter_status
        if provider_meta.get("name") == self.bili.name:
            for candidate in response_candidates:
                if not candidate["video"].get("tags"):
                    task = asyncio.create_task(self._enrich(candidate["video"]["bvid"]))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        return {
            "run_id": run_id, "mode": mode, "algorithm_version": self.settings.algorithm_version,
            "seed": seed, "random_seed": seed, "candidates": response_candidates, "provider": provider_meta,
        }

    def run_candidates(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db.fetch_all(
            "SELECT r.*,v.* FROM run_candidates r JOIN videos v ON v.bvid=r.bvid "
            "WHERE r.run_id=? ORDER BY r.position",
            (run_id,),
        )
        output = []
        for raw in rows:
            row = dict(raw)
            video = VideoRepository.from_row(row)
            video["url"] = f"https://www.bilibili.com/video/{row['bvid']}"
            output.append({
                "impression_id": row["impression_id"],
                "position": row["position"],
                "ranker": row["ranker"],
                "score": row["final_score"],
                "exploration": bool(row["exploration"]),
                "reason": json_loads(row.get("payload_json"), {}).get("reason", ""),
                "official_position": row["official_position"],
                "video": video,
            })
        return output


class EventService:
    def __init__(self, db: Database, preferences: PreferenceService, questions: Any | None = None):
        self.db, self.preferences = db, preferences
        self.questions = questions

    @staticmethod
    def _signal(event: ClientEvent) -> tuple[float, float] | None:
        if event.event_type == EventType.WATCH:
            watch = float(event.metadata.get("watch_seconds", event.metadata.get("progress", 0)))
            duration = float(event.metadata.get("duration", 0))
            return satisfaction_reward(watch, duration), float(event.metadata.get("signal_quality", 1.0))
        if event.event_type == EventType.LIKE:
            return 1.0, 3.0
        if event.event_type == EventType.DISLIKE:
            return 0.0, 3.0
        if event.event_type == EventType.LESS:
            return 0.0, 0.3
        return None

    def _update_posteriors(
        self, connection: Any, video: Mapping[str, Any], reward: float, weight: float, occurred_at: int
    ) -> None:
        at = datetime.fromtimestamp(occurred_at / 1000, SHANGHAI)
        for key, alpha_delta, beta_delta in posterior_updates(video, reward, weight, at):
            connection.execute(
                "INSERT INTO feature_posteriors(feature_key,alpha,beta,evidence_count,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(feature_key) DO UPDATE SET "
                "alpha=feature_posteriors.alpha+excluded.alpha-1, "
                "beta=feature_posteriors.beta+excluded.beta-1, "
                "evidence_count=feature_posteriors.evidence_count+excluded.evidence_count, "
                "updated_at=excluded.updated_at",
                (key, 1 + alpha_delta, 1 + beta_delta, weight, occurred_at),
            )

    def rebuild_posteriors(self) -> int:
        """Rebuild the feature projection solely from immutable interaction/watch facts."""
        rebuilt = 0
        with self.db.transaction() as connection:
            connection.execute("DELETE FROM feature_posteriors")
            interactions = connection.execute(
                "SELECT e.event_type,e.occurred_at,e.metadata_json,v.* "
                "FROM interaction_events e "
                "JOIN run_candidates r ON r.impression_id=e.impression_id "
                "JOIN videos v ON v.bvid=r.bvid "
                "WHERE e.event_type IN "
                "('LIKE','DISLIKE','LESS','WATCH','WEAK_NEGATIVE_SETTLED','WEAK_CLICK_SETTLED') "
                "ORDER BY e.occurred_at,e.id"
            ).fetchall()
            for raw in interactions:
                row = dict(raw)
                metadata = json_loads(row.get("metadata_json"), {})
                event_type = row["event_type"]
                if event_type == "LIKE":
                    reward, weight = 1.0, 3.0
                elif event_type == "DISLIKE":
                    reward, weight = 0.0, 3.0
                elif event_type == "LESS":
                    reward, weight = 0.0, 0.3
                elif event_type == "WATCH":
                    watch = float(metadata.get("watch_seconds", metadata.get("progress", 0)))
                    duration = float(metadata.get("duration", row.get("duration", 0)))
                    reward = satisfaction_reward(watch, duration)
                    weight = float(metadata.get("signal_quality", 1.0))
                else:
                    reward = float(metadata.get("reward", 0))
                    weight = float(metadata.get("weight", 0.1))
                self._update_posteriors(
                    connection,
                    VideoRepository.from_row(row),
                    reward,
                    weight,
                    int(row["occurred_at"]),
                )
                rebuilt += 1
            history = connection.execute(
                "SELECT w.*,v.* FROM watch_observations w "
                "JOIN run_candidates r ON r.impression_id=w.impression_id "
                "JOIN videos v ON v.bvid=r.bvid "
                "WHERE w.ambiguous=0 AND w.impression_id IS NOT NULL "
                "AND w.source_observation_id LIKE 'history:%' "
                "ORDER BY w.observed_at,w.id"
            ).fetchall()
            for raw in history:
                row = dict(raw)
                self._update_posteriors(
                    connection,
                    VideoRepository.from_row(row),
                    float(row["reward"]),
                    float(row["attribution_confidence"]) * 0.5,
                    int(row["observed_at"]),
                )
                rebuilt += 1
        return rebuilt

    async def ingest(self, events: Sequence[ClientEvent]) -> EventBatchResponse:
        accepted = duplicates = 0
        errors: list[EventError] = []
        for event in events:
            signal: tuple[float, float] | None = None
            video: dict[str, Any] | None = None
            try:
                with self.db.transaction() as connection:
                    exists = connection.execute(
                        "SELECT 1 FROM impressions WHERE event_id=? UNION ALL "
                        "SELECT 1 FROM interaction_events WHERE id=? LIMIT 1",
                        (event.event_id, event.event_id),
                    ).fetchone()
                    if exists:
                        duplicates += 1
                        continue
                    row = connection.execute(
                        "SELECT r.*,v.* FROM run_candidates r JOIN videos v ON v.bvid=r.bvid "
                        "WHERE r.impression_id=?",
                        (event.impression_id,),
                    ).fetchone()
                    if not row:
                        raise ValueError("unknown impression_id")
                    row = dict(row)
                    video = VideoRepository.from_row(row)
                    video["bvid"] = row["bvid"]
                    occurred_at = min(event.client_ts, now_ms() + 5 * 60_000)
                    if event.event_type in {EventType.IMPRESSION, EventType.SERIOUS_IMPRESSION}:
                        minimum = 2000 if event.event_type == EventType.SERIOUS_IMPRESSION else 1000
                        visible_ms = int(
                            event.metadata.get("visible_ms", event.metadata.get("viewport_ms", minimum))
                        )
                        if visible_ms < minimum:
                            raise ValueError(f"qualified exposure requires {minimum}ms")
                        existing_impression = connection.execute(
                            "SELECT * FROM impressions WHERE id=?", (event.impression_id,)
                        ).fetchone()
                        if existing_impression:
                            if event.event_type == EventType.SERIOUS_IMPRESSION and not existing_impression["serious"]:
                                # The qualified impression is a projection upgraded by the immutable
                                # SERIOUS_IMPRESSION interaction event.
                                connection.execute(
                                    "INSERT INTO interaction_events(id,impression_id,event_type,occurred_at,metadata_json) "
                                    "VALUES(?,?,?,?,?)",
                                    (event.event_id, event.impression_id, event.event_type.value, occurred_at, json_dumps(event.metadata)),
                                )
                                connection.execute(
                                    "UPDATE impressions SET serious=1, visible_ms=MAX(visible_ms,?) WHERE id=?",
                                    (visible_ms, event.impression_id),
                                )
                            else:
                                duplicates += 1
                                continue
                        else:
                            connection.execute(
                                "INSERT INTO impressions(id,event_id,run_id,bvid,visible_ms,serious,occurred_at) "
                                "VALUES(?,?,?,?,?,?,?)",
                                (
                                    event.impression_id, event.event_id, row["run_id"], row["bvid"],
                                    visible_ms, int(visible_ms >= 2000), occurred_at,
                                ),
                            )
                    else:
                        connection.execute(
                            "INSERT INTO interaction_events(id,impression_id,event_type,occurred_at,metadata_json) "
                            "VALUES(?,?,?,?,?)",
                            (event.event_id, event.impression_id, event.event_type.value, occurred_at, json_dumps(event.metadata)),
                        )
                        if event.event_type == EventType.CLICK:
                            for index, delay in enumerate((5 * 60_000, 30 * 60_000, 2 * 3_600_000, 24 * 3_600_000)):
                                connection.execute(
                                    "INSERT OR IGNORE INTO pending_history_checks(id,impression_id,due_at,attempt_index) "
                                    "VALUES(?,?,?,?)",
                                    (new_id("histcheck"), event.impression_id, occurred_at + delay, index),
                                )
                        if event.event_type == EventType.DISLIKE:
                            connection.execute(
                                "INSERT INTO outbound_actions(id,action_type,payload_json,status,created_at) "
                                "VALUES(?, 'BILIBILI_DISLIKE', ?, 'disabled', ?)",
                                (new_id("outbound"), json_dumps({"bvid": row["bvid"], "impression_id": event.impression_id}), occurred_at),
                            )
                        if event.event_type == EventType.WATCH:
                            watch = int(event.metadata.get("watch_seconds", event.metadata.get("progress", 0)))
                            duration = int(event.metadata.get("duration", video.get("duration", 0)))
                            reward = satisfaction_reward(watch, duration)
                            connection.execute(
                                "INSERT INTO watch_observations(id,source_observation_id,impression_id,bvid,cid,"
                                "progress,duration,reward,attribution_confidence,ambiguous,observed_at,raw_json) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    new_id("watch"), event.event_id, event.impression_id, row["bvid"],
                                    video.get("cid"), watch, duration, reward,
                                    float(event.metadata.get("attribution_confidence", 1)), 0, occurred_at,
                                    json_dumps(event.metadata),
                                ),
                            )
                        signal = self._signal(event)
                    if signal:
                        self._update_posteriors(connection, video, signal[0], signal[1], occurred_at)
                        evidence_added = False
                        preference_rows = connection.execute(
                            "SELECT * FROM preferences_current WHERE active=1"
                        ).fetchall()
                        for preference_row in preference_rows:
                            preference = dict(preference_row)
                            preference["exceptions"] = json_loads(
                                preference.get("exceptions_json"), []
                            )
                            match = preference_matches(preference, video)
                            if match and self.preferences.add_evidence_in_transaction(
                                connection,
                                preference["id"],
                                reward=signal[0],
                                match_strength=match,
                                signal_quality=signal[1],
                                evidence_id=event.event_id,
                            ):
                                evidence_added = True
                        if evidence_added:
                            self.preferences._rebuild_in_transaction(connection)
                accepted += 1
                if signal and video:
                    if (
                        self.questions
                        and event.event_type == EventType.WATCH
                        and signal[0] >= 0.6
                    ):
                        try:
                            await self.questions.detect_and_queue(event.impression_id)
                        except Exception:
                            # Question generation is best-effort and must not make an
                            # already committed behavior event appear retryable.
                            pass
            except Exception as exc:
                errors.append(EventError(event_id=event.event_id, error=str(exc)[:200]))
        return EventBatchResponse(accepted=accepted, duplicates=duplicates, errors=errors)


class HistorySyncService:
    def __init__(
        self,
        db: Database,
        bili: BiliReadProvider,
        events: EventService,
        preferences: PreferenceService,
        questions: Any | None,
        *,
        enabled: bool,
    ):
        self.db, self.bili, self.events = db, bili, events
        self.preferences, self.questions, self.enabled = preferences, questions, enabled

    async def poll_due(self) -> dict[str, int]:
        due = self.db.fetch_all(
            "SELECT * FROM pending_history_checks WHERE status='pending' AND due_at<=? "
            "ORDER BY due_at LIMIT 100", (now_ms(),)
        )
        if not due:
            return {"due": len(due), "observations": 0}
        if not self.enabled:
            self.db.executemany(
                "UPDATE pending_history_checks SET status='completed',completed_at=? WHERE id=?",
                [(now_ms(), row["id"]) for row in due],
            )
            return {"due": len(due), "observations": 0}
        try:
            history = await self.bili.fetch_history(30)
        except ProviderError:
            retry_at = now_ms() + 15 * 60_000
            with self.db.transaction() as connection:
                connection.executemany(
                    "UPDATE pending_history_checks SET due_at=? WHERE id=?",
                    [(retry_at, row["id"]) for row in due if row["attempt_index"] < 3],
                )
                connection.executemany(
                    "UPDATE pending_history_checks SET status='completed',completed_at=? WHERE id=?",
                    [(now_ms(), row["id"]) for row in due if row["attempt_index"] == 3],
                )
            return {"due": len(due), "observations": 0}
        clicks = self.db.fetch_all(
            "SELECT e.impression_id,e.occurred_at AS clicked_at,r.bvid,v.cid FROM interaction_events e "
            "JOIN run_candidates r ON r.impression_id=e.impression_id JOIN videos v ON v.bvid=r.bvid "
            "WHERE e.event_type='CLICK' AND e.occurred_at>=? ORDER BY e.occurred_at DESC",
            (now_ms() - 26 * 3_600_000,),
        )
        relevant_bvids = {str(row["bvid"]) for row in clicks}
        attributions = attribute_history(
            [item for item in history if str(item.get("bvid")) in relevant_bvids], clicks
        )
        inserted = 0
        signals: list[tuple[str, dict[str, Any], float, float, str]] = []
        with self.db.transaction() as connection:
            preference_rows = [
                dict(row) for row in connection.execute(
                    "SELECT * FROM preferences_current WHERE active=1"
                ).fetchall()
            ]
            for preference in preference_rows:
                preference["exceptions"] = json_loads(preference.get("exceptions_json"), [])
            evidence_added = False
            for attribution in attributions:
                item = attribution.history_item
                duration = max(0, int(item.get("duration") or 0))
                raw_progress = int(item.get("progress") or 0)
                progress = duration if raw_progress == -1 else max(0, raw_progress)
                reward = satisfaction_reward(progress, duration)
                source_id = str(
                    item.get("source_id")
                    or f"history:{item.get('bvid')}:{item.get('cid')}:{item.get('viewed_at')}"
                )
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO watch_observations(id,source_observation_id,impression_id,bvid,cid,"
                    "progress,duration,reward,attribution_confidence,ambiguous,observed_at,raw_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        new_id("watch"), source_id, attribution.impression_id, item["bvid"], item.get("cid"),
                        raw_progress, duration, reward, attribution.confidence, int(attribution.ambiguous),
                        int(item.get("viewed_at") or now_ms()), json_dumps(item.get("raw", {})),
                    ),
                )
                if cursor.rowcount <= 0:
                    continue
                inserted += 1
                if attribution.impression_id and not attribution.ambiguous:
                    video_row = connection.execute(
                        "SELECT v.* FROM run_candidates r JOIN videos v ON v.bvid=r.bvid "
                        "WHERE r.impression_id=?", (attribution.impression_id,)
                    ).fetchone()
                    if video_row:
                        video = VideoRepository.from_row(dict(video_row))
                        quality = attribution.confidence * 0.5
                        self.events._update_posteriors(
                            connection, video, reward, quality, int(item.get("viewed_at") or now_ms())
                        )
                        for preference in preference_rows:
                            match = preference_matches(preference, video)
                            if match and self.preferences.add_evidence_in_transaction(
                                connection,
                                preference["id"],
                                reward=reward,
                                match_strength=match,
                                signal_quality=quality,
                                evidence_id=source_id,
                            ):
                                evidence_added = True
                        signals.append((attribution.impression_id, video, reward, quality, source_id))
            if evidence_added:
                self.preferences._rebuild_in_transaction(connection)
            connection.executemany(
                "UPDATE pending_history_checks SET status='completed',completed_at=? WHERE id=?",
                [(now_ms(), row["id"]) for row in due],
            )
        for impression_id, video, reward, quality, source_id in signals:
            if self.questions and reward >= 0.6:
                try:
                    await self.questions.detect_and_queue(impression_id)
                except Exception:
                    pass
        return {"due": len(due), "observations": inserted}


class FeedbackSettlementService:
    """Settles delayed weak evidence only after its attribution window closes."""

    def __init__(self, db: Database, events: EventService, preferences: PreferenceService):
        self.db, self.events, self.preferences = db, events, preferences

    def settle_due(self) -> dict[str, int]:
        cutoff = now_ms() - 24 * 3_600_000
        no_click = self.db.fetch_all(
            "SELECT i.id AS impression_id,i.occurred_at,v.* FROM impressions i "
            "JOIN videos v ON v.bvid=i.bvid WHERE i.weak_negative_applied=0 AND i.occurred_at<=? "
            "AND NOT EXISTS(SELECT 1 FROM interaction_events e WHERE e.impression_id=i.id "
            "AND e.event_type='CLICK') LIMIT 500", (cutoff,)
        )
        no_watch = self.db.fetch_all(
            "SELECT i.id AS impression_id,i.occurred_at,v.* FROM impressions i "
            "JOIN videos v ON v.bvid=i.bvid JOIN pending_history_checks h ON h.impression_id=i.id "
            "AND h.attempt_index=3 AND h.status='completed' WHERE i.weak_click_applied=0 "
            "AND EXISTS(SELECT 1 FROM interaction_events e WHERE e.impression_id=i.id AND e.event_type='CLICK') "
            "AND NOT EXISTS(SELECT 1 FROM watch_observations w WHERE w.impression_id=i.id AND w.ambiguous=0) "
            "LIMIT 500"
        )
        settled = {"weak_negative": 0, "weak_click": 0}
        with self.db.transaction() as connection:
            preference_rows = [dict(row) for row in connection.execute(
                "SELECT * FROM preferences_current WHERE active=1"
            ).fetchall()]
            for preference in preference_rows:
                preference["exceptions"] = json_loads(preference.get("exceptions_json"), [])
            evidence_added = False
            for kind, rows, reward, weight, column in (
                ("weak_negative", no_click, 0.0, 0.1, "weak_negative_applied"),
                ("weak_click", no_watch, 0.6, 0.1, "weak_click_applied"),
            ):
                for row in rows:
                    claimed = connection.execute(
                        f"UPDATE impressions SET {column}=1 WHERE id=? AND {column}=0",
                        (row["impression_id"],),
                    )
                    if claimed.rowcount <= 0:
                        continue
                    video = VideoRepository.from_row(row)
                    occurred_at = now_ms()
                    evidence_id = f"settle:{kind}:{row['impression_id']}"
                    connection.execute(
                        "INSERT INTO interaction_events"
                        "(id,impression_id,event_type,occurred_at,metadata_json) VALUES(?,?,?,?,?)",
                        (
                            evidence_id,
                            row["impression_id"],
                            "WEAK_NEGATIVE_SETTLED" if kind == "weak_negative" else "WEAK_CLICK_SETTLED",
                            occurred_at,
                            json_dumps({"reward": reward, "weight": weight}),
                        ),
                    )
                    self.events._update_posteriors(connection, video, reward, weight, occurred_at)
                    for preference in preference_rows:
                        match = preference_matches(preference, video)
                        if match and self.preferences.add_evidence_in_transaction(
                            connection,
                            preference["id"],
                            reward=reward,
                            match_strength=match,
                            signal_quality=weight,
                            evidence_id=evidence_id,
                        ):
                            evidence_added = True
                    settled[kind] += 1
            if evidence_added:
                self.preferences._rebuild_in_transaction(connection)
        return settled


class InstructionService:
    def __init__(
        self, db: Database, preferences: PreferenceService, deepseek: DeepSeekAdapter | None
    ):
        self.db, self.preferences, self.deepseek = db, preferences, deepseek
        self.fallback = DeterministicLLM()

    async def parse(self, text: str, default_lifecycle: str = "persistent") -> dict[str, Any]:
        parsed = await parse_with_fallback(
            text,
            deepseek=self.deepseek,
            fallback=self.fallback,
            default_lifecycle=default_lifecycle,
        )
        instruction_id, timestamp = new_id("instruction"), now_ms()
        status = (
            "awaiting_clarification"
            if parsed.parse_confidence < 0.7
            else "awaiting_confirmation"
            if parsed.needs_confirmation
            else "applied"
        )
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO instruction_drafts(id,text,lifecycle,parse_confidence,needs_confirmation,clarification,"
                "actions_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    instruction_id, text, parsed.lifecycle, parsed.parse_confidence,
                    int(parsed.needs_confirmation), parsed.clarification,
                    json_dumps([action.model_dump() for action in parsed.actions]), status, timestamp, timestamp,
                ),
            )
            if not parsed.needs_confirmation:
                ids = self.preferences.create_from_actions_in_transaction(
                    connection,
                    parsed.actions,
                    lifecycle=parsed.lifecycle,
                    source="confirmed",
                    evidence_id=instruction_id,
                )
                connection.executemany(
                    "INSERT INTO instruction_preferences(instruction_id,preference_id) VALUES(?,?)",
                    [(instruction_id, pref_id) for pref_id in ids],
                )
        return {
            "instruction_id": instruction_id, "text": text, "lifecycle": parsed.lifecycle,
            "parse_confidence": parsed.parse_confidence, "needs_confirmation": parsed.needs_confirmation,
            "clarification": parsed.clarification, "parser": parsed.parser,
            "actions": [action.model_dump() for action in parsed.actions], "status": status,
        }

    def confirm(
        self, instruction_id: str, confirmed: bool, actions: Sequence[InstructionAction] | None
    ) -> dict[str, Any]:
        draft = self.db.fetch_one("SELECT * FROM instruction_drafts WHERE id=?", (instruction_id,))
        if not draft:
            raise KeyError(instruction_id)
        if draft["status"] == "awaiting_clarification":
            raise ValueError("低置信解析必须用澄清后的单句重新解析")
        if draft["status"] == "applied":
            return {"instruction_id": instruction_id, "status": "applied", "preference_ids": [
                row["preference_id"] for row in self.db.fetch_all(
                    "SELECT preference_id FROM instruction_preferences WHERE instruction_id=?", (instruction_id,)
                )
            ]}
        if not confirmed:
            self.db.execute(
                "UPDATE instruction_drafts SET status='cancelled',updated_at=? WHERE id=?",
                (now_ms(), instruction_id),
            )
            return {"instruction_id": instruction_id, "status": "cancelled", "preference_ids": []}
        selected = list(actions) if actions is not None else [
            InstructionAction.model_validate(action) for action in json_loads(draft["actions_json"], [])
        ]
        with self.db.transaction() as connection:
            latest = connection.execute(
                "SELECT status FROM instruction_drafts WHERE id=?", (instruction_id,)
            ).fetchone()
            if not latest or latest["status"] != "awaiting_confirmation":
                raise ValueError("instruction state changed; parse again")
            ids = self.preferences.create_from_actions_in_transaction(
                connection,
                selected,
                lifecycle=draft["lifecycle"],
                source="confirmed",
                evidence_id=instruction_id,
            )
            connection.executemany(
                "INSERT INTO instruction_preferences(instruction_id,preference_id) VALUES(?,?)",
                [(instruction_id, pref_id) for pref_id in ids],
            )
            connection.execute(
                "UPDATE instruction_drafts SET status='applied',updated_at=? WHERE id=?",
                (now_ms(), instruction_id),
            )
        return {"instruction_id": instruction_id, "status": "applied", "preference_ids": ids}

    def undo(self, instruction_id: str) -> dict[str, Any]:
        rows = self.db.fetch_all(
            "SELECT preference_id FROM instruction_preferences WHERE instruction_id=?", (instruction_id,)
        )
        if not rows:
            raise KeyError(instruction_id)
        for row in rows:
            self.preferences.append_event(
                row["preference_id"], "REVERTED", {"restore_state": None, "instruction_id": instruction_id},
                source="undo",
            )
        self.db.execute(
            "UPDATE instruction_drafts SET status='undone',updated_at=? WHERE id=?",
            (now_ms(), instruction_id),
        )
        return {"instruction_id": instruction_id, "status": "undone"}


class QuestionService:
    def __init__(
        self,
        db: Database,
        preferences: PreferenceService,
        kimi: KimiAdapter | None = None,
        deepseek: DeepSeekAdapter | None = None,
    ):
        self.db, self.preferences, self.kimi, self.deepseek = db, preferences, kimi, deepseek
        self.fallback = DeterministicLLM()

    def rebuild_states(self) -> int:
        """Rebuild mutable question status from the append-only question event log."""
        rebuilt = 0
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE questions SET status='pending',answer_json=NULL,extracted_json='[]',"
                "asked_at=NULL,answered_at=NULL,ignored_count=0,cooldown_until=NULL"
            )
            events = connection.execute(
                "SELECT * FROM question_events ORDER BY occurred_at,id"
            ).fetchall()
            ignored_counts: dict[str, int] = {}
            for raw in events:
                event = dict(raw)
                question_id = str(event["question_id"])
                payload = json_loads(event.get("payload_json"), {})
                if event["event_type"] == "ASKED":
                    connection.execute(
                        "UPDATE questions SET status='asked',asked_at=? WHERE id=?",
                        (event["occurred_at"], question_id),
                    )
                elif event["event_type"] == "ANSWERED":
                    connection.execute(
                        "UPDATE questions SET status='answered',answer_json=?,extracted_json=?,"
                        "answered_at=? WHERE id=?",
                        (
                            json_dumps({
                                "answer": payload.get("answer", ""),
                                "option_id": payload.get("option_id"),
                            }),
                            json_dumps(payload.get("preference_ids", [])),
                            event["occurred_at"],
                            question_id,
                        ),
                    )
                elif event["event_type"] == "IGNORED":
                    count = ignored_counts.get(question_id, 0) + 1
                    ignored_counts[question_id] = count
                    cooldown = (
                        int(event["occurred_at"]) + 7 * 86_400_000 if count >= 2 else None
                    )
                    connection.execute(
                        "UPDATE questions SET status='ignored',ignored_count=?,cooldown_until=? "
                        "WHERE id=?",
                        (count, cooldown, question_id),
                    )
                rebuilt += 1
        return rebuilt

    def queue_conflicted_preferences(self) -> int:
        timestamp = now_ms()
        queued = 0
        rows = self.db.fetch_all(
            "SELECT * FROM preferences_current WHERE active=1 AND evidence_count>=3 AND confidence<0.35"
        )
        for preference in rows:
            scope_key = f"preference-review:{preference['id']}"
            if self.db.scalar(
                "SELECT 1 FROM questions WHERE scope_key=? AND created_at>=? LIMIT 1",
                (scope_key, timestamp - 30 * 86_400_000),
            ):
                continue
            question_id = new_id("question")
            self.db.execute(
                "INSERT INTO questions(id,scope_key,trigger_json,question,options_json,status,created_at) "
                "VALUES(?,?,?,?,?,'pending',?)",
                (
                    question_id,
                    scope_key,
                    json_dumps({"type": "preference_conflict", "preference_id": preference["id"]}),
                    f"最近的选择似乎和“{preference['scope_value']}”这条偏好不太一致，要怎么处理？",
                    json_dumps([
                        {"id": "retain", "label": "继续保留"},
                        {"id": "temporary", "label": "改成仅下一轮"},
                        {"id": "deactivate", "label": "停用这条偏好"},
                    ]),
                    timestamp,
                ),
            )
            queued += 1
        return queued

    async def detect_and_queue(self, impression_id: str) -> dict[str, Any] | None:
        clicked_row = self.db.fetch_one(
            "SELECT i.occurred_at,r.run_id,r.bvid,v.*,"
            "(SELECT MIN(e.occurred_at) FROM interaction_events e "
            " WHERE e.impression_id=i.id AND e.event_type='CLICK') AS clicked_at "
            "FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id JOIN videos v ON v.bvid=r.bvid "
            "WHERE i.id=? AND EXISTS(SELECT 1 FROM interaction_events e WHERE e.impression_id=i.id "
            "AND e.event_type='CLICK')",
            (impression_id,),
        )
        if not clicked_row:
            return None
        latest_reward = float(self.db.scalar(
            "SELECT reward FROM watch_observations WHERE impression_id=? AND ambiguous=0 "
            "ORDER BY (source_observation_id LIKE 'history:%') DESC,observed_at DESC,id DESC LIMIT 1",
            (impression_id,)
        ) or 0)
        if latest_reward < 0.6:
            return None
        clicked = VideoRepository.from_row(clicked_row)
        recent_rows = self.db.fetch_all(
            "SELECT i.id AS impression_id,i.occurred_at,r.bvid,v.* FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id JOIN videos v ON v.bvid=r.bvid "
            "WHERE i.serious=1 AND i.occurred_at<=? ORDER BY i.occurred_at DESC LIMIT 12",
            (clicked_row["clicked_at"],),
        )
        skipped: list[dict[str, Any]] = []
        for row in recent_rows:
            if row["impression_id"] == impression_id:
                continue
            was_clicked = self.db.scalar(
                "SELECT 1 FROM interaction_events WHERE impression_id=? AND event_type='CLICK' LIMIT 1",
                (row["impression_id"],),
            )
            video = VideoRepository.from_row(row)
            if not was_clicked and candidate_similarity(clicked, video) >= 0.4:
                video["impression_id"] = row["impression_id"]
                skipped.append(video)
        if len(skipped) < 3:
            return None
        active = [
            preference for preference in self.preferences.list(active_only=True)
            if float(preference.get("confidence", 0)) >= 0.75
        ]
        run_metadata = self.db.scalar(
            "SELECT metadata_json FROM feed_runs WHERE id=?", (clicked_row["run_id"],)
        )
        snapshot_preferences = json_loads(run_metadata, {}).get("applied_preferences", [])
        active.extend(
            preference for preference in snapshot_preferences
            if float(preference.get("confidence", 0)) >= 0.75
            and all(existing.get("id") != preference.get("id") for existing in active)
        )
        if any(
            preference.get("polarity") == "positive" and preference_matches(preference, clicked)
            for preference in active
        ):
            return None
        if any(
            preference.get("polarity") == "negative"
            and sum(bool(preference_matches(preference, item)) for item in skipped) >= 3
            for preference in active
        ):
            return None
        clicked_tags = {str(tag).casefold(): str(tag) for tag in clicked.get("tags", [])}
        tag_counts: dict[str, int] = {}
        for item in skipped:
            for tag in item.get("tags", []):
                normalized = str(tag).casefold()
                if normalized in clicked_tags:
                    tag_counts[normalized] = tag_counts.get(normalized, 0) + 1
        shared_tag = max(tag_counts, key=tag_counts.get) if tag_counts else None
        scope_key = (
            f"tag:{shared_tag}" if shared_tag else f"tname:{str(clicked.get('tname') or 'similar').casefold()}"
        )
        timestamp = now_ms()
        duplicate = self.db.scalar(
            "SELECT 1 FROM questions WHERE scope_key=? AND created_at>=? LIMIT 1",
            (scope_key, timestamp - 30 * 86_400_000),
        )
        if duplicate:
            return None
        recent_outcomes = self.db.fetch_all(
            "SELECT event_type,occurred_at FROM question_events WHERE event_type IN ('ANSWERED','IGNORED') "
            "ORDER BY occurred_at DESC LIMIT 2"
        )
        if (
            len(recent_outcomes) == 2
            and all(row["event_type"] == "IGNORED" for row in recent_outcomes)
            and timestamp - recent_outcomes[0]["occurred_at"] < 7 * 86_400_000
        ):
            return None
        skipped_ups = {item.get("up_name") for item in skipped}
        differences = []
        if clicked.get("up_name") not in skipped_ups:
            differences.append("UP 主不同")
        if clicked.get("duration") and skipped:
            average = sum(item.get("duration", 0) for item in skipped) / len(skipped)
            if abs(clicked["duration"] - average) >= 300:
                differences.append("视频时长明显不同")
        if self.deepseek and self.deepseek.enabled:
            try:
                public_fields = ("title", "up_name", "duration", "tname", "tags")
                extracted = await self.deepseek.complete_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                "比较一次视频选择：用户认真跳过至少3条相似视频后满意观看了另一条。"
                                "只提取候选元数据能直接支持的可解释差异，不猜测人格或身份。"
                                "只返回JSON {differences:[string]}，最多3项。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": json_dumps(
                                {
                                    "clicked": {key: clicked.get(key) for key in public_fields},
                                    "skipped": [
                                        {key: item.get(key) for key in public_fields}
                                        for item in skipped[:12]
                                    ],
                                }
                            ),
                        },
                    ],
                    max_tokens=240,
                )
                cloud_differences = [
                    str(item).strip()[:80]
                    for item in extracted.get("differences", [])[:3]
                    if isinstance(item, str) and item.strip()
                ]
                if cloud_differences:
                    differences = cloud_differences
            except (LLMError, TypeError):
                pass
        if not differences:
            return None
        generated = self.fallback.question(
            "、".join(differences) or "同主题下选择不同", clicked["title"], len(skipped)
        )
        if self.kimi and self.kimi.enabled:
            try:
                cloud = await self.kimi.complete_json(
                    [
                        {"role": "system", "content": "把给定的固定原因写成自然、中性、不评判用户的一个中文问题。只返回JSON {question}，不要新增或改写原因。"},
                        {"role": "user", "content": json_dumps({"clicked": clicked["title"], "skipped_count": len(skipped), "differences": differences})},
                    ],
                    max_tokens=300,
                )
                if isinstance(cloud.get("question"), str) and cloud["question"].strip():
                    generated["question"] = cloud["question"].strip()[:240]
            except LLMError:
                pass
        question_id = new_id("question")
        trigger = {
            "clicked_impression_id": impression_id, "clicked_bvid": clicked["bvid"],
            "clicked_up": clicked.get("up_name"), "clicked_title": clicked["title"],
            "skipped_impression_ids": [item["impression_id"] for item in skipped],
            "reward": latest_reward, "differences": differences,
        }
        self.db.execute(
            "INSERT INTO questions(id,scope_key,trigger_json,question,options_json,status,created_at) "
            "VALUES(?,?,?,?,?,'pending',?)",
            (question_id, scope_key, json_dumps(trigger), generated["question"], json_dumps(generated["options"]), timestamp),
        )
        return {"id": question_id, "scope_key": scope_key, "question": generated["question"]}

    def next(self) -> dict[str, Any] | None:
        self.queue_conflicted_preferences()
        timestamp = now_ms()
        row = self.db.fetch_one(
            "SELECT * FROM questions WHERE status IN ('pending','asked') "
            "AND (cooldown_until IS NULL OR cooldown_until<=?) ORDER BY "
            "CASE status WHEN 'asked' THEN 0 ELSE 1 END, created_at LIMIT 1",
            (timestamp,),
        )
        if not row:
            return None
        if row["status"] == "pending":
            last = self.db.scalar("SELECT MAX(asked_at) FROM questions WHERE asked_at IS NOT NULL")
            today = self.db.scalar(
                "SELECT COUNT(*) FROM questions WHERE asked_at>=?",
                (int(datetime.now(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000),),
            )
            if (last and timestamp - int(last) < 4 * 3_600_000) or int(today or 0) >= 1:
                return None
            with self.db.transaction() as connection:
                connection.execute(
                    "UPDATE questions SET status='asked',asked_at=? WHERE id=?",
                    (timestamp, row["id"]),
                )
                connection.execute(
                    "INSERT INTO question_events"
                    "(id,question_id,event_type,occurred_at,payload_json) VALUES(?,?,?,?, '{}')",
                    (new_id("qe"), row["id"], "ASKED", timestamp),
                )
        return {
            "id": row["id"], "question": row["question"],
            "options": json_loads(row["options_json"], []), "scope_key": row["scope_key"],
        }

    async def answer(
        self, question_id: str, answer: str, option_id: str | None
    ) -> dict[str, Any]:
        row = self.db.fetch_one("SELECT * FROM questions WHERE id=?", (question_id,))
        if not row:
            raise KeyError(question_id)
        if row["status"] == "answered":
            return {
                "question_id": question_id,
                "status": "answered",
                "preference_ids": json_loads(row.get("extracted_json"), []),
            }
        if row["status"] not in {"pending", "asked"}:
            raise ValueError("question is no longer answerable")
        actions: list[InstructionAction] = []
        preference_event: tuple[str, str, dict[str, Any]] | None = None
        trigger = json_loads(row["trigger_json"], {})
        if trigger.get("type") == "preference_conflict":
            preference_id = str(trigger["preference_id"])
            if option_id == "deactivate":
                preference_event = (
                    preference_id, "DEACTIVATED", {"question_id": question_id}
                )
            elif option_id == "temporary":
                preference_event = (
                    preference_id,
                    "CONFIRMED",
                    {
                        "lifecycle": "next_run", "consume_after_run": 1,
                        "alpha": 6.0, "beta": 2.0, "evidence_count": 0.0,
                        "question_id": question_id,
                    },
                )
            else:
                preference_event = (
                    preference_id,
                    "CONFIRMED",
                    {
                        "alpha": 6.0, "beta": 2.0, "evidence_count": 0.0,
                        "question_id": question_id,
                    },
                )
            actions = []
        elif option_id == "effort":
            actions = [InstructionAction(polarity="negative", scope_type="semantic", scope_value="太肝", condition="投入度高或长篇连载", weight=0.8)]
        elif option_id == "up_style" and trigger.get("clicked_up"):
            actions = [InstructionAction(polarity="positive", scope_type="up", scope_value=str(trigger["clicked_up"]), weight=0.8)]
        elif option_id == "packaging":
            actions = [InstructionAction(
                polarity="positive",
                scope_type="semantic",
                scope_value="标题或封面更吸引",
                condition="标题或封面表达清晰、能快速说明看点",
                weight=0.6,
            )]
        elif answer:
            if self.deepseek and self.deepseek.enabled:
                try:
                    payload = await self.deepseek.complete_json(
                        [
                            {
                                "role": "system",
                                "content": (
                                    "把用户对一次推荐差异问题的回答拆成最多3个偏好动作。"
                                    "只返回JSON {actions:[{polarity,scope_type,scope_value,condition,"
                                    "exceptions,weight,hard_filter}]}。polarity 只能是 positive 或 "
                                    "negative；scope_type 只能是 tag、up、tname、duration、semantic "
                                    "之一，拿不准就用 semantic；condition 与 exceptions 没有内容时分别"
                                    "用空字符串和空数组，不要输出 null。不要补充用户未表达的偏好。"
                                ),
                            },
                            {
                                "role": "user",
                                "content": json_dumps(
                                    {
                                        "answer": answer,
                                        "known_differences": trigger.get("differences", []),
                                        "clicked_title": trigger.get("clicked_title"),
                                    }
                                ),
                            },
                        ],
                        max_tokens=420,
                    )
                    actions = [
                        InstructionAction.model_validate(item)
                        for item in payload.get("actions", [])[:3]
                    ]
                except (LLMError, ValueError, TypeError):
                    actions = []
            if not actions:
                actions = self.fallback.parse_instruction(answer).actions
        timestamp = now_ms()
        with self.db.transaction() as connection:
            if preference_event:
                preference_id, event_type, event_payload = preference_event
                self.preferences._append_in_transaction(
                    connection,
                    preference_id,
                    event_type,
                    event_payload,
                    source="stated",
                    occurred_at=timestamp,
                )
                self.preferences._rebuild_in_transaction(connection)
                ids = [preference_id]
            elif actions:
                ids = self.preferences.create_from_actions_in_transaction(
                    connection,
                    actions,
                    lifecycle="persistent",
                    source="anomaly",
                    evidence_id=question_id,
                )
            else:
                ids = []
            connection.execute(
                "UPDATE questions SET status='answered',answer_json=?,extracted_json=?,answered_at=? WHERE id=?",
                (
                    json_dumps({"answer": answer, "option_id": option_id}),
                    json_dumps(ids), timestamp, question_id,
                ),
            )
            connection.execute(
                "INSERT INTO question_events(id,question_id,event_type,occurred_at,payload_json) "
                "VALUES(?,?,?,?,?)",
                (
                    new_id("qe"), question_id, "ANSWERED", timestamp,
                    json_dumps({
                        "answer": answer,
                        "option_id": option_id,
                        "preference_ids": ids,
                        "actions": [action.model_dump() for action in actions],
                    }),
                ),
            )
        return {"question_id": question_id, "status": "answered", "preference_ids": ids}

    def ignore(self, question_id: str) -> dict[str, Any]:
        row = self.db.fetch_one(
            "SELECT status,ignored_count,cooldown_until FROM questions WHERE id=?",
            (question_id,),
        )
        if not row:
            raise KeyError(question_id)
        if row["status"] == "ignored":
            return {
                "question_id": question_id,
                "status": "ignored",
                "cooldown_until": row["cooldown_until"],
            }
        if row["status"] == "answered":
            raise ValueError("question is already answered")
        count, timestamp = int(row["ignored_count"]) + 1, now_ms()
        cooldown = timestamp + 7 * 86_400_000 if count >= 2 else None
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE questions SET status='ignored',ignored_count=?,cooldown_until=? WHERE id=?",
                (count, cooldown, question_id),
            )
            connection.execute(
                "INSERT INTO question_events"
                "(id,question_id,event_type,occurred_at,payload_json) VALUES(?,?,?,?, '{}')",
                (new_id("qe"), question_id, "IGNORED", timestamp),
            )
        return {"question_id": question_id, "status": "ignored", "cooldown_until": cooldown}


class MetricsService:
    def __init__(self, db: Database):
        self.db = db

    def summary(self, period_days: int = 30) -> dict[str, Any]:
        since = now_ms() - max(1, period_days) * 86_400_000
        exposures = int(self.db.scalar("SELECT COUNT(*) FROM impressions WHERE occurred_at>=?", (since,)) or 0)
        clicks = int(self.db.scalar(
            "SELECT COUNT(DISTINCT impression_id) FROM interaction_events WHERE event_type='CLICK' AND occurred_at>=?",
            (since,),
        ) or 0)
        # History-sync progress is exact; a client-side away-time estimate must
        # never shadow it just because it was observed later.
        rows = self.db.fetch_all(
            "WITH latest_watch AS ("
            " SELECT * FROM (SELECT w.*,ROW_NUMBER() OVER(PARTITION BY impression_id "
            " ORDER BY (source_observation_id LIKE 'history:%') DESC,observed_at DESC,id DESC) AS rn "
            " FROM watch_observations w "
            " WHERE ambiguous=0 AND impression_id IS NOT NULL) WHERE rn=1) "
            "SELECT r.ranker,f.mode,i.id AS impression_id,i.occurred_at,COALESCE(w.reward,0) AS reward,"
            "w.progress,w.duration,EXISTS(SELECT 1 FROM interaction_events e "
            " WHERE e.impression_id=i.id AND e.event_type='CLICK') AS clicked "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id JOIN feed_runs f ON f.id=r.run_id "
            "LEFT JOIN latest_watch w ON w.impression_id=i.id WHERE i.occurred_at>=?",
            (since,),
        )
        inter_rows = [row for row in rows if row["mode"] == "interleaving"]
        by_team = {"bili": [], "mine": []}
        bounce_by_team = {"bili": [0, 0], "mine": [0, 0]}
        attributed = sum(row["progress"] is not None for row in rows)
        attributed_interleaving = 0
        total_bounces = total_clicked_with_watch = 0
        for row in rows:
            if row["clicked"] and row["duration"]:
                total_clicked_with_watch += 1
                if (row["duration"] if row["progress"] == -1 else max(0, row["progress"] or 0)) / row["duration"] < 0.1:
                    total_bounces += 1
        for row in inter_rows:
            by_team.setdefault(row["ranker"], []).append(float(row["reward"]))
            if row["progress"] is not None:
                attributed_interleaving += 1
            if row["clicked"] and row["duration"]:
                bounce_by_team.setdefault(row["ranker"], [0, 0])[1] += 1
                progress = row["duration"] if row["progress"] == -1 else max(0, row["progress"] or 0)
                if progress / row["duration"] < 0.1:
                    bounce_by_team[row["ranker"]][0] += 1
        means = {team: sum(values) / len(values) if values else 0.0 for team, values in by_team.items()}
        lift = (means["mine"] - means["bili"]) / means["bili"] if means["bili"] else 0.0
        rng = random.Random(20260715)
        mine_values, bili_values = by_team["mine"], by_team["bili"]
        probability = 0.5
        if mine_values and bili_values:
            wins = 0
            for _ in range(4000):
                mine = rng.betavariate(1 + sum(mine_values), 1 + len(mine_values) - sum(mine_values))
                bili = rng.betavariate(1 + sum(bili_values), 1 + len(bili_values) - sum(bili_values))
                wins += mine > bili
            probability = wins / 4000
        coverage_rows = self.db.fetch_all(
            "SELECT r.ranker,COUNT(*) AS n,COUNT(DISTINCT COALESCE(v.up_mid,v.up_name)) AS up_n "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id JOIN videos v ON v.bvid=i.bvid "
            "WHERE i.occurred_at>=? AND f.mode='interleaving' GROUP BY r.ranker",
            (since,),
        )
        up_coverage = {row["ranker"]: row["up_n"] / row["n"] if row["n"] else 0 for row in coverage_rows}
        tag_rows = self.db.fetch_all(
            "SELECT r.ranker,COUNT(DISTINCT i.id) AS n,COUNT(DISTINCT j.value) AS tag_n "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id JOIN videos v ON v.bvid=i.bvid "
            "LEFT JOIN json_each(v.tags_json) j WHERE i.occurred_at>=? AND f.mode='interleaving' "
            "GROUP BY r.ranker", (since,)
        )
        tag_coverage = {row["ranker"]: row["tag_n"] / row["n"] if row["n"] else 0 for row in tag_rows}
        def coverage_change(values: Mapping[str, float]) -> float:
            return (
                (values.get("mine", 0) - values.get("bili", 0)) / values["bili"]
                if values.get("bili", 0) else -1.0
            )
        up_coverage_delta = coverage_change(up_coverage)
        tag_coverage_delta = coverage_change(tag_coverage)
        coverage_delta = min(up_coverage_delta, tag_coverage_delta)
        team_bounce = {
            team: values[0] / values[1] if values[1] else 0.0
            for team, values in bounce_by_team.items()
        }
        bounce_ok = bool(bounce_by_team["mine"][1] and bounce_by_team["bili"][1]) and (
            team_bounce["mine"] <= team_bounce["bili"]
        )
        coverage_ok = up_coverage_delta >= -0.10 and tag_coverage_delta >= -0.10
        interleaving_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(i.occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE i.occurred_at>=? AND f.mode='interleaving'",
            (since,),
        ) or 0)
        sample_ok = attributed_interleaving >= 200 and interleaving_days >= 14
        eligible = sample_ok and lift >= 0.05 and probability >= 0.95 and coverage_ok and bounce_ok
        active_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions WHERE occurred_at>=?", (since,)
        ) or 0)
        daily = self.db.fetch_all(
            "WITH latest_watch AS (SELECT * FROM (SELECT w.*,ROW_NUMBER() OVER(PARTITION BY impression_id "
            "ORDER BY (source_observation_id LIKE 'history:%') DESC,observed_at DESC,id DESC) rn "
            "FROM watch_observations w WHERE ambiguous=0) WHERE rn=1) "
            "SELECT date(i.occurred_at/1000,'unixepoch','+8 hours') AS date,COUNT(*) AS impressions,"
            "COUNT(w.id) AS watches,AVG(COALESCE(w.reward,0)) AS reward FROM impressions i "
            "LEFT JOIN latest_watch w ON w.impression_id=i.id WHERE i.occurred_at>=? GROUP BY date ORDER BY date",
            (since,),
        )
        reasons = self.db.fetch_all(
            "SELECT COALESCE(NULLIF(v.tname,''),'其他') AS label,COUNT(*) AS value FROM interaction_events e "
            "JOIN run_candidates r ON r.impression_id=e.impression_id JOIN videos v ON v.bvid=r.bvid "
            "WHERE e.event_type='CLICK' AND e.occurred_at>=? GROUP BY label ORDER BY value DESC LIMIT 6",
            (since,),
        )
        phase = "shadow" if exposures < 300 or attributed < 30 or active_days < 5 else (
            "interleaving" if not eligible else "mine"
        )
        return {
            "period_days": period_days, "effective_impressions": exposures, "clicks": clicks,
            "weighted_ctr": sum(float(row["reward"]) for row in rows) / exposures if exposures else 0.0,
            "average_reward": sum(float(row["reward"]) for row in rows) / len(rows) if rows else 0.0,
            "bounce_rate": total_bounces / total_clicked_with_watch if total_clicked_with_watch else 0.0,
            "coverage_delta": coverage_delta, "up_coverage_delta": up_coverage_delta,
            "tag_coverage_delta": tag_coverage_delta, "active_days": active_days,
            "attributed_watches": attributed, "phase": phase, "daily": daily, "reasons": reasons,
            "interleaving": {"bili_reward": means["bili"], "mine_reward": means["mine"], "mine_win_probability": probability, "relative_lift": lift, "samples": attributed_interleaving, "active_days": interleaving_days, "bounce": team_bounce, "up_coverage": up_coverage, "tag_coverage": tag_coverage, "up_coverage_delta": up_coverage_delta, "tag_coverage_delta": tag_coverage_delta},
            "promotion_gate": {"eligible": eligible, "reward_lift_ok": lift >= 0.05, "probability_ok": probability >= 0.95, "sample_ok": sample_ok, "coverage_ok": coverage_ok, "bounce_ok": bounce_ok},
        }
