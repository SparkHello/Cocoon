from __future__ import annotations

import asyncio
import hashlib
import json
import random
from datetime import datetime
from typing import Any, Mapping, Sequence

from ..config import SHANGHAI, Settings
from ..db import Database
from ..llm import DeepSeekAdapter, LLMError
from ..models import FeedRunRequest
from ..preferences import PreferenceService
from ..providers import BiliReadProvider, FixtureProvider, ProviderError
from ..recommender import (
    Posterior,
    Recommender,
    decay_factor,
    prepare_homepage_candidates,
    team_draft_interleave,
    video_features,
)
from ..util import clamp, json_dumps, json_loads, new_id, now_ms
from .metrics import MetricsService
from .videos import VideoRepository


SEMANTIC_ENRICHMENT_TIMEOUT_SECONDS = 5.0
PROVIDER_COLLECTION_TIMEOUT_SECONDS = 7.0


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
        # A next-run rule is a one-shot lease.  Feed requests are serialized in
        # this process so two concurrent requests cannot both take the same
        # projection snapshot before either one consumes it.
        self._create_run_lock = asyncio.Lock()

    async def _apply_semantic_matches(
        self,
        candidates: Sequence[dict[str, Any]],
        preferences: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        all_semantic = [
            preference
            for preference in preferences
            if preference.get("scope_type") == "semantic"
            and preference.get("active", True)
            and not preference.get("shadow", False)
            and float(preference.get("confidence", 0)) >= 0.55
        ]
        # Hard exclusions get classifier capacity before soft rules.  Rules past
        # the bounded prompt budget remain explicitly unevaluated; hard ones are
        # then handled fail-closed by the deterministic policy layer.
        semantic = sorted(
            all_semantic,
            key=lambda item: not (
                item.get("hard_filter", False)
                and item.get("polarity") == "negative"
            ),
        )[:3]
        hard_rule_count = sum(
            bool(item.get("hard_filter")) and item.get("polarity") == "negative"
            for item in all_semantic
        )
        status: dict[str, Any] = {
            "state": "not_required" if not all_semantic else "available",
            "rule_count": len(all_semantic),
            "evaluated_rule_count": len(semantic),
            "hard_rule_count": hard_rule_count,
            "candidate_count": len(candidates),
            "evaluated_candidates": 0,
            "failed_batches": 0,
        }
        if not all_semantic or not candidates:
            return status

        if not self.deepseek or not self.deepseek.enabled:
            status.update(state="unavailable", reason="semantic_classifier_disabled")
            return status

        public_fields = ("bvid", "title", "up_name", "duration", "tname", "tags")
        allowed_preferences = {str(preference["id"]) for preference in semantic}
        by_bvid = {str(candidate.get("bvid")): candidate for candidate in candidates}

        for offset in range(0, len(candidates), 24):
            batch = candidates[offset : offset + 24]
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
                                        for candidate in batch
                                    ],
                                }
                            ),
                        },
                    ],
                    max_tokens=900,
                )
            except LLMError:
                status["failed_batches"] += 1
                continue
            allowed_bvids = {str(candidate.get("bvid")) for candidate in batch}
            matches = payload.get("matches", []) if isinstance(payload, Mapping) else None
            if not isinstance(matches, list):
                status["failed_batches"] += 1
                continue
            for candidate in batch:
                candidate["_semantic_evaluated"] = sorted(
                    set(candidate.get("_semantic_evaluated", []) or [])
                    | allowed_preferences
                )
            status["evaluated_candidates"] += len(batch)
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
                by_bvid[bvid].setdefault("_semantic_matches", {})[
                    preference_id
                ] = strength

        complete = (
            status["evaluated_candidates"] == len(candidates)
            and len(semantic) == len(all_semantic)
        )
        if complete:
            status["state"] = "available"
        elif status["evaluated_candidates"]:
            status["state"] = "partial"
            status["reason"] = "semantic_classifier_partial"
        else:
            status["state"] = "unavailable"
            status["reason"] = "semantic_classifier_failed"
        return status

    def _apply_recency_penalty(self, candidates: list[dict[str, Any]]) -> None:
        """Soft-penalize BVIDs and UPs shown in the two most recent runs."""
        recent = self.db.fetch_all(
            "SELECT r.bvid, v.up_mid, v.up_name FROM run_candidates r "
            "JOIN videos v ON v.bvid=r.bvid "
            "WHERE r.run_id IN (SELECT id FROM feed_runs ORDER BY created_at DESC LIMIT 2)"
        )
        if not recent:
            return
        recent_bvids = {str(row["bvid"]) for row in recent}
        recent_ups = {
            str(row["up_mid"] or row["up_name"])
            for row in recent
            if row["up_mid"] or row["up_name"]
        }
        for candidate in candidates:
            bvid = str(candidate.get("bvid", ""))
            up = str(candidate.get("up_mid") or candidate.get("up_name") or "")
            if bvid in recent_bvids:
                candidate["_recency_penalty"] = 0.12
            elif up and up in recent_ups:
                candidate["_recency_penalty"] = 0.05
            else:
                candidate["_recency_penalty"] = 0.0

    def _model_state_snapshot(
        self, candidates: Sequence[Mapping[str, Any]], at: datetime
    ) -> tuple[dict[str, Posterior], dict[str, Posterior], dict[str, Any], dict[str, Any]]:
        """Capture exact posterior inputs and immutable-fact watermarks together."""
        relevant_keys = {"global"}
        for candidate in candidates:
            relevant_keys.update(key for key, _weight, _contextual in video_features(candidate, at))
        ordered_keys = sorted(relevant_keys)
        placeholders = ",".join("?" for _ in ordered_keys)
        with self.db.lock:
            connection = self.db.connection
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT feature_key,alpha,beta,evidence_count,updated_at "
                    f"FROM feature_posteriors WHERE feature_key IN ({placeholders}) "
                    "ORDER BY feature_key",
                    ordered_keys,
                ).fetchall()
            ]
            policy_rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT feature_key,alpha,beta,evidence_count,updated_at "
                    f"FROM policy_feature_posteriors WHERE feature_key IN ({placeholders}) "
                    "ORDER BY feature_key",
                    ordered_keys,
                ).fetchall()
            ]

            def watermark(table: str, sequence: str, timestamp: str) -> dict[str, int]:
                row = connection.execute(
                    f"SELECT COUNT(*) AS count,COALESCE(MAX({sequence}),0) AS max_sequence,"
                    f"COALESCE(MAX({timestamp}),0) AS max_timestamp FROM {table}"
                ).fetchone()
                return {
                    "count": int(row["count"]),
                    "max_sequence": int(row["max_sequence"]),
                    "max_timestamp": int(row["max_timestamp"]),
                }

            fact_watermark = {
                "impressions": watermark("impressions", "rowid", "occurred_at"),
                "interaction_events": watermark(
                    "interaction_events", "rowid", "ingested_at"
                ),
                "watch_observations": watermark(
                    "watch_observations", "rowid", "observed_at"
                ),
                "preference_events": watermark(
                    "preference_events", "seq", "occurred_at"
                ),
            }
        # Only the evidence mass above the (1,1) prior decays; the prior
        # itself is a constant belief floor and never shrinks.
        as_of = now_ms()
        half_life_ms = self.settings.posterior_half_life_days * 86_400_000
        decayed_rows: list[dict[str, Any]] = []
        for row in rows:
            factor = decay_factor(as_of - int(row["updated_at"]), half_life_ms)
            decayed_rows.append(
                {
                    **row,
                    "alpha": 1 + (float(row["alpha"]) - 1) * factor,
                    "beta": 1 + (float(row["beta"]) - 1) * factor,
                    "evidence_count": float(row["evidence_count"]) * factor,
                }
            )
        posteriors = {
            row["feature_key"]: Posterior(
                row["alpha"], row["beta"], row["evidence_count"]
            )
            for row in decayed_rows
        }
        decayed_policy_rows: list[dict[str, Any]] = []
        for row in policy_rows:
            factor = decay_factor(as_of - int(row["updated_at"]), half_life_ms)
            decayed_policy_rows.append(
                {
                    **row,
                    "alpha": 1 + (float(row["alpha"]) - 1) * factor,
                    "beta": 1 + (float(row["beta"]) - 1) * factor,
                    "evidence_count": float(row["evidence_count"]) * factor,
                }
            )
        policy_posteriors = {
            row["feature_key"]: Posterior(
                row["alpha"], row["beta"], row["evidence_count"]
            )
            for row in decayed_policy_rows
        }
        posterior_snapshot = {
            "feature_count": len(decayed_rows),
            "features": decayed_rows,
            "policy_feature_count": len(decayed_policy_rows),
            "policy_features": decayed_policy_rows,
            "as_of": as_of,
            "input_hash": hashlib.sha256(
                json_dumps(decayed_rows).encode("utf-8")
            ).hexdigest(),
        }
        return posteriors, policy_posteriors, posterior_snapshot, fact_watermark

    def current_phase(self, summary: Mapping[str, Any] | None = None) -> str:
        override = self.db.fetch_one(
            "SELECT value_json FROM app_settings WHERE key='phase_override'"
        )
        if override:
            value = json_loads(override["value_json"], "")
            if value in {"shadow", "interleaving", "mine"}:
                return value
        impressions = int(self.db.scalar("SELECT COUNT(*) FROM impressions") or 0)
        watches = int(self.db.scalar(
            "SELECT COUNT(*) FROM effective_outcomes WHERE watch_observation_id IS NOT NULL"
        ) or 0)
        active_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(occurred_at/1000,'unixepoch','+8 hours')) FROM impressions"
        ) or 0)
        if impressions < 300 or watches < 30 or active_days < 5:
            return "shadow"
        interleaved = int(self.db.scalar(
            "SELECT COUNT(*) FROM effective_outcomes o "
            "JOIN run_candidates r ON r.impression_id=o.impression_id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE f.mode='interleaving'"
        ) or 0)
        interleaving_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(i.occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE f.mode='interleaving'"
        ) or 0)
        if interleaved < 200 or interleaving_days < 14:
            return "interleaving"
        metrics = summary if summary is not None else MetricsService(self.db).summary(30)
        gate = metrics["promotion_gate"]
        return "mine" if gate["eligible"] else "interleaving"

    async def _collect(
        self, request: FeedRunRequest, *, policy_active: bool = False
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        display_limit = min(request.limit, 12)
        configured_pool = max(12, min(48, int(self.settings.candidate_pool_size)))
        # Keep ordinary observation at the historical two-page budget.  Once a
        # stated rule is active, use the configured pool (up to four pages) so
        # filtering/downranking has enough eligible cards to backfill from.
        pool_target = max(
            display_limit,
            configured_pool
            if policy_active
            else min(configured_pool, max(24, display_limit * 2)),
        )
        if request.manual_bvids:
            items = [self.videos.get(bvid) for bvid in request.manual_bvids]
            candidates = [item for item in items if item]
            return candidates, {
                "name": "manual",
                "fallback": False,
                "candidate_pool": {
                    "target": len(request.manual_bvids),
                    "collected": len(candidates),
                    "provider_collected": len(candidates),
                    "cache_supplemented": 0,
                },
            }
        provider_meta: dict[str, Any] = {"name": "cache", "fallback": True}
        candidates: list[dict[str, Any]] = []
        pages = max(1, (pool_target + 11) // 12)
        contract = self.db.fetch_one(
            "SELECT value_json FROM app_settings WHERE key='bili_contract_verified'"
        )
        contract_verified = bool(contract and json_loads(contract["value_json"], {}).get("verified_at"))
        if self.settings.experimental_bili_enabled and contract_verified:
            try:
                candidates = await asyncio.wait_for(
                    self.bili.collect(
                        pages=pages, page_size=12, manual_probe=False
                    ),
                    timeout=PROVIDER_COLLECTION_TIMEOUT_SECONDS,
                )
                provider_meta = {"name": self.bili.name, "fallback": False, "circuit": self.bili.breaker.state()}
            except TimeoutError:
                provider_meta = {
                    "name": "fallback",
                    "fallback": True,
                    "reason": "collection_timeout",
                    "collection_timeout_seconds": PROVIDER_COLLECTION_TIMEOUT_SECONDS,
                    "circuit": self.bili.breaker.state(),
                }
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
                candidates = await self.fixture.collect(pages=pages, page_size=12)
                if candidates:
                    provider_meta.update(name="fixture")
            except (ProviderError, OSError, ValueError, json.JSONDecodeError):
                candidates = []
        unique_candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for candidate in candidates:
            bvid = str(candidate.get("bvid") or "")
            if not bvid or bvid in seen:
                continue
            unique_candidates.append(dict(candidate))
            seen.add(bvid)
            if len(unique_candidates) >= pool_target:
                break
        candidates = unique_candidates
        provider_collected = len(candidates)
        manual_rows = self.db.fetch_all(
            "WITH ranked_manual AS ("
            "SELECT c.*,ROW_NUMBER() OVER (PARTITION BY c.bvid "
            "ORDER BY c.fetched_at DESC,c.rowid DESC) AS cache_rank "
            "FROM candidate_cache c WHERE c.source='manual' "
            "AND (c.expires_at IS NULL OR c.expires_at>?)"
            ") SELECT v.* FROM ranked_manual c JOIN videos v ON v.bvid=c.bvid "
            "WHERE c.cache_rank=1 ORDER BY c.fetched_at DESC LIMIT ?",
            (now_ms(), pool_target),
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
            )[:pool_target]
            seen = {str(candidate.get("bvid")) for candidate in candidates}
            provider_meta["manual_injected"] = min(
                len(manual_candidates), len(candidates)
            )
        elif manual_candidates:
            for candidate in manual_candidates:
                bvid = str(candidate.get("bvid") or "")
                if bvid and bvid not in seen and len(candidates) < pool_target:
                    candidates.append(candidate)
                    seen.add(bvid)
            provider_meta["manual_injected"] = len(seen) - provider_collected

        cache_supplemented = 0
        if len(candidates) < pool_target:
            rows = self.db.fetch_all(
                "WITH ranked_cache AS ("
                "SELECT c.*,ROW_NUMBER() OVER (PARTITION BY c.bvid "
                "ORDER BY c.fetched_at DESC,c.rowid DESC) AS cache_rank "
                "FROM candidate_cache c WHERE c.expires_at IS NULL OR c.expires_at>?"
                ") SELECT v.*,c.official_position FROM ranked_cache c "
                "JOIN videos v ON v.bvid=c.bvid WHERE c.cache_rank=1 "
                "ORDER BY c.fetched_at DESC LIMIT ?",
                (now_ms(), max(100, pool_target * 4)),
            )
            for row in rows:
                if row["bvid"] not in seen:
                    candidate = self.videos.from_row(row)
                    candidate["official_position"] = row.get("official_position", len(candidates))
                    candidates.append(candidate)
                    seen.add(row["bvid"])
                    cache_supplemented += 1
                if len(candidates) >= pool_target:
                    break
        normalized: list[dict[str, Any]] = []
        for position, candidate in enumerate(candidates[:pool_target]):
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
        provider_meta["candidate_pool"] = {
            "target": pool_target,
            "collected": len(normalized),
            "provider_collected": provider_collected,
            "cache_supplemented": cache_supplemented,
        }
        return normalized, provider_meta

    async def _enrich(self, bvid: str) -> None:
        try:
            detail = await self.bili.fetch_detail(bvid)
            self.videos.upsert(detail, "rcmd")
        except ProviderError:
            return

    async def create_run(self, request: FeedRunRequest) -> dict[str, Any]:
        async with self._create_run_lock:
            return await self._create_run_locked(request)

    async def _create_run_locked(self, request: FeedRunRequest) -> dict[str, Any]:
        preferences = self.preferences.list(active_only=True)
        policy_active = any(
            preference.get("active", True)
            and not preference.get("shadow", False)
            and float(preference.get("confidence", 0.0)) >= 0.55
            for preference in preferences
        )
        candidates, provider_meta = await self._collect(
            request, policy_active=policy_active
        )
        mode = self.current_phase() if request.mode == "auto" else request.mode
        seed = random.SystemRandom().randrange(1, 2**63)
        timestamp = now_ms()
        at = datetime.fromtimestamp(timestamp / 1000, SHANGHAI)
        temporary_ids = [item["id"] for item in preferences if item.get("consume_after_run")]
        # Semantic classification is part of the explicit user-rule layer, not
        # the learned ranker.  It therefore applies in shadow too: a next-run
        # instruction must affect the very next homepage even during cold start.
        try:
            semantic_status = await asyncio.wait_for(
                self._apply_semantic_matches(candidates, preferences),
                timeout=SEMANTIC_ENRICHMENT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            semantic_preferences = [
                preference
                for preference in preferences
                if preference.get("scope_type") == "semantic"
                and preference.get("active", True)
                and not preference.get("shadow", False)
                and float(preference.get("confidence", 0)) >= 0.55
            ]
            evaluated_ids = {
                str(preference_id)
                for candidate in candidates
                for preference_id in candidate.get("_semantic_evaluated", []) or []
            }
            evaluated_candidates = sum(
                bool(candidate.get("_semantic_evaluated")) for candidate in candidates
            )
            semantic_status = {
                "state": "partial" if evaluated_candidates else "unavailable",
                "reason": "semantic_classifier_timeout",
                "rule_count": len(semantic_preferences),
                "evaluated_rule_count": len(evaluated_ids),
                "hard_rule_count": sum(
                    bool(preference.get("hard_filter"))
                    and preference.get("polarity") == "negative"
                    for preference in semantic_preferences
                ),
                "candidate_count": len(candidates),
                "evaluated_candidates": evaluated_candidates,
                "failed_batches": 1,
                "timeout_seconds": SEMANTIC_ENRICHMENT_TIMEOUT_SECONDS,
            }
        homepage_candidates, filter_status = prepare_homepage_candidates(
            candidates, preferences
        )
        self._apply_recency_penalty(homepage_candidates)
        semantic_state = str(semantic_status.get("state", "not_required"))
        filter_status.update(
            {
                "semantic_state": semantic_state,
                "semantic": semantic_status,
            }
        )
        if (
            semantic_state in {"unavailable", "partial"}
            and semantic_status.get("hard_rule_count", 0) > 0
        ):
            qualifier = "不可用" if semantic_state == "unavailable" else "仅部分可用"
            filter_status.setdefault("reasons", []).append(
                f"语义匹配{qualifier}；未完成分类的硬排除候选未被放行"
            )
        posteriors, policy_posteriors, posterior_snapshot, fact_watermark = self._model_state_snapshot(
            homepage_candidates, at
        )
        recommender = Recommender(posteriors, policy_posteriors)
        display_limit = min(request.limit, 12)
        scored_all = recommender.rank(
            homepage_candidates,
            preferences,
            seed=seed,
            at=at,
            limit=display_limit,
        )
        score_by_bvid = {score.candidate["bvid"]: score for score in scored_all}
        selected: list[tuple[dict[str, Any], str]] = []
        if mode == "shadow":
            selected = [
                (dict(item), "bili")
                for item in homepage_candidates[:display_limit]
            ]
        elif mode == "mine":
            selected = [(score.candidate, "mine") for score in scored_all[:display_limit]]
        else:
            selected = team_draft_interleave(
                homepage_candidates,
                [score.candidate for score in scored_all],
                seed=seed,
                limit=display_limit,
            )
            mode = "interleaving"
        backfilled = sum(
            int(candidate.get("official_position", 0)) >= display_limit
            for candidate, _owner in selected
        )
        filter_status.update(
            {
                "policy_adjusted": bool(
                    filter_status.get("removed")
                    or filter_status.get("reordered")
                    or filter_status.get("matched")
                ),
                "displayed": len(selected),
                "backfilled": backfilled,
                "shortfall": max(0, display_limit - len(selected)),
            }
        )
        pool_meta = dict(provider_meta.get("candidate_pool") or {})
        pool_meta.update(
            {
                "eligible": len(homepage_candidates),
                "displayed": len(selected),
                "backfilled": backfilled,
                "shortfall": max(0, display_limit - len(selected)),
                "hard_filter_relaxed": False,
            }
        )
        provider_meta["candidate_pool"] = pool_meta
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
                        "posterior_snapshot": posterior_snapshot,
                        "fact_watermark": fact_watermark,
                        "candidate_snapshot": [
                            {
                                "bvid": candidate.get("bvid"),
                                "title": candidate.get("title"),
                                "official_position": candidate.get("official_position", index),
                                "source": candidate.get("source"),
                                "up_mid": candidate.get("up_mid"),
                                "up_name": candidate.get("up_name"),
                                "duration": candidate.get("duration"),
                                "tname": candidate.get("tname"),
                                "tags": candidate.get("tags", []),
                                "pubdate": candidate.get("pubdate"),
                                "stat": candidate.get("stat", {}),
                                "semantic_matches": candidate.get(
                                    "_semantic_matches", {}
                                ),
                                "semantic_evaluated": candidate.get(
                                    "_semantic_evaluated", []
                                ),
                            }
                            for index, candidate in enumerate(candidates)
                        ],
                        "applied_preferences": [
                            {
                                key: preference.get(key)
                                for key in (
                                    "id", "polarity", "scope_type", "scope_value", "condition",
                                    "exceptions", "weight", "confidence", "hard_filter",
                                    "lifecycle", "consume_after_run",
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
                baseline_score = clamp(
                    1 - official_position / max(1, len(candidates) - 1)
                )
                if score and owner == "mine":
                    base_score = score.base_score
                    model_score = score.model_score
                    final_score = score.final_score
                    exploration = bool(score.exploration)
                    reason = score.reason
                else:
                    base_score = model_score = baseline_score
                    final_score = clamp(
                        baseline_score
                        + float(candidate.get("_homepage_preference_adjustment", 0.0))
                    )
                    exploration = False
                    reason = str(
                        candidate.get("_homepage_reason") or "首页原始候选顺序"
                    )
                homepage_adjustment = float(
                    candidate.get("_homepage_preference_adjustment", 0.0)
                )
                quality_adjustment = (
                    float(score.quality_adjustment)
                    if score and owner == "mine"
                    else 0.0
                )
                connection.execute(
                    "INSERT INTO run_candidates(impression_id,run_id,bvid,position,official_position,source,"
                    "ranker,base_score,model_score,final_score,exploration,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        impression_id, run_id, candidate["bvid"], position, official_position,
                        candidate.get("source", "unknown"), owner, base_score, model_score, final_score,
                        int(exploration),
                        json_dumps(
                            {
                                "reason": reason,
                                "homepage_preference_adjustment": homepage_adjustment,
                                "quality_adjustment": quality_adjustment,
                                "feature_snapshot": self.videos.feature_snapshot(candidate),
                            }
                        ),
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
            # The run and the EXPIRED ledger events are one atomic write.  A
            # failure here rolls back both, leaving the one-shot rule available
            # for a retry rather than losing it or affecting multiple runs.
            self.preferences.consume_next_run_in_transaction(
                connection, temporary_ids, run_id
            )
        provider_meta["filter_status"] = filter_status
        if provider_meta.get("name") == self.bili.name:
            for candidate in response_candidates:
                if not candidate["video"].get("tags"):
                    task = asyncio.create_task(self._enrich(candidate["video"]["bvid"]))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        return {
            "run_id": run_id, "mode": mode, "algorithm_version": self.settings.algorithm_version,
            "seed": seed, "random_seed": seed, "candidates": response_candidates,
            "provider": provider_meta, "filter_status": filter_status,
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
            payload = json_loads(row.get("payload_json"), {})
            video = VideoRepository.from_run_row(row)
            video["url"] = f"https://www.bilibili.com/video/{row['bvid']}"
            output.append({
                "impression_id": row["impression_id"],
                "position": row["position"],
                "ranker": row["ranker"],
                "score": row["final_score"],
                "exploration": bool(row["exploration"]),
                "reason": payload.get("reason", ""),
                "official_position": row["official_position"],
                "feature_snapshot": payload.get("feature_snapshot"),
                "video": video,
            })
        return output

    def run_exists(self, run_id: str) -> bool:
        return bool(self.db.scalar("SELECT 1 FROM feed_runs WHERE id=?", (run_id,)))
