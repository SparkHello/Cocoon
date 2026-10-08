from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.cocoon.config import Settings
from backend.cocoon.main import create_app
from backend.cocoon.recommender import position_weight_factor, satisfaction_reward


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
            "SERIOUS_IMPRESSION",
            client_ts=now,
            metadata={"visible_ms": 2_000},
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
            "SERIOUS_IMPRESSION",
            client_ts=now,
            metadata={"visible_ms": 2_000},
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


def test_watch_signal_quality_scales_posterior_evidence(api) -> None:
    client, services = api
    feed = _feed(client, limit=2)
    first, second = feed["candidates"][0], feed["candidates"][1]
    now = time.time_ns() // 1_000_000
    events = [
        _event(
            "watch-manual-report",
            first["impression_id"],
            "WATCH",
            client_ts=now,
            metadata={"watch_seconds": 60, "duration": first["video"]["duration"]},
        ),
        _event(
            "watch-auto-away",
            second["impression_id"],
            "WATCH",
            client_ts=now + 1,
            metadata={
                "watch_seconds": 60,
                "duration": second["video"]["duration"],
                "self_report": "auto_away",
                "signal_quality": 0.6,
                "attribution_confidence": 0.7,
            },
        ),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json() == {
        "accepted": 2,
        "duplicates": 0,
        "errors": [],
    }

    def global_evidence() -> float:
        row = services.db.fetch_one(
            "SELECT evidence_count FROM feature_posteriors WHERE feature_key='global'"
        )
        assert row is not None
        return float(row["evidence_count"])

    # Position debias applies on top of signal quality: the self-report sits at
    # position 0 (factor 1.0), the away estimate at position 1 (IPS uplift).
    expected = 1.0 * position_weight_factor(
        "WATCH", first["position"]
    ) + 0.6 * 0.7 * position_weight_factor("WATCH", second["position"])
    assert global_evidence() == pytest.approx(expected)
    assert services.events.rebuild_posteriors() == 2
    assert global_evidence() == pytest.approx(expected)
    stored_confidence = services.db.scalar(
        "SELECT attribution_confidence FROM watch_observations WHERE source_observation_id='watch-auto-away'"
    )
    assert stored_confidence == pytest.approx(0.7)


def test_history_watch_precision_beats_later_client_estimate(api) -> None:
    client, services = api
    feed = _feed(client, limit=1)
    candidate = feed["candidates"][0]
    impression_id = candidate["impression_id"]
    duration = candidate["video"]["duration"]
    now = time.time_ns() // 1_000_000

    events = [
        _event(
            "precedence-exposure",
            impression_id,
            "SERIOUS_IMPRESSION",
            client_ts=now,
            metadata={"visible_ms": 2_000},
        ),
        _event(
            "precedence-estimate",
            impression_id,
            "WATCH",
            client_ts=now + 600_000,
            metadata={
                "watch_seconds": duration,
                "duration": duration,
                "self_report": "auto_away",
                "signal_quality": 0.45,
            },
        ),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json() == {
        "accepted": 2,
        "duplicates": 0,
        "errors": [],
    }

    services.db.execute(
        "INSERT INTO watch_observations(id,source_observation_id,impression_id,bvid,cid,progress,"
        "duration,reward,attribution_confidence,ambiguous,observed_at,raw_json) "
        "VALUES(?,?,?,?,NULL,?,?,?,?,0,?,'{}')",
        (
            "watch-history-precise",
            f"history:{candidate['video']['bvid']}:1:{now}",
            impression_id,
            candidate["video"]["bvid"],
            30,
            duration,
            satisfaction_reward(30, duration),
            0.8,
            now + 60_000,
        ),
    )

    services.events.rebuild_posteriors()
    payload = client.get("/api/metrics?days=30").json()
    assert payload["average_reward"] == pytest.approx(satisfaction_reward(30, duration))
    assert payload["average_reward"] < satisfaction_reward(duration, duration)


def test_semantic_matching_is_shared_by_shadow_interleaving_and_mine(api) -> None:
    client, services = api

    class RecordingDeepSeek:
        enabled = True

        def __init__(self) -> None:
            self.calls: list[object] = []

        async def complete_json(self, messages, *, max_tokens: int = 800):
            self.calls.append(messages)
            return {"matches": []}

    stub = RecordingDeepSeek()
    services.feed.deepseek = stub
    services.preferences.create_from_actions(
        [
            {
                "polarity": "negative",
                "scope_type": "semantic",
                "scope_value": "太肝",
                "condition": "投入度高或长篇连载",
                "exceptions": [],
                "weight": 0.8,
            }
        ],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="semantic-gating-test",
    )

    _feed(client, mode="shadow")
    assert len(stub.calls) == 1

    _feed(client, mode="interleaving")
    assert len(stub.calls) == 2

    _feed(client, mode="mine")
    assert len(stub.calls) == 3


def test_next_run_positive_preference_immediately_reorders_shadow_homepage(api) -> None:
    client, services = api
    parsed = client.post(
        "/api/instructions/parse",
        json={"text": "下一轮多来点轻松的", "default_lifecycle": "next_run"},
    ).json()
    assert parsed["status"] == "applied"

    feed = _feed(client, mode="shadow")

    expected_light = {
        "BV1xx411c7mD",
        "BV17x411w7KC",
        "BV1i7411G7N9",
        "BV1W4411B7pB",
    }
    assert {item["video"]["bvid"] for item in feed["candidates"][:4]} == expected_light
    assert feed["filter_status"]["state"] == "applied"
    assert feed["filter_status"]["next_run_count"] == 1
    assert feed["filter_status"]["policy_adjusted"] is True
    assert any("轻松" in item["reason"] for item in feed["candidates"][:4])
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preferences_current WHERE lifecycle='next_run' AND active=1"
    ) == 0

    # The temporary rule was consumed by exactly one run; provider order returns.
    following = _feed(client, mode="shadow")
    assert following["candidates"][1]["video"]["bvid"] == "BV1GJ411x7h7"


def test_shadow_hard_filter_uses_expanded_pool_without_relaxing_rule(
    api, tmp_path: Path
) -> None:
    client, services = api
    fixture_path = tmp_path / "expanded-candidates.json"
    items = []
    for index in range(30):
        blocked = index < 12
        items.append(
            {
                "bvid": f"BVEXPANDED{index:02d}",
                "title": f"{'屏蔽主题' if blocked else '可用主题'} 第 {index} 条",
                "up_mid": index + 1,
                "up_name": f"UP {index}",
                "duration": 300,
                "tname": "游戏",
                "tags": [],
                "source": "fixture",
            }
        )
    fixture_path.write_text(json.dumps({"items": items}), encoding="utf-8")
    services.feed.fixture.path = fixture_path
    services.preferences.create_from_actions(
        [
            {
                "polarity": "negative",
                "scope_type": "tag",
                "scope_value": "屏蔽主题",
                "condition": "",
                "exceptions": [],
                "weight": 0.9,
                "hard_filter": True,
            }
        ],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="expanded-pool-hard-filter",
    )

    feed = _feed(client, mode="shadow")

    assert len(feed["candidates"]) == 12
    assert all("屏蔽主题" not in item["video"]["title"] for item in feed["candidates"])
    assert feed["filter_status"]["removed"] == 12
    assert feed["filter_status"]["backfilled"] == 12
    assert feed["filter_status"]["shortfall"] == 0
    assert feed["provider"]["candidate_pool"]["hard_filter_relaxed"] is False
    assert feed["provider"]["candidate_pool"]["target"] == 48
    assert feed["provider"]["candidate_pool"]["collected"] == 30


def test_run_snapshot_persists_stat_and_score_adjustments(api, tmp_path: Path) -> None:
    client, services = api
    fixture_path = tmp_path / "quality-candidates.json"
    now_seconds = int(time.time())
    items = [
        {
            "bvid": f"BVQUALITY{index:02d}",
            "title": f"质量候选 {index}",
            "up_mid": index + 1,
            "up_name": f"Quality UP {index}",
            "duration": 300,
            "tname": "知识",
            "tags": ["质量"],
            "pubdate": now_seconds - 2 * 86_400,
            "stat": {
                "view": 100_000,
                "like": 12_000,
                "coin": 2_000,
                "favorite": 3_000,
            },
            "source": "fixture",
        }
        for index in range(12)
    ]
    fixture_path.write_text(json.dumps({"items": items}), encoding="utf-8")
    services.feed.fixture.path = fixture_path

    feed = _feed(client, limit=2, mode="mine")

    metadata = json.loads(
        services.db.scalar("SELECT metadata_json FROM feed_runs WHERE id=?", (feed["run_id"],))
    )
    assert metadata["candidate_snapshot"][0]["stat"]["view"] == 100_000
    payloads = [
        json.loads(row["payload_json"])
        for row in services.db.fetch_all(
            "SELECT payload_json FROM run_candidates WHERE run_id=?", (feed["run_id"],)
        )
    ]
    assert payloads
    assert all("homepage_preference_adjustment" in payload for payload in payloads)
    assert all(0 < payload["quality_adjustment"] <= 0.03 for payload in payloads)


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
    original = services.events._rebuild_posteriors_in_transaction
    attempts = 0

    def fail_once(connection):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("injected projection failure")
        return original(connection)

    monkeypatch.setattr(services.events, "_rebuild_posteriors_in_transaction", fail_once)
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
    assert failed["errors"][0]["retryable"] is True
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
    assert current["alpha"] == pytest.approx(6.0)
    assert current["beta"] == pytest.approx(2.0)
    assert current["evidence_count"] == pytest.approx(0.0)
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=? "
        "AND event_type='EVIDENCE_ADDED'",
        (preference_id,),
    ) == 0


