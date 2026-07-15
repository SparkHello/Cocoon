"""Manual BiliLens backup and read-only restore-drill CLI.

Scheduled daily/monthly backups belong exclusively to the application process.
This helper reuses the same BackupService, filename format, registry, and SQLite
contract for explicit operator actions.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any


class MaintenanceError(RuntimeError):
    """Raised when an operation cannot be proven safe."""


def _readonly_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def integrity_check(path: Path) -> None:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise MaintenanceError(f"database does not exist: {path}")
    connection = sqlite3.connect(_readonly_uri(path), uri=True, timeout=10)
    try:
        rows = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
    finally:
        connection.close()
    if rows != ["ok"]:
        raise MaintenanceError(f"SQLite integrity_check failed: {'; '.join(rows[:10])}")


def _different_volume(source: Path, destination: Path) -> bool:
    source_drive = os.path.splitdrive(str(source.resolve()))[0].casefold()
    destination_drive = os.path.splitdrive(str(destination.resolve()))[0].casefold()
    return bool(source_drive and destination_drive and source_drive != destination_drive)


def create_backup(
    database: Path,
    backup_dir: Path,
    *,
    require_separate_volume: bool = False,
) -> dict[str, Any]:
    """Create one registered manual backup through the application service."""
    from backend.bililens.backup import BackupService
    from backend.bililens.db import Database

    database = database.expanduser().resolve()
    backup_dir = backup_dir.expanduser().resolve()
    if not database.is_file():
        raise MaintenanceError(f"source database does not exist: {database}")
    if require_separate_volume and not _different_volume(database, backup_dir):
        raise MaintenanceError(
            "backup directory must be on a different Windows volume; "
            "volume letters are only a proxy, so verify the devices physically"
        )

    db = Database(database)
    try:
        db.initialize()
        result = BackupService(db, backup_dir).create_backup("manual")
    finally:
        db.close()
    result["volume_check"] = "different-volume" if require_separate_volume else "operator-override"
    return result


def newest_backup(backup_dir: Path) -> Path:
    timestamp_pattern = re.compile(
        r"^bililens-(?:daily|monthly|manual)-(\d{8}-\d{6})-[^.]+\.sqlite3$"
    )

    def creation_key(path: Path) -> tuple[str, str]:
        match = timestamp_pattern.match(path.name)
        return (match.group(1) if match else "", path.name)

    candidates = sorted(
        (path for path in backup_dir.expanduser().glob("bililens-*.sqlite3") if path.is_file()),
        key=creation_key,
        reverse=True,
    )
    if not candidates:
        raise MaintenanceError(f"no application-format backup found in: {backup_dir}")
    return candidates[0]


def restore_check(path: Path, *, database: Path | None = None) -> dict[str, Any]:
    """Copy a snapshot to a temporary restore area and validate it read-only."""
    path = path.expanduser().resolve()
    integrity_check(path)
    with tempfile.TemporaryDirectory(prefix="bililens-restore-check-") as temporary_dir:
        restored = Path(temporary_dir) / "restored.sqlite3"
        shutil.copy2(path, restored)
        integrity_check(restored)
        connection = sqlite3.connect(_readonly_uri(restored), uri=True, timeout=10)
        try:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            object_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type IN ('table','index','view','trigger')"
                ).fetchone()[0]
            )
            schema_version: str | None = None
            if "schema_meta" in tables:
                required = {"feed_runs", "interaction_events", "preference_events", "backups"}
                missing = sorted(required - tables)
                if missing:
                    raise MaintenanceError(
                        f"restore drill is missing required BiliLens tables: {', '.join(missing)}"
                    )
                row = connection.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()
                schema_version = str(row[0]) if row else None
        finally:
            connection.close()

    registry_updated = False
    registry_warning: str | None = None
    if database is not None and database.expanduser().is_file():
        from backend.bililens.backup import BackupService
        from backend.bililens.db import Database

        live: Database | None = None
        try:
            live = Database(database.expanduser().resolve())
            live.initialize()
            registry_updated = BackupService(live, path.parent).restore_check(path)
        except Exception as exc:
            registry_warning = f"backup is valid but live registry update failed: {type(exc).__name__}"
        finally:
            if live is not None:
                live.close()

    return {
        "backup": str(path),
        "integrity": "ok",
        "objects": object_count,
        "schema_version": schema_version,
        "registry_updated": registry_updated,
        **({"warning": registry_warning} if registry_warning else {}),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    backup = commands.add_parser("backup", help="create one registered manual snapshot")
    backup.add_argument("--database", type=Path, required=True)
    backup.add_argument("--backup-dir", type=Path, required=True)
    backup.add_argument("--allow-same-volume", action="store_true")

    check = commands.add_parser("restore-check", help="run a temporary read-only restore drill")
    selection = check.add_mutually_exclusive_group(required=True)
    selection.add_argument("--backup", type=Path)
    selection.add_argument("--backup-dir", type=Path)
    check.add_argument("--database", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "backup":
            result = create_backup(
                args.database,
                args.backup_dir,
                require_separate_volume=not args.allow_same_volume,
            )
        else:
            selected = args.backup if args.backup else newest_backup(args.backup_dir)
            result = restore_check(selected, database=args.database)
    except Exception as exc:  # CLI boundary: return a stable, non-secret error.
        print(f"BiliLens maintenance failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
