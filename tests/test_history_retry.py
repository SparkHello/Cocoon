from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from backend.cocoon.db import Database
from backend.cocoon.providers import ProviderError
from backend.cocoon.services.history import MAX_HISTORY_RETRIES, HistorySyncService

DAY = 86_400_000
NOW = time.time_ns() // 1_000_000
# The four observation windows a CLICK schedules, as slot -> delay.
CLICK_SCHEDULE = (5 * 60_000, 30 * 60_000, 2 * 3_600_000, 24 * 3_600_000)


class _FailingBili:
    """Stands in for a Bilibili read adapter that is currently unavailable."""

    async def fetch_history(self, _limit: int) -> list[dict[str, object]]:
        raise ProviderError("provider unavailable")


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database(tmp_path / "live" / "cocoon.sqlite3")
    db.initialize()
    db.execute(
        "INSERT INTO videos(bvid,title,up_name,first_seen_at,last_seen_at) "
        "VALUES('BV1retry','t','up',?,?)",
        (NOW, NOW),
    )
    db.execute(
        "INSERT INTO feed_runs(id,created_at,mode,seed,algorithm_version,provider,"
        "candidate_count,metadata_json) VALUES('run-1',?,'auto',1,'v','fixture',1,'{}')",
        (NOW - DAY,),
    )
    db.execute(
        "INSERT INTO impressions(id,event_id,run_id,bvid,visible_ms,serious,occurred_at) "
        "VALUES('imp-1','evt-1','run-1','BV1retry',2000,1,?)",
        (NOW - DAY,),
    )
    db.execute(
        "INSERT INTO run_candidates(impression_id,run_id,bvid,position,official_position,"
        "source,ranker,base_score,model_score,final_score) "
        "VALUES('imp-1','run-1','BV1retry',0,0,'fixture','mine',1.0,1.0,1.0)"
    )
    # A CLICK schedules one check per observation window; the slot index is part
    # of UNIQUE(impression_id, attempt_index).
    for slot, delay in enumerate(CLICK_SCHEDULE):
        db.execute(
            "INSERT INTO pending_history_checks(id,impression_id,due_at,attempt_index) "
            "VALUES(?,'imp-1',?,?)",
            (f"check-{slot}", NOW - DAY + delay, slot),
        )
    return db


def _service(db: Database) -> HistorySyncService:
    return HistorySyncService(db, _FailingBili(), None, None, None, enabled=True)  # type: ignore[arg-type]


def _slots(db: Database) -> dict[str, tuple[int, int, str]]:
    return {
        str(row["id"]): (int(row["attempt_index"]), int(row["retries"]), str(row["status"]))
        for row in db.fetch_all("SELECT * FROM pending_history_checks")
    }


def test_provider_failure_reschedules_without_touching_the_schedule_slot(
    database: Database,
) -> None:
    result = asyncio.run(_service(database).poll_due())

    assert result == {"due": len(CLICK_SCHEDULE), "observations": 0}
    slots = _slots(database)
    # Every slot keeps its identity; only the retry counter moves.
    assert slots == {f"check-{slot}": (slot, 1, "pending") for slot in range(4)}


def test_repeated_failures_give_up_and_complete_each_window(database: Database) -> None:
    service = _service(database)
    for _ in range(MAX_HISTORY_RETRIES + 1):
        database.execute("UPDATE pending_history_checks SET due_at=? WHERE status='pending'", (NOW,))
        asyncio.run(service.poll_due())

    slots = _slots(database)
    assert slots == {
        f"check-{slot}": (slot, MAX_HISTORY_RETRIES, "completed") for slot in range(4)
    }
    # Settlement reads slot 3 as "the 24h window closed"; it must still be there.
    assert database.scalar(
        "SELECT COUNT(*) FROM pending_history_checks "
        "WHERE impression_id='imp-1' AND attempt_index=3 AND status='completed'"
    ) == 1


def test_disabled_adapter_completes_windows_without_retrying(database: Database) -> None:
    service = HistorySyncService(database, _FailingBili(), None, None, None, enabled=False)  # type: ignore[arg-type]

    result = asyncio.run(service.poll_due())

    assert result == {"due": len(CLICK_SCHEDULE), "observations": 0}
    assert _slots(database) == {f"check-{slot}": (slot, 0, "completed") for slot in range(4)}


def test_legacy_database_gains_the_retry_column(tmp_path: Path) -> None:
    path = tmp_path / "legacy" / "cocoon.sqlite3"
    legacy = Database(path)
    legacy.initialize()
    legacy.execute("ALTER TABLE pending_history_checks DROP COLUMN retries")
    assert "retries" not in {
        row["name"] for row in legacy.fetch_all("PRAGMA table_info(pending_history_checks)")
    }
    legacy.close()

    migrated = Database(path)
    migrated.initialize()

    assert "retries" in {
        row["name"] for row in migrated.fetch_all("PRAGMA table_info(pending_history_checks)")
    }
