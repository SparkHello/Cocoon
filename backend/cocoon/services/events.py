from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from ..config import SHANGHAI
from ..db import Database
from ..models import ClientEvent, EventBatchResponse, EventError, EventType
from ..preferences import PreferenceService
from ..recommender import (
    DEFAULT_POSTERIOR_HALF_LIFE_MS,
    decay_factor,
    position_weight_factor,
    posterior_updates,
    preference_matches,
    satisfaction_reward,
)
from ..util import clamp, json_dumps, json_loads, new_id, now_ms
from .videos import VideoRepository


TRUSTED_VERIFICATIONS = frozenset({"user_confirmed", "provider"})
VERIFIABLE_INTERACTIONS = frozenset(
    {
        EventType.LIKE,
        EventType.COIN,
        EventType.FAVORITE,
        EventType.COMMENT,
        EventType.FOLLOW,
        EventType.TRIPLE,
        EventType.VOTE,
    }
)
TRIPLE_COMPONENTS = frozenset({EventType.LIKE, EventType.COIN, EventType.FAVORITE})
QUESTION_TRIGGER_INTERACTIONS = frozenset(
    {EventType.FAVORITE, EventType.FOLLOW, EventType.TRIPLE}
)
MAX_VERIFIED_WEIGHT_PER_IMPRESSION = 4.0
INTERACTION_DISPLAY_ORDER = (
    EventType.LIKE,
    EventType.COIN,
    EventType.FAVORITE,
    EventType.TRIPLE,
    EventType.COMMENT,
    EventType.FOLLOW,
    EventType.VOTE,
)

# Participation is useful but does not imply strong satisfaction. FOLLOW is
# intentionally scoped to the uploader feature/preference rather than the video's
# category and tags.
VERIFIED_SIGNAL_SPECS: dict[EventType, tuple[float, float, str]] = {
    EventType.LIKE: (1.0, 1.0, "video"),
    EventType.COIN: (1.0, 1.25, "video"),
    EventType.FAVORITE: (1.0, 1.5, "video"),
    EventType.COMMENT: (0.70, 0.45, "video"),
    EventType.FOLLOW: (1.0, 2.0, "up"),
    EventType.TRIPLE: (1.0, 3.0, "video"),
    EventType.VOTE: (0.65, 0.35, "video"),
}


@dataclass(frozen=True, slots=True)
class InteractionFact:
    source: str
    target: str
    delta: int
    verified: bool
    verification: str
    dedupe_key: str | None
    metadata: dict[str, Any]
    external: bool = False
    qualified: bool = False


@dataclass(frozen=True, slots=True)
class TrainingSignal:
    evidence_id: str
    event_id: str
    event_type: EventType
    reward: float
    weight: float
    scope: str
    occurred_at: int


