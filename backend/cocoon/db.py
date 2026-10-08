from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Iterable, Mapping, Sequence


SCHEMA_VERSION = 7

SCHEMA_SQL = r"""
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    bvid TEXT PRIMARY KEY,
    avid INTEGER,
    cid INTEGER,
    title TEXT NOT NULL,
    up_mid INTEGER,
    up_name TEXT NOT NULL DEFAULT '',
    duration INTEGER NOT NULL DEFAULT 0 CHECK(duration >= 0),
    tname TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    pubdate INTEGER,
    cover_url TEXT NOT NULL DEFAULT '',
    stat_json TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'manual',
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_cache (
    id TEXT PRIMARY KEY,
    bvid TEXT NOT NULL REFERENCES videos(bvid),
    source TEXT NOT NULL,
    official_position INTEGER,
    fetched_at INTEGER NOT NULL,
    expires_at INTEGER,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_candidate_cache_recent
    ON candidate_cache(fetched_at DESC);

CREATE TABLE IF NOT EXISTS candidate_filter_events (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    reason TEXT NOT NULL,
    item_json TEXT NOT NULL,
    occurred_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS feed_runs (
    id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    mode TEXT NOT NULL,
    seed INTEGER NOT NULL,
    algorithm_version TEXT NOT NULL,
    provider TEXT NOT NULL,
    candidate_count INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_feed_runs_created ON feed_runs(created_at DESC);

CREATE TABLE IF NOT EXISTS run_candidates (
    impression_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES feed_runs(id),
    bvid TEXT NOT NULL REFERENCES videos(bvid),
    position INTEGER NOT NULL,
    official_position INTEGER NOT NULL,
    source TEXT NOT NULL,
    ranker TEXT NOT NULL,
    base_score REAL NOT NULL,
    model_score REAL NOT NULL,
    final_score REAL NOT NULL,
    exploration INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(run_id, position)
);
CREATE INDEX IF NOT EXISTS idx_run_candidates_run ON run_candidates(run_id, position);
CREATE INDEX IF NOT EXISTS idx_run_candidates_bvid ON run_candidates(bvid);

-- One row is one immutable, qualified exposure. Additional viewport updates are
-- separate interaction events and never rewrite this fact.
CREATE TABLE IF NOT EXISTS impressions (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    run_id TEXT NOT NULL REFERENCES feed_runs(id),
    bvid TEXT NOT NULL REFERENCES videos(bvid),
    visible_ms INTEGER NOT NULL CHECK(visible_ms >= 1000),
    serious INTEGER NOT NULL DEFAULT 0,
    weak_negative_applied INTEGER NOT NULL DEFAULT 0,
    weak_click_applied INTEGER NOT NULL DEFAULT 0,
    occurred_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_impressions_run ON impressions(run_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_impressions_bvid ON impressions(bvid, occurred_at);

CREATE TABLE IF NOT EXISTS interaction_events (
    id TEXT PRIMARY KEY,
    impression_id TEXT NOT NULL REFERENCES run_candidates(impression_id),
    event_type TEXT NOT NULL,
    occurred_at INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'unverified_client',
    target TEXT NOT NULL DEFAULT '',
    delta INTEGER NOT NULL DEFAULT 1 CHECK(delta IN (-1, 1)),
    verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0, 1)),
    verification TEXT NOT NULL DEFAULT 'unverified',
    dedupe_key TEXT,
    ingest_seq INTEGER,
    ingested_at INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_interactions_impression
    ON interaction_events(impression_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_interactions_type
    ON interaction_events(event_type, occurred_at);

CREATE TABLE IF NOT EXISTS watch_observations (
    id TEXT PRIMARY KEY,
    source_observation_id TEXT UNIQUE,
    impression_id TEXT REFERENCES run_candidates(impression_id),
    bvid TEXT NOT NULL,
    cid INTEGER,
    progress INTEGER NOT NULL,
    duration INTEGER NOT NULL,
    reward REAL NOT NULL,
    attribution_confidence REAL NOT NULL,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    observed_at INTEGER NOT NULL,
    raw_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_watch_impression
    ON watch_observations(impression_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_watch_bvid ON watch_observations(bvid, observed_at);

CREATE TABLE IF NOT EXISTS feature_posteriors (
    feature_key TEXT PRIMARY KEY,
    alpha REAL NOT NULL,
    beta REAL NOT NULL,
    evidence_count REAL NOT NULL,
    updated_at INTEGER NOT NULL
);

-- v7 projections. Raw interaction/watch rows remain immutable facts; these
-- tables select exactly one current interpretation per impression.
CREATE TABLE IF NOT EXISTS effective_outcomes (
    impression_id TEXT PRIMARY KEY REFERENCES run_candidates(impression_id),
    watch_observation_id TEXT REFERENCES watch_observations(id),
    satisfaction_event_id TEXT REFERENCES interaction_events(id),
    watch_source TEXT,
    watch_seconds INTEGER,
    duration_seconds INTEGER,
    watch_reward REAL,
    satisfaction_rating TEXT CHECK(
        satisfaction_rating IS NULL OR satisfaction_rating IN ('worth','neutral','not_worth')
    ),
    satisfaction_reward REAL,
    effective_reward REAL NOT NULL,
    training_weight REAL NOT NULL,
    attribution_confidence REAL NOT NULL DEFAULT 1,
    signal_quality REAL NOT NULL DEFAULT 1,
    source_priority INTEGER NOT NULL DEFAULT 0,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    occurred_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_effective_outcomes_time
    ON effective_outcomes(occurred_at);

CREATE TABLE IF NOT EXISTS policy_feedback_current (
    impression_id TEXT PRIMARY KEY REFERENCES run_candidates(impression_id),
    event_id TEXT NOT NULL REFERENCES interaction_events(id),
    direction TEXT NOT NULL CHECK(direction IN ('more','less','block','clear')),
    occurred_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_policy_feedback_direction
    ON policy_feedback_current(direction, occurred_at);

CREATE TABLE IF NOT EXISTS policy_feature_posteriors (
    feature_key TEXT PRIMARY KEY,
    alpha REAL NOT NULL,
    beta REAL NOT NULL,
    evidence_count REAL NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS preference_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    preference_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    rollback_group TEXT,
    reverts_event_id TEXT,
    UNIQUE(reverts_event_id)
);
CREATE INDEX IF NOT EXISTS idx_pref_events_pref
    ON preference_events(preference_id, occurred_at, id);
CREATE INDEX IF NOT EXISTS idx_pref_events_time ON preference_events(occurred_at, id);

CREATE TABLE IF NOT EXISTS preference_evidence_keys (
    preference_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY(preference_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS preferences_current (
    id TEXT PRIMARY KEY,
    polarity TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    condition_text TEXT NOT NULL DEFAULT '',
    exceptions_json TEXT NOT NULL DEFAULT '[]',
    weight REAL NOT NULL,
    source TEXT NOT NULL,
    alpha REAL NOT NULL,
    beta REAL NOT NULL,
    confidence REAL NOT NULL,
    evidence_count REAL NOT NULL DEFAULT 0,
    lifecycle TEXT NOT NULL DEFAULT 'persistent',
    active INTEGER NOT NULL DEFAULT 1,
    shadow INTEGER NOT NULL DEFAULT 0,
    hard_filter INTEGER NOT NULL DEFAULT 0,
    consume_after_run INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_preferences_active
    ON preferences_current(active, confidence, weight);

CREATE TABLE IF NOT EXISTS instruction_drafts (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    lifecycle TEXT NOT NULL,
    parse_confidence REAL NOT NULL,
    needs_confirmation INTEGER NOT NULL,
    clarification TEXT,
    actions_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS instruction_preferences (
    instruction_id TEXT NOT NULL REFERENCES instruction_drafts(id),
    preference_id TEXT NOT NULL,
    PRIMARY KEY(instruction_id, preference_id)
);

CREATE TABLE IF NOT EXISTS pending_history_checks (
    id TEXT PRIMARY KEY,
    impression_id TEXT NOT NULL REFERENCES run_candidates(impression_id),
    due_at INTEGER NOT NULL,
    -- Immutable schedule slot (0..3) for this click's observation windows.
    -- Provider retries move `retries`/`due_at`, never this column: it is part
    -- of a UNIQUE key and settlement reads slot 3 as "the 24h window closed".
    attempt_index INTEGER NOT NULL,
    retries INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    completed_at INTEGER,
    UNIQUE(impression_id, attempt_index)
);
CREATE INDEX IF NOT EXISTS idx_history_checks_due
    ON pending_history_checks(status, due_at);

CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    scope_key TEXT NOT NULL,
    trigger_json TEXT NOT NULL,
    question TEXT NOT NULL,
    options_json TEXT NOT NULL,
    status TEXT NOT NULL,
    answer_json TEXT,
    extracted_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    asked_at INTEGER,
    answered_at INTEGER,
    ignored_count INTEGER NOT NULL DEFAULT 0,
    cooldown_until INTEGER
);
CREATE INDEX IF NOT EXISTS idx_questions_next
    ON questions(status, cooldown_until, created_at);
CREATE INDEX IF NOT EXISTS idx_questions_scope
    ON questions(scope_key, created_at DESC);

CREATE TABLE IF NOT EXISTS question_events (
    id TEXT PRIMARY KEY,
    question_id TEXT NOT NULL REFERENCES questions(id),
    event_type TEXT NOT NULL,
    occurred_at INTEGER NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS provider_circuit (
    provider TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    paused_until INTEGER,
    manual_probe_used INTEGER NOT NULL DEFAULT 0,
    last_code INTEGER,
    last_error TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_failures (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    code INTEGER,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    occurred_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_provider_failures_recent
    ON provider_failures(provider, occurred_at DESC);

CREATE TABLE IF NOT EXISTS outbound_actions (
    id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'disabled',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    integrity_ok INTEGER NOT NULL,
    restore_checked_at INTEGER,
    error TEXT
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""


class Database:
    """Small synchronized SQLite wrapper suited to the single-process service."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path,
            timeout=15,
            isolation_level=None,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._configure(self._connection)

    @staticmethod
    def _configure(connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA journal_mode=WAL")

    def initialize(self) -> None:
        with self._lock:
            self._migrate_legacy_preference_events()
            self._drop_legacy_preference_projection()
            self._connection.executescript(SCHEMA_SQL)
            self._ensure_runtime_columns()
            self._connection.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _drop_legacy_preference_projection(self) -> None:
        row = self._connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='preferences_current'"
        ).fetchone()
        if not row:
            return
        columns = {
            item[1] for item in self._connection.execute("PRAGMA table_info(preferences_current)")
        }
        if "hard_filter" not in columns or "UNIQUE(scope_type" in (row[0] or ""):
            self._connection.execute("DROP TABLE preferences_current")

    def _ensure_runtime_columns(self) -> None:
        impression_columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(impressions)").fetchall()
        }
        for column in ("weak_negative_applied", "weak_click_applied"):
            if column not in impression_columns:
                self._connection.execute(
                    f"ALTER TABLE impressions ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                )

        history_check_columns = {
            row[1]
            for row in self._connection.execute(
                "PRAGMA table_info(pending_history_checks)"
            ).fetchall()
        }
        if "retries" not in history_check_columns:
            # Provider retries used to increment attempt_index, which collides
            # with UNIQUE(impression_id, attempt_index) and blurs the schedule
            # slot settlement depends on. Count retries separately.
            self._connection.execute(
                "ALTER TABLE pending_history_checks "
                "ADD COLUMN retries INTEGER NOT NULL DEFAULT 0"
            )

        interaction_columns = {
            row[1]
            for row in self._connection.execute(
                "PRAGMA table_info(interaction_events)"
            ).fetchall()
        }
        additions = {
            "source": "TEXT NOT NULL DEFAULT 'legacy_client'",
            "target": "TEXT NOT NULL DEFAULT ''",
            "delta": "INTEGER NOT NULL DEFAULT 1",
            "verified": "INTEGER NOT NULL DEFAULT 0",
            "verification": "TEXT NOT NULL DEFAULT 'unverified'",
            "dedupe_key": "TEXT",
            "ingest_seq": "INTEGER",
            "ingested_at": "INTEGER NOT NULL DEFAULT 0",
        }
        provenance_columns = {
            "source", "target", "delta", "verified", "verification", "dedupe_key", "ingested_at"
        }
        migrating_legacy_interactions = any(
            column not in interaction_columns for column in provenance_columns
        )
        for column, definition in additions.items():
            if column not in interaction_columns:
                self._connection.execute(
                    f"ALTER TABLE interaction_events ADD COLUMN {column} {definition}"
                )

        if migrating_legacy_interactions:
            # Only facts that actually predate the provenance columns inherit the
            # former local-feedback semantics. Re-running initialize on a v5 DB
            # must never upgrade a newly written unverified row to trusted.
            self._connection.execute(
                "UPDATE interaction_events SET source=CASE "
                "WHEN event_type IN ('LIKE','DISLIKE','LESS') THEN 'local_explicit' "
                "WHEN event_type='WATCH' THEN 'client_watch' "
                "WHEN event_type LIKE 'WEAK_%' THEN 'system' ELSE 'legacy_client' END "
                "WHERE source='legacy_client'"
            )
            self._connection.execute(
                "UPDATE interaction_events SET verified=1,verification='local_explicit' "
                "WHERE source='local_explicit' AND verification='unverified'"
            )
            self._connection.execute(
                "UPDATE interaction_events SET target=COALESCE(("
                "SELECT 'video:' || r.bvid FROM run_candidates r "
                "WHERE r.impression_id=interaction_events.impression_id), '') "
                "WHERE target=''"
            )
            self._connection.execute(
                "UPDATE interaction_events SET ingested_at=occurred_at WHERE ingested_at=0"
            )
        # v6 freezes the causal append order explicitly. rowid is used exactly
        # once during migration; replay never depends on it afterward.
        self._connection.execute(
            "UPDATE interaction_events SET ingest_seq=rowid WHERE ingest_seq IS NULL"
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_interactions_dedupe "
            "ON interaction_events(dedupe_key) WHERE dedupe_key IS NOT NULL"
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_interactions_verified_type "
            "ON interaction_events(verified,event_type,occurred_at)"
        )
        self._connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_interactions_ingest_seq "
            "ON interaction_events(ingest_seq) WHERE ingest_seq IS NOT NULL"
        )

    def _migrate_legacy_preference_events(self) -> None:
        exists = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='preference_events'"
        ).fetchone()
        if not exists:
            return
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(preference_events)").fetchall()
        }
        if "seq" in columns:
            return
        self._connection.executescript(
            """
            BEGIN IMMEDIATE;
            ALTER TABLE preference_events RENAME TO preference_events_legacy;
            CREATE TABLE preference_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                preference_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at INTEGER NOT NULL,
                source TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                rollback_group TEXT,
                reverts_event_id TEXT,
                UNIQUE(reverts_event_id)
            );
            INSERT INTO preference_events(
                id,preference_id,event_type,occurred_at,source,payload_json,
                rollback_group,reverts_event_id
            )
            SELECT id,preference_id,event_type,occurred_at,source,payload_json,
                   rollback_group,reverts_event_id
            FROM preference_events_legacy
            ORDER BY occurred_at,rowid;
            DROP TABLE preference_events_legacy;
            COMMIT;
            """
        )

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Generator[sqlite3.Connection, None, None]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield self._connection
            except BaseException:
                self._connection.rollback()
                raise
            else:
                self._connection.commit()

    def execute(self, sql: str, parameters: Sequence[Any] | Mapping[str, Any] = ()) -> int:
        with self.transaction() as connection:
            cursor = connection.execute(sql, parameters)
            return cursor.rowcount

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        with self.transaction() as connection:
            cursor = connection.executemany(sql, rows)
            return cursor.rowcount

    def fetch_one(
        self, sql: str, parameters: Sequence[Any] | Mapping[str, Any] = ()
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(sql, parameters).fetchone()
            return dict(row) if row else None

    def fetch_all(
        self, sql: str, parameters: Sequence[Any] | Mapping[str, Any] = ()
    ) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._connection.execute(sql, parameters).fetchall()]

    def scalar(self, sql: str, parameters: Sequence[Any] | Mapping[str, Any] = ()) -> Any:
        with self._lock:
            row = self._connection.execute(sql, parameters).fetchone()
            return row[0] if row else None

    def integrity_check(self) -> bool:
        return self.scalar("PRAGMA integrity_check") == "ok"

    @property
    def connection(self) -> sqlite3.Connection:
        """Exposed for SQLite-native backup/VACUUM operations; callers must take lock."""
        return self._connection

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def close(self) -> None:
        with self._lock:
            self._connection.close()