def test_feed_quick_instruction_defaults_to_next_run(api) -> None:
    client, _services = api

    quick = client.post(
        "/api/instructions/parse",
        json={"text": "来点轻松的", "default_lifecycle": "next_run"},
    ).json()
    assert quick["lifecycle"] == "next_run"
    assert quick["status"] == "applied"

    manage = client.post("/api/instructions/parse", json={"text": "来点轻松的"}).json()
    assert manage["lifecycle"] == "persistent"
    assert manage["needs_confirmation"] is True

    durable = client.post(
        "/api/instructions/parse",
        json={"text": "以后多来点轻松的", "default_lifecycle": "next_run"},
    ).json()
    assert durable["lifecycle"] == "persistent"
    assert durable["needs_confirmation"] is True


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


def test_posterior_evidence_decays_with_age(api) -> None:
    client, services = api
    feed = _feed(client, limit=1)
    candidate = feed["candidates"][0]
    impression_id = candidate["impression_id"]
    now = time.time_ns() // 1_000_000
    events = [
        _event("decay-old-like", impression_id, "LIKE", client_ts=now - 46 * 86_400_000),
        _event("decay-new-like", impression_id, "LIKE", client_ts=now),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json() == {
        "accepted": 2,
        "duplicates": 0,
        "errors": [],
    }

    def global_evidence() -> float:
        row = services.db.fetch_one(
            "SELECT evidence_count FROM policy_feature_posteriors WHERE feature_key='global'"
        )
        assert row is not None
        return float(row["evidence_count"])

    # Local LIKE is a current policy state in v7. Repeated state events for one
    # impression collapse to the latest fact and never duplicate training.
    expected = 1.0
    assert global_evidence() == pytest.approx(expected, rel=1e-3)
    assert services.events.rebuild_posteriors() == 1
    assert global_evidence() == pytest.approx(expected, rel=1e-3)


def test_implicit_watch_weight_scales_with_display_position(api) -> None:
    client, services = api
    feed = _feed(client, limit=12)
    top, deep = feed["candidates"][0], feed["candidates"][11]
    now = time.time_ns() // 1_000_000
    events = [
        _event(
            "position-watch-top",
            top["impression_id"],
            "WATCH",
            client_ts=now,
            metadata={"watch_seconds": 60, "duration": top["video"]["duration"]},
        ),
        _event(
            "position-watch-deep",
            deep["impression_id"],
            "WATCH",
            client_ts=now + 1,
            metadata={"watch_seconds": 60, "duration": deep["video"]["duration"]},
        ),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json() == {
        "accepted": 2,
        "duplicates": 0,
        "errors": [],
    }

    # Same watch, same default quality: the deep card had to beat more of the
    # feed to be chosen, so its evidence earns a bounded IPS uplift.
    expected = position_weight_factor("WATCH", top["position"]) + position_weight_factor(
        "WATCH", deep["position"]
    )
    assert position_weight_factor("WATCH", deep["position"]) > 1.0
    row = services.db.fetch_one(
        "SELECT evidence_count FROM feature_posteriors WHERE feature_key='global'"
    )
    assert row is not None
    assert float(row["evidence_count"]) == pytest.approx(expected, rel=1e-3)


def test_preference_api_endpoints_toggle_delete_update_manual(api) -> None:
    client, _ = api

    # 1. POST /api/preferences/manual
    res = client.post(
        "/api/preferences/manual",
        json={
            "polarity": "positive",
            "scope_type": "tag",
            "scope_value": "独立游戏",
            "weight": 0.8,
            "hard_filter": False,
            "lifecycle": "persistent",
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["ok"] is True
    pref_id = data["preference_id"]
    assert pref_id

    # 2. GET /api/preferences
    res = client.get("/api/preferences")
    assert res.status_code == 200
    items = res.json()["items"]
    match = next((i for i in items if i["id"] == pref_id), None)
    assert match is not None
    assert match["scope_value"] == "独立游戏"
    assert match["active"] == 1

    # 3. POST /api/preferences/{id}/toggle
    res = client.post(f"/api/preferences/{pref_id}/toggle")
    assert res.status_code == 200
    assert res.json()["preference"]["active"] == 0

    res = client.post(f"/api/preferences/{pref_id}/toggle")
    assert res.status_code == 200
    assert res.json()["preference"]["active"] == 1

    # 4. POST /api/preferences/{id}/update
    res = client.post(
        f"/api/preferences/{pref_id}/update",
        json={"weight": 0.9, "hard_filter": True},
    )
    assert res.status_code == 200
    pref = res.json()["preference"]
    assert pref["weight"] == pytest.approx(0.9)
    assert pref["hard_filter"] == 1

    # 5. POST /api/preferences/{id}/delete
    res = client.post(f"/api/preferences/{pref_id}/delete")
    assert res.status_code == 200
    assert res.json()["deleted"] is True
