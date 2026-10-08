from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.cocoon.config import Settings
from backend.cocoon.main import create_app
from backend.cocoon.recommender import satisfaction_reward


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        database_path=tmp_path / "data" / "cocoon.sqlite3",
        fixture_path=ROOT / "backend" / "fixtures" / "candidates.json",
        static_dir=None,
        backup_dir=tmp_path / "backups",
    )
    application = create_app(settings)
    with TestClient(application) as client:
        yield client, application.state.services


def event(event_id: str, impression_id: str, event_type: str, metadata=None, at=None):
    return {
        "event_id": event_id,
        "impression_id": impression_id,
        "event_type": event_type,
        "client_ts": at or time.time_ns() // 1_000_000,
        "metadata": metadata or {},
    }


def candidate(client: TestClient):
    response = client.post("/api/feed-runs", json={"mode": "shadow", "limit": 1})
    assert response.status_code == 200
    return response.json()["candidates"][0]


def test_v7_watch_reward_contract() -> None:
    assert satisfaction_reward(20, 20) == 1
    assert satisfaction_reward(3600, 3600) == 1
    assert satisfaction_reward(1200, 3600) == pytest.approx(0.65 / 3 + 0.35)
    assert satisfaction_reward(1200, 0) == pytest.approx(0.35)
    assert satisfaction_reward(99999, 0) <= 0.35


def test_effective_source_priority_direct_override_and_policy_isolation(api) -> None:
    client, services = api
    item = candidate(client)
    impression_id = item["impression_id"]
    duration = int(item["video"]["duration"])
    now = time.time_ns() // 1_000_000
    initial = [
        event("serious", impression_id, "SERIOUS_IMPRESSION", {"visible_ms": 2000}, now),
        event(
            "auto-watch",
            impression_id,
            "WATCH",
            {
                "watch_seconds": duration,
                "duration": duration,
                "self_report": "auto_away",
                "signal_quality": 0.42,
                "attribution_confidence": 0.7,
            },
            now + 1,
        ),
    ]
    assert client.post("/api/events/batch", json={"events": initial}).json()["accepted"] == 2
    services.db.execute(
        "INSERT INTO watch_observations(id,source_observation_id,impression_id,bvid,cid,progress,"
        "duration,reward,attribution_confidence,ambiguous,observed_at,raw_json) "
        "VALUES(?,?,?,?,NULL,?,?,?,?,0,?,?)",
        (
            "history-watch",
            f"history:{item['video']['bvid']}:1:{now}",
            impression_id,
            item["video"]["bvid"],
            30,
            duration,
            satisfaction_reward(30, duration),
            0.8,
            now - 10_000,
            "{}",
        ),
    )
    services.events.rebuild_posteriors()
    projected = services.db.fetch_one(
        "SELECT * FROM effective_outcomes WHERE impression_id=?", (impression_id,)
    )
    assert projected and projected["watch_source"] == "history"
    assert projected["watch_seconds"] == 30

    correction = event(
        "correct-watch",
        impression_id,
        "WATCH",
        {
            "self_report": "correction",
            "supersedes": "auto-watch",
            "watch_seconds": duration // 2,
            "duration": duration,
        },
        now + 2,
    )
    assert client.post("/api/events/batch", json={"events": [correction]}).json()["accepted"] == 1
    projected = services.db.fetch_one(
        "SELECT * FROM effective_outcomes WHERE impression_id=?", (impression_id,)
    )
    assert projected and projected["watch_source"] == "correction"
    assert projected["training_weight"] == 1

    negative = event(
        "direct-negative",
        impression_id,
        "SATISFACTION",
        {"rating": "not_worth", "prompt_source": "test", "watch_observation_id": "correct-watch"},
        now + 3,
    )
    assert client.post("/api/events/batch", json={"events": [negative]}).json()["accepted"] == 1
    projected = services.db.fetch_one(
        "SELECT * FROM effective_outcomes WHERE impression_id=?", (impression_id,)
    )
    assert projected and projected["watch_reward"] > 0
    assert projected["effective_reward"] == 0
    assert projected["training_weight"] == 3
    satisfaction_before = services.db.fetch_all(
        "SELECT feature_key,alpha,beta,evidence_count FROM feature_posteriors ORDER BY feature_key"
    )

    for index, direction in enumerate(("more", "less", "block", "clear"), 4):
        result = client.post(
            "/api/events/batch",
            json={"events": [event(f"policy-{direction}", impression_id, "POLICY_FEEDBACK", {"direction": direction}, now + index)]},
        ).json()
        assert result["accepted"] == 1
    current = services.db.fetch_one(
        "SELECT direction FROM policy_feedback_current WHERE impression_id=?", (impression_id,)
    )
    assert current == {"direction": "clear"}
    assert services.db.fetch_all(
        "SELECT feature_key,alpha,beta,evidence_count FROM feature_posteriors ORDER BY feature_key"
    ) == satisfaction_before

    metrics = client.get("/api/metrics").json()
    assert metrics["satisfaction"]["worth_rate"] == 0
    assert metrics["satisfaction"]["rated"] == 1
    assert metrics["engagement"]["outcomes"] == 1
    assert metrics["engagement"]["coverage_rate"] == 1
    assert metrics["utility"]["score"] == 0

    snapshot = services.db.fetch_all(
        "SELECT feature_key,alpha,beta,evidence_count,updated_at FROM feature_posteriors ORDER BY feature_key"
    )
    services.events.rebuild_posteriors()
    assert services.db.fetch_all(
        "SELECT feature_key,alpha,beta,evidence_count,updated_at FROM feature_posteriors ORDER BY feature_key"
    ) == snapshot
    assert services.db.scalar(
        "SELECT COUNT(*) FROM watch_observations WHERE impression_id=?", (impression_id,)
    ) == 3


def test_v7_preference_rebase_is_idempotent(api) -> None:
    _client, services = api
    [preference_id] = services.preferences.create_from_actions(
        [{"polarity": "positive", "scope_type": "tag", "scope_value": "AI", "weight": 0.7}],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="declared",
    )
    before = services.db.fetch_one("SELECT alpha,beta FROM preferences_current WHERE id=?", (preference_id,))
    services.preferences.add_evidence(
        preference_id,
        reward=1,
        match_strength=1,
        signal_quality=1,
        evidence_id="legacy-duplicate",
    )
    services.db.execute("DELETE FROM app_settings WHERE key='outcome_projection_v7'")
    services.events.migrate_v7()
    after = services.db.fetch_one("SELECT alpha,beta FROM preferences_current WHERE id=?", (preference_id,))
    assert after == before
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=? AND event_type='EVIDENCE_REBASED'",
        (preference_id,),
    ) == 1
    services.events.migrate_v7()
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=? AND event_type='EVIDENCE_REBASED'",
        (preference_id,),
    ) == 1


def test_metrics_keep_direct_satisfaction_conditional_and_missing_days_empty(api) -> None:
    client, _services = api
    item = candidate(client)
    impression_id = item["impression_id"]
    now = time.time_ns() // 1_000_000
    result = client.post(
        "/api/events/batch",
        json={"events": [
            event("only-exposure", impression_id, "SERIOUS_IMPRESSION", {"visible_ms": 2000}, now),
        ]},
    ).json()
    assert result["accepted"] == 1
    metrics = client.get("/api/metrics").json()
    assert metrics["satisfaction"]["worth_rate"] is None
    assert metrics["satisfaction"]["daily"][0]["worth_rate"] is None
    assert metrics["engagement"]["average_watch_reward"] is None
    assert metrics["engagement"]["coverage_rate"] == 0
    assert metrics["utility"]["score"] == 0
