from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from backend.bililens.db import Database
from scripts.db_maintenance import (
    MaintenanceError,
    create_backup,
    newest_backup,
    restore_check,
)


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "db_maintenance.py"


def _database(path: Path) -> None:
    database = Database(path)
    database.initialize()
    database.execute(
        "INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?)",
        ("fixture", '"before-backup"', 1),
    )
    database.close()


def test_manual_backup_uses_application_format_registry_and_restore_drill(tmp_path: Path) -> None:
    database = tmp_path / "live" / "bililens.sqlite3"
    backup_dir = tmp_path / "backups"
    _database(database)

    result = create_backup(database, backup_dir)
    backup = Path(result["path"])
    live = sqlite3.connect(database)
    try:
        registered = live.execute(
            "SELECT kind,integrity_ok FROM backups WHERE path=?", (str(backup),)
        ).fetchone()
        live.execute(
            "UPDATE app_settings SET value_json='\"after-backup\"',updated_at=2 WHERE key='fixture'"
        )
        live.commit()
    finally:
        live.close()

    before_mtime = backup.stat().st_mtime_ns
    check = restore_check(backup, database=database)
    after_mtime = backup.stat().st_mtime_ns
    snapshot = sqlite3.connect(f"{backup.resolve().as_uri()}?mode=ro", uri=True)
    try:
        stored = snapshot.execute(
            "SELECT value_json FROM app_settings WHERE key='fixture'"
        ).fetchone()[0]
    finally:
        snapshot.close()

    assert backup.name.startswith("bililens-manual-")
    assert backup.suffix == ".sqlite3"
    assert result["kind"] == "manual"
    assert registered == ("manual", 1)
    assert check["integrity"] == "ok"
    assert check["schema_version"] is not None
    assert check["registry_updated"] is True
    assert stored == '"before-backup"'
    assert before_mtime == after_mtime
    assert newest_backup(backup_dir) == backup
    assert not list(backup_dir.glob(".*.tmp.sqlite3"))


def test_restore_check_rejects_corrupt_input(tmp_path: Path) -> None:
    corrupt = tmp_path / "bililens-manual-corrupt.sqlite3"
    corrupt.write_bytes(b"not a sqlite database")

    with pytest.raises((MaintenanceError, sqlite3.DatabaseError)):
        restore_check(corrupt)


def test_newest_backup_uses_embedded_creation_time_across_kinds(tmp_path: Path) -> None:
    older = tmp_path / "bililens-monthly-20260131-034000-aaaaaaaa.sqlite3"
    newer = tmp_path / "bililens-manual-20260715-120000-bbbbbbbb.sqlite3"
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    future = 4_102_444_800
    os.utime(older, (future, future))

    assert newest_backup(tmp_path) == newer


def test_cli_exit_codes_cover_volume_guard_backup_restore_and_corruption(tmp_path: Path) -> None:
    database = tmp_path / "live.sqlite3"
    backup_dir = tmp_path / "backups"
    _database(database)
    base = [sys.executable, str(CLI)]

    rejected = subprocess.run(
        [*base, "backup", "--database", str(database), "--backup-dir", str(backup_dir)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode == 1
    assert "different Windows volume" in rejected.stderr

    created = subprocess.run(
        [
            *base,
            "backup",
            "--database",
            str(database),
            "--backup-dir",
            str(backup_dir),
            "--allow-same-volume",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert created.returncode == 0, created.stderr
    payload = json.loads(created.stdout.strip().splitlines()[-1])
    backup = Path(payload["path"])
    assert backup.suffix == ".sqlite3"

    checked = subprocess.run(
        [
            *base,
            "restore-check",
            "--backup",
            str(backup),
            "--database",
            str(database),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr
    assert json.loads(checked.stdout)["integrity"] == "ok"

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"broken")
    failed_check = subprocess.run(
        [*base, "restore-check", "--backup", str(corrupt)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed_check.returncode == 1


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell operator scripts are Windows-only")
def test_powershell_backup_and_restore_wrappers_execute_from_another_directory(
    tmp_path: Path,
) -> None:
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("Windows PowerShell is unavailable")
    database = tmp_path / "live.sqlite3"
    backup_dir = tmp_path / "backups"
    _database(database)

    backup = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "scripts" / "backup.ps1"),
            "-DatabasePath",
            str(database),
            "-BackupDir",
            str(backup_dir),
            "-AllowSameVolume",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    snapshot = newest_backup(backup_dir)

    checked = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "scripts" / "restore-check.ps1"),
            "-Backup",
            str(snapshot),
            "-DatabasePath",
            str(database),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert checked.returncode == 0, checked.stderr
    assert '"integrity": "ok"' in checked.stdout
