from __future__ import annotations

from ..db import Database
from ..preferences import PreferenceService
from ..recommender import position_weight_factor, preference_matches
from ..util import json_dumps, json_loads, now_ms
from .events import EventService
from .videos import VideoRepository


class FeedbackSettlementService:
    """Settles delayed weak evidence only after its attribution window closes."""

    def __init__(self, db: Database, events: EventService, preferences: PreferenceService):
        self.db, self.events, self.preferences = db, events, preferences

    def settle_due(self) -> dict[str, int]:
        cutoff = now_ms() - 24 * 3_600_000
        no_click = self.db.fetch_all(
            "SELECT i.id AS impression_id,i.occurred_at,"
            "r.position AS candidate_position,r.payload_json AS candidate_payload_json,v.* FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN videos v ON v.bvid=i.bvid WHERE i.weak_negative_applied=0 AND i.occurred_at<=? "
            "AND NOT EXISTS(SELECT 1 FROM interaction_events e WHERE e.impression_id=i.id "
            "AND e.event_type='CLICK') LIMIT 500", (cutoff,)
        )
        no_watch = self.db.fetch_all(
            "SELECT i.id AS impression_id,i.occurred_at,"
            "r.position AS candidate_position,r.payload_json AS candidate_payload_json,v.* FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id "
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
                    video = VideoRepository.from_run_row(row)
                    occurred_at = now_ms()
                    evidence_id = f"settle:{kind}:{row['impression_id']}"
                    connection.execute(
                        "INSERT INTO interaction_events"
                        "(id,impression_id,event_type,occurred_at,source,target,delta,verified,"
                        "verification,dedupe_key,ingest_seq,ingested_at,metadata_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            evidence_id,
                            row["impression_id"],
                            "WEAK_NEGATIVE_SETTLED" if kind == "weak_negative" else "WEAK_CLICK_SETTLED",
                            occurred_at,
                            "system",
                            f"video:{row['bvid']}",
                            1,
                            0,
                            "system",
                            None,
                            self.events.next_ingest_seq(connection),
                            occurred_at,
                            json_dumps({"reward": reward, "weight": weight}),
                        ),
                    )
                    self.events.update_posteriors_in_transaction(
                        connection,
                        video,
                        reward,
                        weight
                        * position_weight_factor(
                            "WEAK_NEGATIVE_SETTLED"
                            if kind == "weak_negative"
                            else "WEAK_CLICK_SETTLED",
                            row.get("candidate_position"),
                        ),
                        occurred_at,
                    )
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
                self.preferences.rebuild_in_transaction(connection)
        return settled
