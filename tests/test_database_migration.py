from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from backend.cocoon.db import SCHEMA_VERSION, Database
from backend.cocoon.preferences import PreferenceService, beta_confidence


def test_legacy_preference_events_gain_monotonic_sequence_without_reordering(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy-v2.sqlite3"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE preference_events (
            id TEXT PRIMARY KEY,
            preference_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at INTEGER NOT NULL,
            source TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            rollback_group TEXT,
            reverts_event_id TEXT,
            UNIQUE(reverts_event_id)
        );
        """
    )
    state = {
        "id": "pref-legacy",
        "polarity": "positive",
        "scope_type": "tag",
        "scope_value": "轻松",
        "condition_text": "",
        "exceptions_json": "[]",
        "weight": 0.7,
        "source": "stated",
        "alpha": 6.0,
        "beta": 2.0,
        "confidence": beta_confidence(6, 2),
        "evidence_count": 0.0,
        "lifecycle": "persistent",
        "active": 1,
        "shadow": 0,
        "consume_after_run": 0,
        "created_at": 1_700_000_000_000,
        "updated_at": 1_700_000_000_000,
    }
    # IDs are deliberately reverse-lexical. The legacy row insertion order is
    # the only valid tie-breaker for two causally ordered events in one ms.
    legacy.execute(
        "INSERT INTO preference_events VALUES(?,?,?,?,?,?,NULL,NULL)",
        (
            "pe_zz_created",
            "pref-legacy",
            "CREATED",
            1_700_000_000_000,
            "confirmed",
            json.dumps({"state": state}),
        ),
    )
    legacy.execute(
        "INSERT INTO preference_events VALUES(?,?,?,?,?,?,NULL,NULL)",
        (
            "pe_aa_evidence",
            "pref-legacy",
            "EVIDENCE_ADDED",
            1_700_000_000_000,
            "behavior",
            json.dumps(
                {"alpha_delta": 0.4, "beta_delta": 0.1, "evidence_weight": 0.5}
            ),
        ),
    )
    legacy.commit()
    legacy.close()

    database = Database(path)
    try:
        database.initialize()
        columns = {
            row["name"] for row in database.fetch_all("PRAGMA table_info(preference_events)")
        }
        events = database.fetch_all(
            "SELECT seq,id FROM preference_events ORDER BY occurred_at,seq"
        )
        projected = PreferenceService(database).rebuild()[0]
    finally:
        database.close()

    assert "seq" in columns
    assert [event["id"] for event in events] == ["pe_zz_created", "pe_aa_evidence"]
    assert [event["seq"] for event in events] == [1, 2]
    assert projected["alpha"] == pytest.approx(6.4)
    assert projected["beta"] == pytest.approx(2.1)
    assert projected["evidence_count"] == pytest.approx(0.5)

    check = sqlite3.connect(path)
    try:
        version = check.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()[0]
    finally:
        check.close()
    assert int(version) == SCHEMA_VERSION


def test_legacy_interactions_gain_verified_state_columns_without_losing_facts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy-interactions.sqlite3"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE interaction_events (
            id TEXT PRIMARY KEY,
            impression_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at INTEGER NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        );
        INSERT INTO interaction_events VALUES(
            'legacy-like','legacy-impression','LIKE',1700000000000,'{}'
        );
        """
    )
    legacy.commit()
    legacy.close()

    database = Database(path)
    try:
        database.initialize()
        columns = {
            row["name"] for row in database.fetch_all("PRAGMA table_info(interaction_events)")
        }
        row = database.fetch_one(
            "SELECT source,target,delta,verified,verification,dedupe_key,"
            "ingest_seq,ingested_at "
            "FROM interaction_events WHERE id='legacy-like'"
        )
    finally:
        database.close()

    assert {
        "source",
        "target",
        "delta",
        "verified",
        "verification",
        "dedupe_key",
        "ingest_seq",
        "ingested_at",
    } <= columns
    assert row == {
        "source": "local_explicit",
        "target": "",
        "delta": 1,
        "verified": 1,
        "verification": "local_explicit",
        "dedupe_key": None,
        "ingest_seq": 1,
        "ingested_at": 1_700_000_000_000,
    }


def test_v5_restart_never_upgrades_new_unverified_like(tmp_path: Path) -> None:
    path = tmp_path / "v5-unverified.sqlite3"
    database = Database(path)
    database.initialize()
    database.close()

    # Simulate a post-v5 caller that relies on safe schema defaults. A raw
    # connection intentionally bypasses the application's foreign-key checks so
    # this test can isolate migration provenance behavior.
    raw = sqlite3.connect(path)
    raw.execute(
        "INSERT INTO interaction_events"
        "(id,impression_id,event_type,occurred_at,metadata_json) VALUES(?,?,?,?,?)",
        ("v5-unverified", "missing-impression", "LIKE", 1_700_000_000_001, "{}"),
    )
    raw.execute(
        "INSERT INTO interaction_events"
        "(id,impression_id,event_type,occurred_at,source,metadata_json) VALUES(?,?,?,?,?,?)",
        (
            "v5-explicit-legacy-source",
            "missing-impression",
            "LIKE",
            1_700_000_000_002,
            "legacy_client",
            "{}",
        ),
    )
    raw.commit()
    raw.close()

    reopened = Database(path)
    try:
        reopened.initialize()
        rows = reopened.fetch_all(
            "SELECT id,source,verified,verification FROM interaction_events ORDER BY id"
        )
    finally:
        reopened.close()

    assert rows == [
        {
            "id": "v5-explicit-legacy-source",
            "source": "legacy_client",
            "verified": 0,
            "verification": "unverified",
        },
        {
            "id": "v5-unverified",
            "source": "unverified_client",
            "verified": 0,
            "verification": "unverified",
        },
    ]
