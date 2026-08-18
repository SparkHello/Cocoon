from __future__ import annotations

import sqlite3
import os
import threading
import time
from pathlib import Path

import pytest

from backend.cocoon.backup import BackupError, BackupService
from backend.cocoon.db import Database


@pytest.fixture
def backup_service(tmp_path: Path) -> BackupService:
    database = Database(tmp_path / "live" / "cocoon.sqlite3")
    database.initialize()
    database.execute(
        "INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?)",
        ("fixture", '"before-backup"', 1),
    )
    service = BackupService(database, tmp_path / "backups")
    try:
        yield service
    finally:
        database.close()


def test_service_backup_is_valid_and_restore_check_is_read_only(
    backup_service: BackupService,
) -> None:
    result = backup_service.create_backup("daily")
    backup = Path(result["path"])
    backup_service.db.execute(
        "UPDATE app_settings SET value_json=?, updated_at=? WHERE key=?",
        ('"after-backup"', 2, "fixture"),
    )

    before_mtime = backup.stat().st_mtime_ns
    assert backup_service.restore_check(backup) is True
    after_mtime = backup.stat().st_mtime_ns
    snapshot = sqlite3.connect(f"{backup.resolve().as_uri()}?mode=ro", uri=True)
    try:
        stored = snapshot.execute(
            "SELECT value_json FROM app_settings WHERE key='fixture'"
        ).fetchone()[0]
    finally:
        snapshot.close()

    assert result["integrity_ok"] is True
    assert stored == '"before-backup"'
    assert before_mtime == after_mtime
    assert not list(backup.parent.glob("*.tmp.sqlite3"))
    assert not list(backup.parent.glob(".*.tmp.sqlite3"))


def test_two_backups_in_one_second_never_overwrite_each_other(
    backup_service: BackupService,
) -> None:
    first = backup_service.create_backup("manual")
    second = backup_service.create_backup("manual")

    assert first["path"] != second["path"]
    assert Path(first["path"]).is_file()
    assert Path(second["path"]).is_file()


def test_failed_integrity_check_never_publishes_partial_backup(
    backup_service: BackupService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backup_service, "_integrity", lambda path: False)

    with pytest.raises(BackupError, match="integrity"):
        backup_service.create_backup("daily")

    backup_dir = backup_service.backup_dir
    assert not list(backup_dir.glob("cocoon-daily-*.sqlite3"))
    assert not list(backup_dir.glob(".*.tmp.sqlite3"))
    failed = backup_service.db.fetch_one(
        "SELECT integrity_ok,error FROM backups ORDER BY created_at DESC LIMIT 1"
    )
    assert failed is not None
    assert failed["integrity_ok"] == 0


def test_retention_never_deletes_last_known_good_copy(backup_service: BackupService) -> None:
    created = backup_service.create_backup("daily")

    backup_service.prune(daily_keep=0, monthly_keep=0)

    assert Path(created["path"]).is_file()
    assert backup_service.restore_check(created["path"]) is True


def test_retention_uses_creation_order_not_mutable_file_mtime(
    backup_service: BackupService,
) -> None:
    first = backup_service.create_backup("daily")
    future = time.time() + 365 * 24 * 60 * 60
    os.utime(first["path"], (future, future))
    time.sleep(0.002)
    second = backup_service.create_backup("daily")

    backup_service.prune(daily_keep=1)

    assert Path(second["path"]).is_file()
    assert not Path(first["path"]).exists()


def test_backup_copy_does_not_block_serving_writes(
    backup_service: BackupService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate a slow copy: while it runs, request-path writes must still
    # succeed because the backup runs on its own connection instead of
    # holding the serving lock.
    original = backup_service._copy_database

    def slow_copy(temporary: Path) -> None:
        time.sleep(0.3)
        original(temporary)

    monkeypatch.setattr(backup_service, "_copy_database", slow_copy)

    outcome: dict[str, object] = {}

    def run_backup() -> None:
        outcome["result"] = backup_service.create_backup("daily")

    worker = threading.Thread(target=run_backup)
    started = time.monotonic()
    worker.start()
    time.sleep(0.05)
    backup_service.db.execute(
        "UPDATE app_settings SET value_json=?, updated_at=? WHERE key=?",
        ('"during-backup"', 3, "fixture"),
    )
    write_elapsed = time.monotonic() - started
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert write_elapsed < 0.3
    assert backup_service.restore_check(outcome["result"]["path"]) is True
