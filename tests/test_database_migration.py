from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from backend.bililens.db import SCHEMA_VERSION, Database
from backend.bililens.preferences import PreferenceService, beta_confidence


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
