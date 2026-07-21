from __future__ import annotations

from typing import Any

from ..attribution import attribute_history
from ..db import Database
from ..preferences import PreferenceService
from ..providers import BiliReadProvider, ProviderError
from ..recommender import position_weight_factor, preference_matches, satisfaction_reward
from ..util import json_dumps, json_loads, new_id, now_ms
from .events import EventService
from .videos import VideoRepository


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
                    "UPDATE pending_history_checks SET due_at=?, attempt_index=attempt_index+1 "
                    "WHERE id=? AND attempt_index<3",
                    [(retry_at, row["id"]) for row in due if row["attempt_index"] < 3],
                )
                connection.executemany(
                    "UPDATE pending_history_checks SET status='completed',completed_at=? WHERE id=?",
                    [(now_ms(), row["id"]) for row in due if row["attempt_index"] >= 3],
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
                        "SELECT r.bvid AS candidate_bvid,r.position AS candidate_position,"
                        "r.payload_json AS candidate_payload_json,v.* "
                        "FROM run_candidates r JOIN videos v ON v.bvid=r.bvid "
                        "WHERE r.impression_id=?", (attribution.impression_id,)
                    ).fetchone()
                    if video_row:
                        row_dict = dict(video_row)
                        video = VideoRepository.from_run_row(row_dict)
                        quality = attribution.confidence * 0.5
                        self.events.update_posteriors_in_transaction(
                            connection,
                            video,
                            reward,
                            quality
                            * position_weight_factor(
                                "WATCH", row_dict.get("candidate_position")
                            ),
                            int(item.get("viewed_at") or now_ms()),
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
                self.preferences.rebuild_in_transaction(connection)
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