class EventService:
    def __init__(
        self,
        db: Database,
        preferences: PreferenceService,
        questions: Any | None = None,
        *,
        half_life_ms: float = DEFAULT_POSTERIOR_HALF_LIFE_MS,
    ):
        self.db, self.preferences = db, preferences
        self.questions = questions
        self.half_life_ms = half_life_ms

    @staticmethod
    def _boolean(value: Any, *, field: str) -> bool:
        if isinstance(value, bool):
            return value
        if value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().casefold() in {"true", "false"}:
            return value.strip().casefold() == "true"
        raise ValueError(f"{field} must be a boolean")

    @staticmethod
    def _bounded_text(value: Any, *, field: str, limit: int) -> str:
        text = str(value or "").strip()
        if len(text) > limit:
            raise ValueError(f"{field} is too long")
        return text

    @staticmethod
    def _video_target(video: Mapping[str, Any]) -> str:
        return f"video:{video['bvid']}"

    def _canonical_external_target(
        self, event_type: EventType, supplied: str, video: Mapping[str, Any]
    ) -> str:
        video_target = self._video_target(video)
        if event_type == EventType.FOLLOW:
            up_mid = str(video.get("up_mid") or "").strip()
            up_name = str(video.get("up_name") or "").strip()
            identities = {value.casefold(): value for value in (up_mid, up_name) if value}
            raw_identity = supplied[3:] if supplied.casefold().startswith("up:") else supplied
            raw_identity = raw_identity.strip()
            if not raw_identity:
                raw_identity = up_mid or up_name
            canonical_identity = identities.get(raw_identity.casefold())
            if not canonical_identity:
                raise ValueError("FOLLOW target must be the current candidate uploader")
            # A displayed name is accepted as proof of which uploader the user
            # meant, but persisted identity always prefers the stable numeric mid.
            return f"up:{up_mid or up_name}"

        if event_type == EventType.VOTE and supplied.casefold().startswith("poll:"):
            # Poll identity affects state deduplication only. The actual posterior
            # target remains the current impression's video, so it cannot pollute
            # another candidate.
            return supplied

        normalized = supplied
        if normalized == str(video["bvid"]):
            normalized = video_target
        if normalized and normalized != video_target:
            raise ValueError(f"{event_type.value} target must match the current impression")
        return video_target

    def _interaction_fact(
        self, event: ClientEvent, video: Mapping[str, Any]
    ) -> InteractionFact:
        metadata = dict(event.metadata)
        raw_source = self._bounded_text(metadata.get("source"), field="source", limit=64)
        local_like_source = raw_source.casefold() in {"", "local_ui", "local_explicit"}
        has_external_claim = event.event_type != EventType.LIKE or (
            not local_like_source
            or any(
                key in metadata
                for key in ("target", "delta", "verified", "verification", "dedupe_key")
            )
        )
        external = event.event_type in VERIFIABLE_INTERACTIONS and has_external_claim

        if event.event_type in {EventType.LIKE, EventType.LESS, EventType.DISLIKE} and not external:
            source = "local_explicit"
            target = self._video_target(video)
            delta = 1
            verified = True
            verification = "local_explicit"
            dedupe_key = None
        elif external:
            source = raw_source or "unverified_client"
            supplied_target = self._bounded_text(
                metadata.get("target"), field="target", limit=256
            )
            target = self._canonical_external_target(event.event_type, supplied_target, video)
            try:
                delta = int(metadata.get("delta", 1))
            except (TypeError, ValueError) as exc:
                raise ValueError("delta must be +1 or -1") from exc
            if isinstance(metadata.get("delta"), bool) or delta not in {-1, 1}:
                raise ValueError("delta must be +1 or -1")
            verified = self._boolean(metadata.get("verified", False), field="verified")
            verification = self._bounded_text(
                metadata.get("verification") or "unverified",
                field="verification",
                limit=32,
            ).casefold()
            reported_dedupe_key = self._bounded_text(
                metadata.get("dedupe_key"), field="dedupe_key", limit=512
            ) or None
            qualified = (
                verified
                and source == "bilibili"
                and verification in TRUSTED_VERIFICATIONS
            )
            if verified and not qualified:
                raise ValueError(
                    "verified interactions require source=bilibili and "
                    "verification=user_confirmed/provider"
                )
            if delta == -1 and not qualified:
                raise ValueError("revocation requires a verified interaction")
            if qualified:
                if not reported_dedupe_key:
                    raise ValueError("verified interactions require dedupe_key")
                reported_target = supplied_target or target
                if event.event_type != EventType.FOLLOW and reported_target == str(video["bvid"]):
                    reported_target = self._video_target(video)
                canonical_key = f"{source}:{target}:{event.event_type.value.lower()}"
                reported_key = (
                    f"{source}:{reported_target}:{event.event_type.value.lower()}"
                )
                if reported_dedupe_key not in {canonical_key, reported_key}:
                    raise ValueError("dedupe_key does not match source/target/type")
                dedupe_key = canonical_key
                if reported_target != target:
                    metadata["reported_target"] = reported_target
                if reported_dedupe_key != canonical_key:
                    metadata["reported_dedupe_key"] = reported_dedupe_key
            else:
                dedupe_key = reported_dedupe_key
        else:
            source = raw_source or (
                "client_watch" if event.event_type == EventType.WATCH else "client"
            )
            target = self._video_target(video)
            delta = 1
            verified = False
            verification = "unverified"
            dedupe_key = None

        qualified = bool(
            external
            and verified
            and source == "bilibili"
            and verification in TRUSTED_VERIFICATIONS
        )
        normalized_metadata = {
            **metadata,
            "source": source,
            "target": target,
            "delta": delta,
            "verified": verified,
            "verification": verification,
        }
        if dedupe_key:
            normalized_metadata["dedupe_key"] = dedupe_key
        return InteractionFact(
            source=source,
            target=target,
            delta=delta,
            verified=verified,
            verification=verification,
            dedupe_key=dedupe_key,
            metadata=normalized_metadata,
            external=external,
            qualified=qualified,
        )

    @staticmethod
    def _row_is_qualified(row: Mapping[str, Any]) -> bool:
        return bool(
            int(row.get("verified") or 0)
            and str(row.get("source") or "") == "bilibili"
            and str(row.get("verification") or "").casefold() in TRUSTED_VERIFICATIONS
            and row.get("dedupe_key")
        )

    @staticmethod
    def _uploader_mid_map(connection: Any) -> dict[str, set[str]]:
        mapping: dict[str, set[str]] = defaultdict(set)
        rows = connection.execute(
            "SELECT up_name,up_mid FROM videos "
            "WHERE up_name<>'' AND up_mid IS NOT NULL"
        ).fetchall()
        for row in rows:
            mapping[str(row["up_name"]).strip().casefold()].add(str(row["up_mid"]))
        return mapping

    @staticmethod
    def _same_uploader(
        left: Mapping[str, Any],
        right: Mapping[str, Any],
        known_name_mids: Mapping[str, set[str]],
    ) -> bool:
        left_mid = str(left.get("up_mid") or "").strip()
        right_mid = str(right.get("up_mid") or "").strip()
        if left_mid and right_mid:
            return left_mid == right_mid
        left_name = str(left.get("up_name") or "").strip().casefold()
        right_name = str(right.get("up_name") or "").strip().casefold()
        if not left_name or left_name != right_name:
            return False
        known_mids = known_name_mids.get(left_name, set())
        if left_mid or right_mid:
            only_mid = next(iter(known_mids)) if len(known_mids) == 1 else None
            return bool(only_mid and only_mid == (left_mid or right_mid))
        return len(known_mids) <= 1

    def _state_duplicate(
        self,
        connection: Any,
        event: ClientEvent,
        fact: InteractionFact,
        video: Mapping[str, Any],
    ) -> bool:
        if not fact.dedupe_key:
            return False
        if event.event_type == EventType.FOLLOW:
            current_mid = str(video.get("up_mid") or "").strip().casefold()
            current_name = str(video.get("up_name") or "").strip().casefold()
            known_name_mids = self._uploader_mid_map(connection)
            latest_row = None
            candidates = connection.execute(
                "SELECT e.ingest_seq AS interaction_seq,e.*,r.bvid AS candidate_bvid,"
                "r.payload_json AS candidate_payload_json,v.* FROM interaction_events e "
                "JOIN run_candidates r ON r.impression_id=e.impression_id "
                "JOIN videos v ON v.bvid=r.bvid "
                "WHERE e.event_type='FOLLOW' AND e.source=? ORDER BY e.ingest_seq DESC",
                (fact.source,),
            ).fetchall()
            for candidate in candidates:
                candidate_video = VideoRepository.from_run_row(dict(candidate))
                candidate_mid = str(candidate_video.get("up_mid") or "").strip().casefold()
                candidate_name = str(candidate_video.get("up_name") or "").strip().casefold()
                if current_mid and candidate_mid:
                    same_uploader = current_mid == candidate_mid
                elif not current_mid and not candidate_mid:
                    same_uploader = bool(
                        current_name
                        and current_name == candidate_name
                        and fact.target == candidate["target"]
                    )
                elif current_name and current_name == candidate_name:
                    known_mids = known_name_mids.get(current_name, set())
                    only_mid = next(iter(known_mids)) if len(known_mids) == 1 else None
                    same_uploader = bool(
                        only_mid
                        and only_mid.casefold() == (current_mid or candidate_mid)
                    )
                else:
                    same_uploader = False
                if same_uploader:
                    latest_row = candidate
                    break
        else:
            latest_row = connection.execute(
                "SELECT ingest_seq AS interaction_seq,* FROM interaction_events "
                "WHERE dedupe_key=? ORDER BY ingest_seq DESC LIMIT 1",
                (fact.dedupe_key,),
            ).fetchone()
        if not latest_row:
            return False
        latest = dict(latest_row)
        if (
            latest["event_type"] != event.event_type.value
            or latest.get("source") != fact.source
            or (
                event.event_type != EventType.FOLLOW
                and latest.get("target") != fact.target
            )
        ):
            raise ValueError("dedupe_key is already used by a different interaction")
        if int(latest.get("delta") or 1) != fact.delta:
            return False
        # A trusted observation may upgrade an earlier unverified report of the
        # same state. Otherwise the same state is an idempotent duplicate.
        return not (fact.qualified and not self._row_is_qualified(latest))

    @staticmethod
    def next_ingest_seq(connection: Any) -> int:
        return int(
            connection.execute(
                "SELECT COALESCE(MAX(ingest_seq),0)+1 FROM interaction_events"
            ).fetchone()[0]
        )

    @staticmethod
    def _insert_interaction(
        connection: Any,
        event: ClientEvent,
        fact: InteractionFact,
        occurred_at: int,
        ingested_at: int,
    ) -> None:
        connection.execute(
            "INSERT INTO interaction_events"
            "(id,impression_id,event_type,occurred_at,source,target,delta,verified,"
            "verification,dedupe_key,ingest_seq,ingested_at,metadata_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event.event_id,
                event.impression_id,
                event.event_type.value,
                occurred_at,
                fact.source,
                fact.target,
                fact.delta,
                int(fact.verified),
                fact.verification,
                fact.dedupe_key,
                EventService.next_ingest_seq(connection),
                ingested_at,
                json_dumps(fact.metadata),
            ),
        )

    @staticmethod
    def _local_signal(event: ClientEvent, fact: InteractionFact) -> tuple[float, float] | None:
        if event.event_type == EventType.WATCH:
            watch = max(
                0.0,
                float(event.metadata.get("watch_seconds", event.metadata.get("progress", 0))),
            )
            duration = max(0.0, float(event.metadata.get("duration", 0)))
            quality = clamp(float(event.metadata.get("signal_quality", 1.0)))
            return satisfaction_reward(watch, duration), quality
        if fact.source != "local_explicit":
            return None
        if event.event_type == EventType.LIKE:
            return 1.0, 3.0
        if event.event_type == EventType.DISLIKE:
            return 0.0, 3.0
        if event.event_type == EventType.LESS:
            return 0.0, 0.3
        return None

    @staticmethod
    def _stored_signal(row: Mapping[str, Any]) -> tuple[float, float] | None:
        event_type = str(row["event_type"])
        metadata = json_loads(row.get("metadata_json"), {})
        if event_type == "WATCH":
            watch = max(
                0.0,
                float(metadata.get("watch_seconds", metadata.get("progress", 0))),
            )
            duration = max(0.0, float(metadata.get("duration", row.get("duration", 0))))
            return satisfaction_reward(watch, duration), clamp(
                float(metadata.get("signal_quality", 1.0))
            )
        if str(row.get("source") or "") == "local_explicit":
            if event_type == "LIKE":
                return 1.0, 3.0
            if event_type == "DISLIKE":
                return 0.0, 3.0
            if event_type == "LESS":
                return 0.0, 0.3
        if event_type in {"WEAK_NEGATIVE_SETTLED", "WEAK_CLICK_SETTLED"}:
            return clamp(float(metadata.get("reward", 0))), clamp(
                float(metadata.get("weight", 0.1))
            )
        return None

    def _posterior_upsert(
        self,
        connection: Any,
        key: str,
        reward: float,
        weight: float,
        occurred_at: int,
    ) -> None:
        # Exponential decay is composable, so the aggregate is always stored
        # as-of the latest evidence time: newer evidence decays the stored
        # mass forward, out-of-order evidence (history backfill) discounts
        # itself. The (1,1) prior never decays. Replay and incremental updates
        # therefore converge to the same values regardless of arrival order.
        bounded = clamp(reward)
        row = connection.execute(
            "SELECT alpha,beta,evidence_count,updated_at FROM feature_posteriors "
            "WHERE feature_key=?",
            (key,),
        ).fetchone()
        if row is None:
            alpha = 1 + weight * bounded
            beta = 1 + weight * (1.0 - bounded)
            evidence_count = weight
            as_of = occurred_at
        else:
            stored_at = int(row["updated_at"])
            if occurred_at >= stored_at:
                old_factor = decay_factor(occurred_at - stored_at, self.half_life_ms)
                new_factor = 1.0
                as_of = occurred_at
            else:
                old_factor = 1.0
                new_factor = decay_factor(stored_at - occurred_at, self.half_life_ms)
                as_of = stored_at
            alpha = 1 + (float(row["alpha"]) - 1) * old_factor + weight * bounded * new_factor
            beta = (
                1
                + (float(row["beta"]) - 1) * old_factor
                + weight * (1.0 - bounded) * new_factor
            )
            evidence_count = float(row["evidence_count"]) * old_factor + weight * new_factor
        if (
            abs(alpha - 1.0) < 1e-9
            and abs(beta - 1.0) < 1e-9
            and abs(evidence_count) < 1e-9
        ):
            # Exact cancellation (incremental revoke of verified evidence)
            # returns the row to the (1,1) prior; drop it so the projection
            # stays identical to a full replay, which never stores bare priors.
            connection.execute(
                "DELETE FROM feature_posteriors WHERE feature_key=?", (key,)
            )
            return
        connection.execute(
            "INSERT INTO feature_posteriors(feature_key,alpha,beta,evidence_count,updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(feature_key) DO UPDATE SET "
            "alpha=excluded.alpha, beta=excluded.beta, "
            "evidence_count=excluded.evidence_count, updated_at=excluded.updated_at",
            (key, alpha, beta, evidence_count, as_of),
        )

    def update_posteriors_in_transaction(
        self,
        connection: Any,
        video: Mapping[str, Any],
        reward: float,
        weight: float,
        occurred_at: int,
        *,
        scope: str = "video",
    ) -> None:
        if scope == "up":
            identity = video.get("up_mid") or video.get("up_name")
            if identity:
                self._posterior_upsert(
                    connection, f"up:{identity}", reward, weight, occurred_at
                )
            return
        at = datetime.fromtimestamp(occurred_at / 1000, SHANGHAI)
        for key, _alpha_delta, _beta_delta in posterior_updates(video, reward, weight, at):
            self._posterior_upsert(connection, key, reward, weight, occurred_at)

    def _effective_verified_signals(
        self, connection: Any, entity: tuple[str, str] | None = None
    ) -> dict[tuple[str, str], tuple[dict[str, Any], list[TrainingSignal]]]:
        placeholders = ",".join("?" for _ in VERIFIABLE_INTERACTIONS)
        parameters: list[Any] = [item.value for item in VERIFIABLE_INTERACTIONS]
        sql = (
            "SELECT e.ingest_seq AS interaction_seq,e.*,r.bvid AS candidate_bvid,"
            "r.payload_json AS candidate_payload_json,v.* "
            "FROM interaction_events e "
            "JOIN run_candidates r ON r.impression_id=e.impression_id "
            "JOIN videos v ON v.bvid=r.bvid "
            f"WHERE e.event_type IN ({placeholders})"
        )
        if entity is not None:
            # Only rows from the same source can join this logical entity.
            sql += " AND e.source=?"
            parameters.append(entity[0])
            if entity[1].startswith("up:"):
                # Follows need name→mid identity inference across rows; they
                # are rare, so scanning all of this source's FOLLOW rows (plus
                # any row already carrying the canonical target) is cheap.
                sql += " AND (e.event_type='FOLLOW' OR e.target=?)"
                parameters.append(entity[1])
            else:
                # Non-follow training targets are exactly the raw stored target.
                sql += " AND e.target=?"
                parameters.append(entity[1])
        sql += " ORDER BY e.ingest_seq"
        rows = [dict(row) for row in connection.execute(sql, parameters).fetchall()]

        follow_name_mids = self._uploader_mid_map(connection)
        for row in rows:
            row["_feature_video"] = VideoRepository.from_run_row(row)

        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            if self._row_is_qualified(row):
                training_target = str(row["target"])
                if row["event_type"] == EventType.FOLLOW.value:
                    feature_video = row["_feature_video"]
                    up_mid = str(feature_video.get("up_mid") or "").strip()
                    up_name = str(feature_video.get("up_name") or "").strip()
                    inferred_mids = follow_name_mids.get(up_name.casefold(), set())
                    identity = up_mid or (
                        next(iter(inferred_mids)) if len(inferred_mids) == 1 else up_name
                    )
                    training_target = f"up:{identity}"
                row["_training_target"] = training_target
                logical_key = (
                    f"{row['source']}:{training_target}:"
                    f"{str(row['event_type']).casefold()}"
                )
                latest[logical_key] = row

        active_by_entity: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        videos: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        for row in latest.values():
            if int(row.get("delta") or 1) != 1:
                continue
            key = (str(row["source"]), str(row["_training_target"]))
            video = dict(row["_feature_video"])
            video["bvid"] = str(row["candidate_bvid"])
            if row["event_type"] == EventType.FOLLOW.value:
                identity = key[1].removeprefix("up:")
                uploader_name = str(video.get("up_name") or "").strip().casefold()
                known_mids = follow_name_mids.get(uploader_name, set())
                # The logical target may still be a display name when no stable
                # mid has ever been observed. Do not stuff that name into
                # `up_mid`: hydration compares two real mids preferentially and
                # would otherwise lose a valid name-only FOLLOW after refresh.
                video["up_mid"] = (
                    identity
                    if video.get("up_mid") or identity in known_mids
                    else None
                )
            sequence = int(row["interaction_seq"])
            if key not in videos or sequence > videos[key][0]:
                videos[key] = (sequence, video)
            active_by_entity[key].append(row)

        result: dict[tuple[str, str], tuple[dict[str, Any], list[TrainingSignal]]] = {}
        for key, active_rows in active_by_entity.items():
            triple_groups = {
                (str(row["source"]), str(row["target"]))
                for row in active_rows
                if row["event_type"] == EventType.TRIPLE.value
            }
            effective_rows = [
                row
                for row in active_rows
                if not (
                    EventType(row["event_type"]) in TRIPLE_COMPONENTS
                    and (str(row["source"]), str(row["target"])) in triple_groups
                )
            ]
            raw_weight = sum(
                VERIFIED_SIGNAL_SPECS[EventType(row["event_type"])][1]
                for row in effective_rows
            )
            scale = min(1.0, MAX_VERIFIED_WEIGHT_PER_IMPRESSION / raw_weight) if raw_weight else 1.0
            signals: list[TrainingSignal] = []
            for row in sorted(effective_rows, key=lambda item: int(item["interaction_seq"])):
                event_type = EventType(row["event_type"])
                reward, weight, scope = VERIFIED_SIGNAL_SPECS[event_type]
                signals.append(
                    TrainingSignal(
                        evidence_id=f"verified:{row['dedupe_key']}",
                        event_id=str(row["id"]),
                        event_type=event_type,
                        reward=reward,
                        weight=weight * scale,
                        scope=scope,
                        occurred_at=int(row["occurred_at"]),
                    )
                )
            result[key] = (videos[key][1], signals)
        if entity is None:
            return result
        return {entity: result[entity]} if entity in result else {}

    @staticmethod
    def _signal_match(
        preference: Mapping[str, Any], video: Mapping[str, Any], signal: TrainingSignal
    ) -> float:
        if signal.scope == "up" and str(preference.get("scope_type")) != "up":
            return 0.0
        return preference_matches(preference, video)

    def _sync_verified_preference_evidence(
        self,
        connection: Any,
        video: Mapping[str, Any],
        before: Sequence[TrainingSignal],
        after: Sequence[TrainingSignal],
        *,
        transition_event_id: str,
    ) -> bool:
        before_by_id = {signal.evidence_id: signal for signal in before}
        after_by_id = {signal.evidence_id: signal for signal in after}
        changed_ids = {
            evidence_id
            for evidence_id in before_by_id.keys() | after_by_id.keys()
            if (
                evidence_id not in before_by_id
                or evidence_id not in after_by_id
                or before_by_id[evidence_id].reward != after_by_id[evidence_id].reward
                or before_by_id[evidence_id].weight != after_by_id[evidence_id].weight
                or before_by_id[evidence_id].scope != after_by_id[evidence_id].scope
            )
        }
        if not changed_ids:
            return False
        preferences = [
            dict(row)
            for row in connection.execute("SELECT * FROM preferences_current").fetchall()
        ]
        for preference in preferences:
            preference["exceptions"] = json_loads(
                preference.get("exceptions_json"), []
            )
        appended = False
        for evidence_id in sorted(changed_ids):
            old_signal = before_by_id.get(evidence_id)
            new_signal = after_by_id.get(evidence_id)
            reference = new_signal or old_signal
            if reference is None:
                continue
            for preference in preferences:
                old_match = (
                    self._signal_match(preference, video, old_signal)
                    if old_signal
                    else 0.0
                )
                new_match = (
                    self._signal_match(preference, video, new_signal)
                    if new_signal
                    else 0.0
                )
                if old_match <= 0 and new_match <= 0:
                    continue
                self.preferences.set_verified_evidence_in_transaction(
                    connection,
                    preference["id"],
                    reward=(new_signal or old_signal).reward,
                    match_strength=new_match or old_match,
                    signal_quality=new_signal.weight if new_signal else 0.0,
                    evidence_id=evidence_id,
                    signal_type=reference.event_type.value,
                    signal_event_id=transition_event_id,
                )
                appended = True
        if appended:
            self.preferences.rebuild_in_transaction(connection)
        return appended

    def _apply_verified_delta_in_transaction(
        self,
        connection: Any,
        video: Mapping[str, Any],
        before: Sequence[TrainingSignal],
        after: Sequence[TrainingSignal],
    ) -> None:
        # The decayed aggregate maintained by _posterior_upsert is linear in
        # each evidence term, so cancelling a previously applied signal is
        # exactly its negative at the original occurred_at (decay composes;
        # replay converges to the same values). Applying only the before/after
        # delta keeps ingest O(entity) instead of replaying the full behavior
        # history on every verified interaction. rebuild_posteriors() remains
        # the authoritative full replay used at startup.
        def _unchanged(
            old: TrainingSignal | None, new: TrainingSignal | None
        ) -> bool:
            return (
                old is not None
                and new is not None
                and old.reward == new.reward
                and old.weight == new.weight
                and old.scope == new.scope
            )

        before_by_id = {signal.evidence_id: signal for signal in before}
        after_by_id = {signal.evidence_id: signal for signal in after}
        for evidence_id, old_signal in before_by_id.items():
            if _unchanged(old_signal, after_by_id.get(evidence_id)):
                continue
            self.update_posteriors_in_transaction(
                connection,
                video,
                old_signal.reward,
                -old_signal.weight,
                old_signal.occurred_at,
                scope=old_signal.scope,
            )
        for evidence_id, new_signal in after_by_id.items():
            if _unchanged(before_by_id.get(evidence_id), new_signal):
                continue
            self.update_posteriors_in_transaction(
                connection,
                video,
                new_signal.reward,
                new_signal.weight,
                new_signal.occurred_at,
                scope=new_signal.scope,
            )

    def _rebuild_posteriors_in_transaction(self, connection: Any) -> int:
        connection.execute("DELETE FROM feature_posteriors")
        rebuilt = 0
        interactions = connection.execute(
            "SELECT e.ingest_seq AS interaction_seq,e.*,r.bvid AS candidate_bvid,"
            "r.position AS candidate_position,r.payload_json AS candidate_payload_json,v.* "
            "FROM interaction_events e "
            "JOIN run_candidates r ON r.impression_id=e.impression_id "
            "JOIN videos v ON v.bvid=r.bvid "
            "ORDER BY e.ingest_seq"
        ).fetchall()
        for raw in interactions:
            row = dict(raw)
            signal = self._stored_signal(row)
            if not signal:
                continue
            video = VideoRepository.from_run_row(row)
            video["bvid"] = str(row["candidate_bvid"])
            self.update_posteriors_in_transaction(
                connection,
                video,
                signal[0],
                signal[1]
                * position_weight_factor(
                    str(row["event_type"]), row.get("candidate_position")
                ),
                int(row["occurred_at"]),
            )
            rebuilt += 1

        for video, signals in self._effective_verified_signals(connection).values():
            for signal in signals:
                self.update_posteriors_in_transaction(
                    connection,
                    video,
                    signal.reward,
                    signal.weight,
                    signal.occurred_at,
                    scope=signal.scope,
                )
                rebuilt += 1

        history = connection.execute(
            "SELECT w.*,r.bvid AS candidate_bvid,r.position AS candidate_position,"
            "r.payload_json AS candidate_payload_json,v.* FROM watch_observations w "
            "JOIN run_candidates r ON r.impression_id=w.impression_id "
            "JOIN videos v ON v.bvid=r.bvid "
            "WHERE w.ambiguous=0 AND w.impression_id IS NOT NULL "
            "AND w.source_observation_id LIKE 'history:%' "
            "ORDER BY w.observed_at,w.id"
        ).fetchall()
        for raw in history:
            row = dict(raw)
            video = VideoRepository.from_run_row(row)
            video["bvid"] = str(row["candidate_bvid"])
            self.update_posteriors_in_transaction(
                connection,
                video,
                float(row["reward"]),
                clamp(float(row["attribution_confidence"]))
                * 0.5
                * position_weight_factor("WATCH", row.get("candidate_position")),
                int(row["observed_at"]),
            )
            rebuilt += 1
        return rebuilt

    def rebuild_posteriors(self) -> int:
        """Rebuild the feature projection solely from immutable behavior facts."""
        with self.db.transaction() as connection:
            return self._rebuild_posteriors_in_transaction(connection)

    def current_verified_interactions(self, bvids: Sequence[str]) -> dict[str, Any]:
        """Return reduced current Bilibili interaction state for bounded hydration."""
        if not bvids:
            return {"items": []}
        placeholders = ",".join("?" for _ in bvids)
        with self.db.transaction(immediate=False) as connection:
            video_rows = {
                str(row["bvid"]): VideoRepository.from_row(dict(row))
                for row in connection.execute(
                    f"SELECT * FROM videos WHERE bvid IN ({placeholders})", tuple(bvids)
                ).fetchall()
            }
            active_by_bvid: dict[str, set[EventType]] = {
                bvid: set() for bvid in bvids
            }
            active_follows: list[dict[str, Any]] = []
            for (source, _target), (video, signals) in self._effective_verified_signals(
                connection
            ).items():
                if source != "bilibili":
                    continue
                for signal in signals:
                    if signal.event_type == EventType.FOLLOW:
                        active_follows.append(video)
                    elif str(video.get("bvid")) in active_by_bvid:
                        active_by_bvid[str(video["bvid"])].add(signal.event_type)
            known_name_mids = self._uploader_mid_map(connection)
            for bvid, video in video_rows.items():
                if any(
                    self._same_uploader(video, followed, known_name_mids)
                    for followed in active_follows
                ):
                    active_by_bvid[bvid].add(EventType.FOLLOW)

        return {
            "items": [
                {
                    "bvid": bvid,
                    "active": [
                        event_type.value
                        for event_type in INTERACTION_DISPLAY_ORDER
                        if event_type in active_by_bvid[bvid]
                    ],
                }
                for bvid in bvids
            ]
        }

    async def ingest(self, events: Sequence[ClientEvent]) -> EventBatchResponse:
        accepted = duplicates = 0
        errors: list[EventError] = []
        for event in events:
            signal: tuple[float, float] | None = None
            video: dict[str, Any] | None = None
            question_reward: float | None = None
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
                        "SELECT r.*,r.payload_json AS candidate_payload_json,v.* "
                        "FROM run_candidates r JOIN videos v ON v.bvid=r.bvid "
                        "WHERE r.impression_id=?",
                        (event.impression_id,),
                    ).fetchone()
                    if not row:
                        raise ValueError("unknown impression_id")
                    row = dict(row)
                    video = VideoRepository.from_run_row(row)
                    video["bvid"] = row["bvid"]
                    fact = self._interaction_fact(event, video)
                    ingested_at = now_ms()
                    occurred_at = min(event.client_ts, ingested_at + 5 * 60_000)

                    if event.event_type in {EventType.IMPRESSION, EventType.SERIOUS_IMPRESSION}:
                        minimum = 2000 if event.event_type == EventType.SERIOUS_IMPRESSION else 1000
                        visible_ms = int(
                            event.metadata.get(
                                "visible_ms", event.metadata.get("viewport_ms", minimum)
                            )
                        )
                        if visible_ms < minimum:
                            raise ValueError(f"qualified exposure requires {minimum}ms")
                        existing_impression = connection.execute(
                            "SELECT * FROM impressions WHERE id=?", (event.impression_id,)
                        ).fetchone()
                        if existing_impression:
                            if (
                                event.event_type == EventType.SERIOUS_IMPRESSION
                                and not existing_impression["serious"]
                            ):
                                self._insert_interaction(
                                    connection, event, fact, occurred_at, ingested_at
                                )
                                connection.execute(
                                    "UPDATE impressions SET serious=1, "
                                    "visible_ms=MAX(visible_ms,?) WHERE id=?",
                                    (visible_ms, event.impression_id),
                                )
                            else:
                                duplicates += 1
                                continue
                        else:
                            connection.execute(
                                "INSERT INTO impressions"
                                "(id,event_id,run_id,bvid,visible_ms,serious,occurred_at) "
                                "VALUES(?,?,?,?,?,?,?)",
                                (
                                    event.impression_id,
                                    event.event_id,
                                    row["run_id"],
                                    row["bvid"],
                                    visible_ms,
                                    int(visible_ms >= 2000),
                                    occurred_at,
                                ),
                            )
                    else:
                        if self._state_duplicate(connection, event, fact, video):
                            if fact.qualified and event.event_type == EventType.FOLLOW:
                                # A later candidate snapshot may replace a name-only
                                # uploader identity with its stable mid. The state is
                                # still a duplicate, but its rebuildable feature key
                                # must follow the enriched identity.
                                self._rebuild_posteriors_in_transaction(connection)
                            duplicates += 1
                            continue
                        before_signals: list[TrainingSignal] = []
                        if fact.qualified:
                            entity = (fact.source, fact.target)
                            before_signals = self._effective_verified_signals(
                                connection, entity
                            ).get(entity, (video, []))[1]
                        self._insert_interaction(
                            connection, event, fact, occurred_at, ingested_at
                        )
                        if event.event_type == EventType.CLICK:
                            for index, delay in enumerate(
                                (
                                    5 * 60_000,
                                    30 * 60_000,
                                    2 * 3_600_000,
                                    24 * 3_600_000,
                                )
                            ):
                                connection.execute(
                                    "INSERT OR IGNORE INTO pending_history_checks"
                                    "(id,impression_id,due_at,attempt_index) VALUES(?,?,?,?)",
                                    (
                                        new_id("histcheck"),
                                        event.impression_id,
                                        occurred_at + delay,
                                        index,
                                    ),
                                )
                        if event.event_type == EventType.WATCH:
                            watch = max(
                                0,
                                int(
                                    event.metadata.get(
                                        "watch_seconds", event.metadata.get("progress", 0)
                                    )
                                ),
                            )
                            duration = max(
                                0,
                                int(event.metadata.get("duration", video.get("duration", 0))),
                            )
                            reward = satisfaction_reward(watch, duration)
                            connection.execute(
                                "INSERT INTO watch_observations"
                                "(id,source_observation_id,impression_id,bvid,cid,progress,duration,"
                                "reward,attribution_confidence,ambiguous,observed_at,raw_json) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    new_id("watch"),
                                    event.event_id,
                                    event.impression_id,
                                    row["bvid"],
                                    video.get("cid"),
                                    watch,
                                    duration,
                                    reward,
                                    clamp(
                                        float(
                                            event.metadata.get(
                                                "attribution_confidence", 1
                                            )
                                        )
                                    ),
                                    0,
                                    occurred_at,
                                    json_dumps(event.metadata),
                                ),
                            )

                        signal = self._local_signal(event, fact)
                        if fact.qualified:
                            entity = (fact.source, fact.target)
                            after_signals = self._effective_verified_signals(
                                connection, entity
                            ).get(entity, (video, []))[1]
                            self._apply_verified_delta_in_transaction(
                                connection, video, before_signals, after_signals
                            )
                            self._sync_verified_preference_evidence(
                                connection,
                                video,
                                before_signals,
                                after_signals,
                                transition_event_id=event.event_id,
                            )
                            before_ids = {item.evidence_id for item in before_signals}
                            for item in after_signals:
                                if (
                                    item.evidence_id not in before_ids
                                    and item.event_type in QUESTION_TRIGGER_INTERACTIONS
                                ):
                                    question_reward = item.reward
                                    break
                        elif signal:
                            self.update_posteriors_in_transaction(
                                connection,
                                video,
                                signal[0],
                                signal[1]
                                * position_weight_factor(
                                    event.event_type.value, row.get("position")
                                ),
                                occurred_at,
                            )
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
                                self.preferences.rebuild_in_transaction(connection)
                accepted += 1
                if signal and video and self.questions and event.event_type == EventType.WATCH:
                    if signal[0] >= 0.6:
                        try:
                            await self.questions.detect_and_queue(event.impression_id)
                        except Exception:
                            # Question generation is best-effort and must not make an
                            # already committed behavior event appear retryable.
                            pass
                elif question_reward is not None and self.questions:
                    try:
                        await self.questions.detect_and_queue(
                            event.impression_id, qualifying_reward=question_reward
                        )
                    except Exception:
                        pass
            except Exception as exc:
                errors.append(
                    EventError(
                        event_id=event.event_id,
                        error=str(exc)[:200],
                        retryable=not isinstance(
                            exc, (ValueError, KeyError, TypeError, OverflowError)
                        ),
                    )
                )
        return EventBatchResponse(accepted=accepted, duplicates=duplicates, errors=errors)
