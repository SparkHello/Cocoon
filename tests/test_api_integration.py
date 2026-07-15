from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.bililens.config import Settings
from backend.bililens.main import create_app
from backend.bililens.recommender import satisfaction_reward


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        database_path=tmp_path / "data" / "bililens.sqlite3",
        fixture_path=ROOT / "backend" / "fixtures" / "candidates.json",
        static_dir=None,
        backup_dir=tmp_path / "backups",
    )
    application = create_app(settings)
    with TestClient(application) as client:
        yield client, application.state.services


def _feed(
    client: TestClient, *, limit: int = 12, mode: str = "shadow"
) -> dict[str, object]:
    response = client.post("/api/feed-runs", json={"mode": mode, "limit": limit})
    assert response.status_code == 200, response.text
    return response.json()


def _event(
    event_id: str,
    impression_id: str,
    event_type: str,
    *,
    client_ts: int,
    metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "event_id": event_id,
        "impression_id": impression_id,
        "event_type": event_type,
        "client_ts": client_ts,
        "metadata": metadata or {},
    }


def test_fixture_feed_exposure_upgrade_and_event_idempotency(api) -> None:
    client, services = api
    feed = _feed(client)
    assert feed["mode"] == "shadow"
    assert feed["provider"]["name"] == "fixture"
    assert len(feed["candidates"]) == 12
    refreshed = client.get(f"/api/feed-runs/{feed['run_id']}/candidates")
    assert refreshed.status_code == 200
    assert len(refreshed.json()["candidates"]) == 12
    impression_id = feed["candidates"][0]["impression_id"]
    now = time.time_ns() // 1_000_000

    first = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "event-exposure-1s",
                    impression_id,
                    "IMPRESSION",
                    client_ts=now,
                    metadata={"visible_ms": 1_000, "max_ratio": 0.75, "page_active_ms": 1_000},
                )
            ]
        },
    ).json()
    serious_event = _event(
        "event-exposure-2s",
        impression_id,
        "SERIOUS_IMPRESSION",
        client_ts=now + 1_000,
        metadata={"visible_ms": 2_000, "max_ratio": 0.8, "page_active_ms": 2_000},
    )
    upgraded = client.post("/api/events/batch", json={"events": [serious_event]}).json()
    duplicate_upgrade = client.post(
        "/api/events/batch", json={"events": [serious_event]}
    ).json()

    assert first == {"accepted": 1, "duplicates": 0, "errors": []}
    assert upgraded == {"accepted": 1, "duplicates": 0, "errors": []}
    assert duplicate_upgrade == {"accepted": 0, "duplicates": 1, "errors": []}
    impression = services.db.fetch_one("SELECT * FROM impressions WHERE id=?", (impression_id,))
    assert impression is not None
    assert impression["visible_ms"] == 2_000
    assert impression["serious"] == 1
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE impression_id=? "
        "AND event_type='SERIOUS_IMPRESSION'",
        (impression_id,),
    ) == 1

    click = _event("event-click-once", impression_id, "CLICK", client_ts=now + 2_000)
    click_result = client.post(
        "/api/events/batch", json={"events": [click, click]}
    ).json()
    assert click_result == {"accepted": 1, "duplicates": 1, "errors": []}
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE id='event-click-once'"
    ) == 1
    assert services.db.scalar(
        "SELECT COUNT(*) FROM pending_history_checks WHERE impression_id=?",
        (impression_id,),
    ) == 4


def test_manual_candidate_is_available_to_the_next_feed(api) -> None:
    client, _services = api
    bvid = "BV1234567890"
    imported = client.post(
        "/api/candidates/manual",
        json={
            "items": [
                {
                    "bvid": bvid,
                    "title": "手动加入的测试视频",
                    "up_name": "本地候选",
                    "duration": 180,
                    "tname": "单机游戏",
                    "tags": ["手动候选"],
                }
            ]
        },
    )
    assert imported.status_code == 200
    assert imported.json() == {"imported": 1, "bvids": [bvid]}

    feed = _feed(client, limit=24)

    assert bvid in {candidate["video"]["bvid"] for candidate in feed["candidates"]}


