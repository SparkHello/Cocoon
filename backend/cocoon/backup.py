from __future__ import annotations

import calendar
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import SHANGHAI
from .db import Database
from .db import SCHEMA_VERSION
from .util import new_id, now_ms


class BackupError(RuntimeError):
    pass


class BackupService:
    def __init__(self, db: Database, backup_dir: str | Path):
        self.db = db
        self.backup_dir = Path(backup_dir).resolve()

    @staticmethod
    def _integrity(path: Path) -> bool:
        uri = f"file:{path.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=10)
        try:
            result = connection.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                return False
            version = connection.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            if not version or int(version[0]) > SCHEMA_VERSION:
                return False
            core_tables = {
                "feed_runs", "run_candidates", "impressions", "interaction_events",
                "watch_observations", "preference_events",
            }
            present = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if not core_tables.issubset(present):
                return False
            for table in core_tables:
                connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            return True
        except (sqlite3.DatabaseError, ValueError):
            return False
        finally:
            connection.close()

    def _copy_database(self, temporary: Path) -> None:
        if self.db.path == ":memory:":
            # In-memory databases can only be copied through their own
            # connection, which requires the serving lock (test-only path).
            with self.db.lock:
                self.db.connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
                self.db.connection.execute("VACUUM INTO ?", (str(temporary),))
            return
        # A dedicated connection copies a file database without holding the
        # serving lock: in WAL mode a reader never blocks writers, so request
        # handlers keep running for the whole duration of the nightly backup.
        source = sqlite3.connect(self.db.path, timeout=30, isolation_level=None)
        try:
            source.execute("PRAGMA busy_timeout=30000")
            source.execute("PRAGMA wal_checkpoint(PASSIVE)")
            source.execute("VACUUM INTO ?", (str(temporary),))
        finally:
            source.close()

    def create_backup(self, kind: str = "daily") -> dict[str, Any]:
        if kind not in {"daily", "monthly", "manual"}:
            raise ValueError("kind must be daily, monthly, or manual")
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(SHANGHAI)
        backup_id = new_id("backup")
        stem = f"cocoon-{kind}-{timestamp:%Y%m%d-%H%M%S}-{backup_id[-8:]}"
        temporary = (self.backup_dir / f".{stem}.tmp.sqlite3").resolve()
        final = (self.backup_dir / f"{stem}.sqlite3").resolve()
        if temporary.parent != self.backup_dir or final.parent != self.backup_dir:
            raise BackupError("backup path escaped configured directory")
        if temporary.exists():
            temporary.unlink()
        if final.exists():
            raise BackupError("refusing to overwrite an existing backup")
        try:
            self._copy_database(temporary)
            if not self._integrity(temporary):
                raise BackupError("backup integrity check failed")
            temporary.replace(final)
            self.db.execute(
                "INSERT INTO backups(id,path,kind,created_at,integrity_ok,error) VALUES(?,?,?,?,1,NULL)",
                (backup_id, str(final), kind, now_ms()),
            )
            result = {"id": backup_id, "path": str(final), "kind": kind, "integrity_ok": True}
        except Exception as exc:
            if temporary.exists() and temporary.parent == self.backup_dir:
                temporary.unlink()
            self.db.execute(
                "INSERT INTO backups(id,path,kind,created_at,integrity_ok,error) VALUES(?,?,?,?,0,?) "
                "ON CONFLICT(id) DO UPDATE SET error=excluded.error",
                (backup_id, str(final), kind, now_ms(), str(exc)[:500]),
            )
            if isinstance(exc, BackupError):
                raise
            raise BackupError("unable to create SQLite backup") from exc
        try:
            self.prune(protected=final)
        except OSError as exc:
            self.db.execute(
                "UPDATE backups SET error=? WHERE id=?",
                (f"backup published; retention prune failed: {exc}"[:500], backup_id),
            )
            result["warning"] = "retention prune failed"
        return result

    def restore_check(self, path: str | Path | None = None) -> bool:
        if path is None:
            row = self.db.fetch_one(
                "SELECT id,path FROM backups WHERE integrity_ok=1 ORDER BY created_at DESC LIMIT 1"
            )
            if not row:
                return False
            backup_id, selected = row["id"], Path(row["path"])
        else:
            selected = Path(path).resolve()
            row = self.db.fetch_one("SELECT id FROM backups WHERE path=?", (str(selected),))
            backup_id = row["id"] if row else None
        okay = selected.exists() and self._integrity(selected)
        if backup_id:
            self.db.execute(
                "UPDATE backups SET restore_checked_at=?, integrity_ok=? WHERE id=?",
                (now_ms(), int(okay), backup_id),
            )
        return okay

    def prune(
        self,
        daily_keep: int = 30,
        monthly_keep: int = 12,
        manual_keep: int = 10,
        *,
        protected: Path | None = None,
    ) -> None:
        for kind, keep in (
            ("daily", daily_keep),
            ("monthly", monthly_keep),
            ("manual", manual_keep),
        ):
            keep = max(1, keep)
            rows = self.db.fetch_all(
                "SELECT id,path FROM backups WHERE kind=? AND integrity_ok=1 "
                "ORDER BY created_at DESC,rowid DESC",
                (kind,),
            )
            for row in rows[keep:]:
                resolved = Path(row["path"]).resolve()
                if resolved.parent != self.backup_dir or resolved == protected:
                    continue
                if resolved.exists():
                    resolved.unlink()
                self.db.execute("DELETE FROM backups WHERE id=?", (row["id"],))
        # Failed-backup registry rows are diagnostics, not archives; keep a
        # month of them so a persistently failing job cannot grow the table.
        self.db.execute(
            "DELETE FROM backups WHERE integrity_ok=0 AND created_at<?",
            (now_ms() - 30 * 86_400_000,),
        )

    def ensure_monthly_backup(self) -> dict[str, Any] | None:
        now = datetime.now(SHANGHAI)
        _, last_day = calendar.monthrange(now.year, now.month)
        if now.day != last_day:
            return None
        prefix = f"cocoon-monthly-{now:%Y%m}"
        if any(self.backup_dir.glob(f"{prefix}*.sqlite3")):
            return None
        result = self.create_backup("monthly")
        self.restore_check(result["path"])
        return result
