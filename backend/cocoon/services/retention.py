from __future__ import annotations

from typing import Any

from ..db import Database
from ..util import json_dumps, json_loads, now_ms

# Immutable fact ledgers (impressions, interaction_events, watch_observations,
# preference_events) are never pruned; this service only bounds caches,
# diagnostics and reproducible snapshots.
SNAPSHOT_KEEP_MS = 90 * 86_400_000
DIAGNOSTICS_KEEP_MS = 90 * 86_400_000
COMPLETED_CHECK_KEEP_MS = 7 * 86_400_000
# metadata_json fields that are bulky and rebuildable; the rest of the run
# record stays as a compact audit skeleton.
_SNAPSHOT_HEAVY_KEYS = ("posterior_snapshot", "candidate_snapshot")


class RetentionService:
    """Daily pruning of caches, diagnostics and old run snapshots."""

    def __init__(self, db: Database):
        self.db = db

    def run(self, *, now: int | None = None) -> dict[str, int]:
        timestamp = now if now is not None else now_ms()
        removed = {
            "candidate_cache": 0,
            "pending_history_checks": 0,
            "feed_run_snapshots": 0,
            "candidate_filter_events": 0,
            "provider_failures": 0,
        }
        with self.db.transaction() as connection:
            removed["candidate_cache"] = connection.execute(
                "DELETE FROM candidate_cache WHERE expires_at IS NOT NULL AND expires_at<?",
                (timestamp,),
            ).rowcount
            removed["pending_history_checks"] = connection.execute(
                "DELETE FROM pending_history_checks WHERE status='completed' AND due_at<?",
                (timestamp - COMPLETED_CHECK_KEEP_MS,),
            ).rowcount
            removed["candidate_filter_events"] = connection.execute(
                "DELETE FROM candidate_filter_events WHERE occurred_at<?",
                (timestamp - DIAGNOSTICS_KEEP_MS,),
            ).rowcount
            removed["provider_failures"] = connection.execute(
                "DELETE FROM provider_failures WHERE occurred_at<?",
                (timestamp - DIAGNOSTICS_KEEP_MS,),
            ).rowcount
            runs = connection.execute(
                "SELECT id,metadata_json FROM feed_runs WHERE created_at<? "
                "AND metadata_json LIKE '%posterior_snapshot%'",
                (timestamp - SNAPSHOT_KEEP_MS,),
            ).fetchall()
            for run in runs:
                metadata: dict[str, Any] = json_loads(run["metadata_json"], {})
                if not any(key in metadata for key in _SNAPSHOT_HEAVY_KEYS):
                    continue
                for key in _SNAPSHOT_HEAVY_KEYS:
                    metadata.pop(key, None)
                metadata["snapshots_pruned_at"] = timestamp
                connection.execute(
                    "UPDATE feed_runs SET metadata_json=? WHERE id=?",
                    (json_dumps(metadata), run["id"]),
                )
                removed["feed_run_snapshots"] += 1
        return removed