def test_metrics_use_latest_watch_once_per_impression(api) -> None:
    client, services = api
    feed = _feed(client, limit=1)
    candidate = feed["candidates"][0]
    impression_id = candidate["impression_id"]
    duration = candidate["video"]["duration"]
    now = time.time_ns() // 1_000_000
    events = [
        _event(
            "event-metric-exposure",
            impression_id,
            "IMPRESSION",
            client_ts=now,
            metadata={"visible_ms": 1_000},
        ),
        _event(
            "event-watch-early",
            impression_id,
            "WATCH",
            client_ts=now + 1_000,
            metadata={"watch_seconds": 10, "duration": duration},
        ),
        _event(
            "event-watch-latest",
            impression_id,
            "WATCH",
            client_ts=now + 2_000,
            metadata={"watch_seconds": 120, "duration": duration},
        ),
    ]
    ingest = client.post("/api/events/batch", json={"events": events})
    assert ingest.status_code == 200
    assert ingest.json() == {"accepted": 3, "duplicates": 0, "errors": []}
    assert services.db.scalar(
        "SELECT COUNT(*) FROM watch_observations WHERE impression_id=?", (impression_id,)
    ) == 2

    metrics = client.get("/api/metrics?days=30")
    assert metrics.status_code == 200
    payload = metrics.json()
    assert payload["effective_impressions"] == 1
    assert payload["attributed_watches"] == 1
    assert payload["interleaving"]["samples"] == 0
    assert payload["average_reward"] == pytest.approx(
        satisfaction_reward(120, duration)
    )


def test_cloud_switch_requires_credential_and_persists_only_boolean(api) -> None:
    client, services = api

    missing = client.post(
        "/api/system/cloud-settings",
        json={"deepseek_enabled": True, "kimi_enabled": False},
    )
    assert missing.status_code == 409

    class FakeCredentials:
        def get(self, name: str) -> str | None:
            return "test-secret-that-must-not-be-persisted" if name == "deepseek_api_key" else None

    services.deepseek._credential_store = FakeCredentials()
    enabled = client.post(
        "/api/system/cloud-settings",
        json={"deepseek_enabled": True, "kimi_enabled": False},
    )
    assert enabled.status_code == 200
    assert enabled.json()["deepseek_enabled"] is True
    assert services.deepseek.client.headers["Authorization"].startswith("Bearer ")
    stored = services.db.scalar(
        "SELECT value_json FROM app_settings WHERE key='cloud.deepseek.enabled'"
    )
    assert stored == "true"
    assert "test-secret" not in str(
        services.db.scalar("SELECT group_concat(value_json) FROM app_settings")
    )

    disabled = client.post(
        "/api/system/cloud-settings",
        json={"deepseek_enabled": False, "kimi_enabled": False},
    )
    assert disabled.status_code == 200
    assert "Authorization" not in services.deepseek.client.headers


def test_feature_posteriors_rebuild_from_immutable_behavior_facts(api) -> None:
    client, services = api
    feed = _feed(client, limit=1)
    candidate = feed["candidates"][0]
    impression_id = candidate["impression_id"]
    now = time.time_ns() // 1_000_000
    response = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event("rebuild-like", impression_id, "LIKE", client_ts=now),
                _event(
                    "rebuild-watch",
                    impression_id,
                    "WATCH",
                    client_ts=now + 1,
                    metadata={"watch_seconds": 60, "duration": candidate["video"]["duration"]},
                ),
            ]
        },
    )
    assert response.status_code == 200
    before = {
        row["feature_key"]: (row["alpha"], row["beta"], row["evidence_count"])
        for row in services.db.fetch_all("SELECT * FROM feature_posteriors")
    }
    services.db.execute("DELETE FROM feature_posteriors")

    assert services.events.rebuild_posteriors() == 2
    after = {
        row["feature_key"]: (row["alpha"], row["beta"], row["evidence_count"])
        for row in services.db.fetch_all("SELECT * FROM feature_posteriors")
    }
    assert after == pytest.approx(before)


