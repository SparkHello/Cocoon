from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from backend.cocoon.backup import BackupService
from backend.cocoon.db import Database
from backend.cocoon.services.retention import RetentionService

DAY = 86_400_000
NOW = time.time_ns() // 1_000_000


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database(tmp_path / "live" / "cocoon.sqlite3")
    db.initialize()
    db.execute(
        "INSERT INTO videos(bvid,title,up_name,first_seen_at,last_seen_at) "
        "VALUES('BV1retention','t','up',?,?)",
        (NOW, NOW),
    )
    db.execute(
        "INSERT INTO feed_runs(id,created_at,mode,seed,algorithm_version,provider,"
        "candidate_count,metadata_json) VALUES('run-old',?,'auto',1,'v','fixture',1,?)",
        (
            NOW - 120 * DAY,
            json.dumps(
                {
                    "filter_status": {"removed": 0},
                    "posterior_snapshot": {"tag:x": [2, 1]},
                    "fact_watermark": {"events": 1},
                    "candidate_snapshot": [{"bvid": "BV1retention"}],
                    "applied_preferences": [],
                }
            ),
        ),
    )
    db.execute(
        "INSERT INTO feed_runs(id,created_at,mode,seed,algorithm_version,provider,"
        "candidate_count,metadata_json) VALUES('run-new',?,'auto',1,'v','fixture',1,?)",
        (NOW - 10 * DAY, json.dumps({"posterior_snapshot": {"tag:x": [2, 1]}})),
    )
    for run_id, impression_id in (("run-old", "imp-old"), ("run-new", "imp-new")):
        db.execute(
            "INSERT INTO run_candidates(impression_id,run_id,bvid,position,"
            "official_position,source,ranker,base_score,model_score,final_score) "
            "VALUES(?,?,?,0,0,'fixture','baseline',0.5,0.5,0.5)",
            (impression_id, run_id, "BV1retention"),
        )
    try:
        yield db
    finally:
        db.close()


def test_retention_prunes_expired_rows_and_slims_old_snapshots(database: Database) -> None:
    database.execute(
        "INSERT INTO candidate_cache(id,bvid,source,fetched_at,expires_at) "
        "VALUES('cache-expired','BV1retention','fixture',?,?)",
        (NOW - 30 * DAY, NOW - 8 * DAY),
    )
    database.execute(
        "INSERT INTO candidate_cache(id,bvid,source,fetched_at,expires_at) "
        "VALUES('cache-fresh','BV1retention','fixture',?,?)",
        (NOW, NOW + 8 * DAY),
    )
    database.execute(
        "INSERT INTO candidate_cache(id,bvid,source,fetched_at,expires_at) "
        "VALUES('cache-manual','BV1retention','manual',?,NULL)",
        (NOW - 300 * DAY,),
    )
    database.execute(
        "INSERT INTO pending_history_checks(id,impression_id,due_at,attempt_index,status,"
        "completed_at) VALUES('check-old','imp-old',?,0,'completed',?)",
        (NOW - 30 * DAY, NOW - 30 * DAY),
    )
    database.execute(
        "INSERT INTO pending_history_checks(id,impression_id,due_at,attempt_index,status) "
        "VALUES('check-pending','imp-new',?,1,'pending')",
        (NOW - 30 * DAY,),
    )
    database.execute(
        "INSERT INTO candidate_filter_events(id,provider,reason,item_json,occurred_at) "
        "VALUES('filter-old','bili','ad','{}',?)",
        (NOW - 120 * DAY,),
    )
    database.execute(
        "INSERT INTO provider_failures(id,provider,kind,message,occurred_at) "
        "VALUES('failure-old','bili','schema','x',?),('failure-new','bili','risk','y',?)",
        (NOW - 120 * DAY, NOW - DAY),
    )

    removed = RetentionService(database).run(now=NOW)

    assert removed == {
        "candidate_cache": 1,
        "pending_history_checks": 1,
        "feed_run_snapshots": 1,
        "candidate_filter_events": 1,
        "provider_failures": 1,
    }
    assert database.scalar("SELECT COUNT(*) FROM candidate_cache") == 2
    assert {
        row["id"]
        for row in database.fetch_all("SELECT id FROM candidate_cache")
    } == {"cache-fresh", "cache-manual"}
    assert database.scalar("SELECT COUNT(*) FROM pending_history_checks") == 1
    assert database.scalar(
        "SELECT COUNT(*) FROM pending_history_checks WHERE id='check-pending'"
    ) == 1

    old_metadata = json.loads(
        database.scalar("SELECT metadata_json FROM feed_runs WHERE id='run-old'")
    )
    assert "posterior_snapshot" not in old_metadata
    assert "candidate_snapshot" not in old_metadata
    assert old_metadata["filter_status"] == {"removed": 0}
    assert old_metadata["fact_watermark"] == {"events": 1}
    assert old_metadata["applied_preferences"] == []
    assert old_metadata["snapshots_pruned_at"] == NOW
    new_metadata = json.loads(
        database.scalar("SELECT metadata_json FROM feed_runs WHERE id='run-new'")
    )
    assert new_metadata["posterior_snapshot"] == {"tag:x": [2, 1]}

    assert database.scalar("SELECT COUNT(*) FROM candidate_filter_events") == 0
    assert database.scalar(
        "SELECT COUNT(*) FROM provider_failures WHERE id='failure-new'"
    ) == 1


def test_backup_prune_bounds_manual_backups_and_registry_rows(
    database: Database, tmp_path: Path
) -> None:
    service = BackupService(database, tmp_path / "backups")
    created = [service.create_backup("manual") for _ in range(3)]

    service.prune(manual_keep=2)

    assert not Path(created[0]["path"]).exists()
    assert Path(created[1]["path"]).is_file()
    assert Path(created[2]["path"]).is_file()
    assert database.scalar(
        "SELECT COUNT(*) FROM backups WHERE kind='manual' AND integrity_ok=1"
    ) == 2

    database.execute(
        "INSERT INTO backups(id,path,kind,created_at,integrity_ok,error) "
        "VALUES('failure-stale',?,'daily',?,0,'boom')",
        (str(tmp_path / "backups" / "gone.sqlite3"), NOW - 40 * DAY),
    )
    service.prune()
    assert database.scalar(
        "SELECT COUNT(*) FROM backups WHERE id='failure-stale'"
    ) == 0