def test_interleaving_metrics_count_real_interleaved_samples(api) -> None:
    client, _services = api
    feed = _feed(client, limit=1, mode="interleaving")
    assert feed["mode"] == "interleaving"
    candidate = feed["candidates"][0]
    impression_id = candidate["impression_id"]
    duration = candidate["video"]["duration"]
    now = time.time_ns() // 1_000_000
    events = [
        _event(
            "event-interleaving-exposure",
            impression_id,
            "IMPRESSION",
            client_ts=now,
            metadata={"visible_ms": 1_000},
        ),
        _event(
            "event-interleaving-watch",
            impression_id,
            "WATCH",
            client_ts=now + 1_000,
            metadata={"watch_seconds": 120, "duration": duration},
        ),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json() == {
        "accepted": 2,
        "duplicates": 0,
        "errors": [],
    }

    payload = client.get("/api/metrics?days=30").json()
    assert payload["attributed_watches"] == 1
    assert payload["interleaving"]["samples"] == 1
    assert payload["interleaving_samples"] == 1


def test_event_retry_is_atomic_when_preference_projection_fails_once(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, services = api
    feed = _feed(client, limit=1)
    impression_id = feed["candidates"][0]["impression_id"]
    [preference_id] = services.preferences.create_from_actions(
        [
            {
                "polarity": "positive",
                "scope_type": "tag",
                "scope_value": "MC生存",
                "condition": "",
                "exceptions": [],
                "weight": 0.7,
            }
        ],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="instruction-retry-test",
    )
    original = services.preferences.add_evidence_in_transaction
    attempts = 0

    def fail_once(connection, target_preference_id, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("injected projection failure")
        return original(connection, target_preference_id, **kwargs)

    monkeypatch.setattr(services.preferences, "add_evidence_in_transaction", fail_once)
    event = _event(
        "event-atomic-retry",
        impression_id,
        "LIKE",
        client_ts=time.time_ns() // 1_000_000,
    )

    failed = client.post("/api/events/batch", json={"events": [event]}).json()
    assert failed["accepted"] == 0
    assert failed["duplicates"] == 0
    assert failed["errors"][0]["event_id"] == "event-atomic-retry"
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE id='event-atomic-retry'"
    ) == 0

    retried = client.post("/api/events/batch", json={"events": [event]}).json()
    duplicate = client.post("/api/events/batch", json={"events": [event]}).json()
    assert retried == {"accepted": 1, "duplicates": 0, "errors": []}
    assert duplicate == {"accepted": 0, "duplicates": 1, "errors": []}
    current = services.db.fetch_one(
        "SELECT alpha,beta,evidence_count FROM preferences_current WHERE id=?",
        (preference_id,),
    )
    assert current is not None
    assert current["alpha"] == pytest.approx(9.0)
    assert current["beta"] == pytest.approx(2.0)
    assert current["evidence_count"] == pytest.approx(3.0)
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=? "
        "AND event_type='EVIDENCE_ADDED'",
        (preference_id,),
    ) == 1


def test_instruction_confirm_and_token_guarded_rollback(api) -> None:
    client, services = api
    parsed_response = client.post(
        "/api/instructions/parse", json={"text": "我不喜欢太肝的 MC"}
    )
    assert parsed_response.status_code == 200
    parsed = parsed_response.json()
    assert parsed["lifecycle"] == "persistent"
    assert parsed["needs_confirmation"] is True
    assert 0 <= parsed["parse_confidence"] <= 1

    confirmed_response = client.post(
        "/api/instructions/confirm",
        json={"instruction_id": parsed["instruction_id"], "confirmed": True},
    )
    assert confirmed_response.status_code == 200
    confirmed = confirmed_response.json()
    assert confirmed["status"] == "applied"
    [preference_id] = confirmed["preference_ids"]
    created_at = int(
        services.db.scalar(
            "SELECT occurred_at FROM preference_events "
            "WHERE preference_id=? AND event_type='CREATED'",
            (preference_id,),
        )
    )

    preview_response = client.post(
        "/api/preferences/rollback-preview", json={"target_at": created_at - 1}
    )
    assert preview_response.status_code == 200
    preview = preview_response.json()
    assert preview["changes"]

    rejected = client.post(
        "/api/preferences/rollback",
        json={"target_at": created_at - 1, "preview_token": "x" * 64},
    )
    assert rejected.status_code == 409

    rolled_back = client.post(
        "/api/preferences/rollback",
        json={
            "target_at": created_at - 1,
            "preview_token": preview["preview_token"],
        },
    )
    assert rolled_back.status_code == 200, rolled_back.text
    assert rolled_back.json()["items"] == []
    assert client.get("/api/preferences").json()["items"] == []
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=?",
        (preference_id,),
    ) == 2
