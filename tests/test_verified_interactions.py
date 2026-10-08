from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.cocoon.config import Settings
from backend.cocoon.main import create_app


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


def _feed(client: TestClient, *, limit: int = 12) -> dict[str, object]:
    response = client.post("/api/feed-runs", json={"mode": "shadow", "limit": limit})
    assert response.status_code == 200, response.text
    return response.json()


def _event(
    event_id: str,
    impression_id: str,
    event_type: str,
    metadata: dict[str, object],
) -> dict[str, object]:
    return {
        "event_id": event_id,
        "impression_id": impression_id,
        "event_type": event_type,
        "client_ts": time.time_ns() // 1_000_000,
        "metadata": metadata,
    }


def _platform_metadata(
    candidate: dict[str, object],
    event_type: str,
    *,
    delta: int = 1,
    target: str | None = None,
) -> dict[str, object]:
    video = candidate["video"]
    assert isinstance(video, dict)
    actual_target = target or f"video:{video['bvid']}"
    return {
        "delta": delta,
        "verified": True,
        "verification": "user_confirmed",
        "source": "bilibili",
        "target": actual_target,
        # This is the exact shape emitted by frontend/src/App.tsx.
        "dedupe_key": f"bilibili:{actual_target}:{event_type.lower()}",
        "run_id": "frontend-run",
        "bvid": video["bvid"],
        "position": candidate["position"],
        "recorded_via": "cocoon_card",
    }


def _global_evidence(services) -> float:
    return float(
        services.db.scalar(
            "SELECT evidence_count FROM feature_posteriors WHERE feature_key='global'"
        )
        or 0
    )


def test_frontend_local_ui_like_remains_explicit_training_signal(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    payload = _event(
        "local-ui-like",
        candidate["impression_id"],
        "LIKE",
        {
            "run_id": "frontend-run",
            "bvid": candidate["video"]["bvid"],
            "position": candidate["position"],
            "source": "local_ui",
            "signal_kind": "recommendation_feedback",
        },
    )

    response = client.post("/api/events/batch", json={"events": [payload]}).json()

    assert response == {"accepted": 1, "duplicates": 0, "errors": []}
    assert _global_evidence(services) == pytest.approx(0.0)
    assert services.db.scalar(
        "SELECT evidence_count FROM policy_feature_posteriors WHERE feature_key='global'"
    ) == pytest.approx(1.0)
    stored = services.db.fetch_one(
        "SELECT source,verified,verification,dedupe_key FROM interaction_events "
        "WHERE id='local-ui-like'"
    )
    assert stored == {
        "source": "local_explicit",
        "verified": 1,
        "verification": "local_explicit",
        "dedupe_key": None,
    }


def test_verified_state_upgrade_dedup_revoke_and_reactivate_are_append_only(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    video = candidate["video"]
    tag = video["tags"][0]
    [preference_id] = services.preferences.create_from_actions(
        [
            {
                "polarity": "positive",
                "scope_type": "tag",
                "scope_value": tag,
                "condition": "",
                "exceptions": [],
                "weight": 0.7,
            }
        ],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="verified-lifecycle-pref",
    )
    verified = _platform_metadata(candidate, "COIN")
    unverified = {
        **verified,
        "verified": False,
        "verification": "unverified",
    }

    first = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "coin-unverified",
                    candidate["impression_id"],
                    "COIN",
                    unverified,
                )
            ]
        },
    ).json()
    assert first == {"accepted": 1, "duplicates": 0, "errors": []}
    assert _global_evidence(services) == 0
    assert services.preferences.list()[0]["evidence_count"] == 0

    upgraded = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "coin-verified",
                    candidate["impression_id"],
                    "COIN",
                    verified,
                )
            ]
        },
    ).json()
    duplicate = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "coin-same-state",
                    candidate["impression_id"],
                    "COIN",
                    verified,
                )
            ]
        },
    ).json()
    assert upgraded == {"accepted": 1, "duplicates": 0, "errors": []}
    assert duplicate == {"accepted": 0, "duplicates": 1, "errors": []}
    assert _global_evidence(services) == pytest.approx(1.25)
    current = services.db.fetch_one(
        "SELECT alpha,beta,evidence_count FROM preferences_current WHERE id=?",
        (preference_id,),
    )
    assert current is not None
    assert current["alpha"] == pytest.approx(7.25)
    assert current["beta"] == pytest.approx(2.0)
    assert current["evidence_count"] == pytest.approx(1.25)

    revoked_metadata = _platform_metadata(candidate, "COIN", delta=-1)
    revoked = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "coin-revoked",
                    candidate["impression_id"],
                    "COIN",
                    revoked_metadata,
                )
            ]
        },
    ).json()
    repeated_revoke = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "coin-revoked-again",
                    candidate["impression_id"],
                    "COIN",
                    revoked_metadata,
                )
            ]
        },
    ).json()
    assert revoked == {"accepted": 1, "duplicates": 0, "errors": []}
    assert repeated_revoke == {"accepted": 0, "duplicates": 1, "errors": []}
    assert _global_evidence(services) == 0
    current = services.db.fetch_one(
        "SELECT alpha,beta,evidence_count FROM preferences_current WHERE id=?",
        (preference_id,),
    )
    assert current == {"alpha": 6.0, "beta": 2.0, "evidence_count": 0.0}

    reactivated = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "coin-reactivated",
                    candidate["impression_id"],
                    "COIN",
                    verified,
                )
            ]
        },
    ).json()
    assert reactivated == {"accepted": 1, "duplicates": 0, "errors": []}
    assert _global_evidence(services) == pytest.approx(1.25)
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE dedupe_key=?",
        (verified["dedupe_key"],),
    ) == 4
    assert [
        row["ingest_seq"]
        for row in services.db.fetch_all(
            "SELECT ingest_seq FROM interaction_events WHERE dedupe_key=? "
            "ORDER BY ingest_seq",
            (verified["dedupe_key"],),
        )
    ] == [1, 2, 3, 4]
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=? "
        "AND event_type='EVIDENCE_SET'",
        (preference_id,),
    ) == 3
    with services.db.lock:
        services.db.connection.execute("VACUUM")
    assert services.events.rebuild_posteriors() == 1
    assert _global_evidence(services) == pytest.approx(1.25)


def test_cross_run_triple_replaces_component_and_revoke_restores_it(api) -> None:
    client, services = api
    first_feed = _feed(client)
    first = first_feed["candidates"][0]
    second_feed = _feed(client)
    second = next(
        candidate
        for candidate in second_feed["candidates"]
        if candidate["video"]["bvid"] == first["video"]["bvid"]
    )

    like = _event(
        "cross-run-like",
        first["impression_id"],
        "LIKE",
        _platform_metadata(first, "LIKE"),
    )
    triple = _event(
        "cross-run-triple",
        second["impression_id"],
        "TRIPLE",
        _platform_metadata(second, "TRIPLE"),
    )
    assert client.post("/api/events/batch", json={"events": [like]}).json()["accepted"] == 1
    assert _global_evidence(services) == pytest.approx(1.0)
    assert client.post("/api/events/batch", json={"events": [triple]}).json()["accepted"] == 1

    assert _global_evidence(services) == pytest.approx(3.0)
    assert services.events.rebuild_posteriors() == 1
    assert _global_evidence(services) == pytest.approx(3.0)

    triple_revoke = _event(
        "cross-run-triple-revoke",
        second["impression_id"],
        "TRIPLE",
        _platform_metadata(second, "TRIPLE", delta=-1),
    )
    assert client.post(
        "/api/events/batch", json={"events": [triple_revoke]}
    ).json()["accepted"] == 1
    assert _global_evidence(services) == pytest.approx(1.0)


def test_verified_content_bundle_has_four_point_evidence_cap(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    event_types = ["LIKE", "COIN", "FAVORITE", "COMMENT", "VOTE"]
    events = [
        _event(
            f"capped-{event_type.lower()}",
            candidate["impression_id"],
            event_type,
            _platform_metadata(candidate, event_type),
        )
        for event_type in event_types
    ]

    response = client.post("/api/events/batch", json={"events": events}).json()

    assert response == {"accepted": 5, "duplicates": 0, "errors": []}
    assert _global_evidence(services) == pytest.approx(4.0)
    assert services.events.rebuild_posteriors() == 5
    assert _global_evidence(services) == pytest.approx(4.0)


def test_follow_by_up_name_only_updates_up_signal_and_can_trigger_question(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    video = candidate["video"]
    [up_preference, tag_preference] = services.preferences.create_from_actions(
        [
            {
                "polarity": "positive",
                "scope_type": "up",
                "scope_value": video["up_name"],
                "condition": "",
                "exceptions": [],
                "weight": 0.7,
            },
            {
                "polarity": "positive",
                "scope_type": "tag",
                "scope_value": video["tags"][0],
                "condition": "",
                "exceptions": [],
                "weight": 0.7,
            },
        ],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="follow-direction-pref",
    )
    services.questions.detect_and_queue = AsyncMock(return_value=None)
    target = f"up:{video['up_name']}"
    follow = _event(
        "follow-by-name",
        candidate["impression_id"],
        "FOLLOW",
        _platform_metadata(candidate, "FOLLOW", target=target),
    )

    response = client.post("/api/events/batch", json={"events": [follow]}).json()

    assert response == {"accepted": 1, "duplicates": 0, "errors": []}
    rows = services.db.fetch_all(
        "SELECT feature_key,evidence_count FROM feature_posteriors ORDER BY feature_key"
    )
    assert rows == [
        {
            "feature_key": f"up:{video['up_mid'] or video['up_name']}",
            "evidence_count": 2.0,
        }
    ]
    current = {
        row["id"]: row
        for row in services.db.fetch_all(
            "SELECT id,alpha,beta,evidence_count FROM preferences_current"
        )
    }
    assert current[up_preference]["evidence_count"] == pytest.approx(2.0)
    assert current[tag_preference]["evidence_count"] == 0
    services.questions.detect_and_queue.assert_awaited_once_with(
        candidate["impression_id"], qualifying_reward=1.0
    )


def test_follow_name_then_mid_is_one_cross_run_state(api) -> None:
    client, services = api
    first = _feed(client)["candidates"][0]
    video = first["video"]
    original_mid = video["up_mid"]
    assert original_mid
    first_payload = json.loads(
        services.db.scalar(
            "SELECT payload_json FROM run_candidates WHERE impression_id=?",
            (first["impression_id"],),
        )
    )
    first_payload["feature_snapshot"]["up_mid"] = None
    services.db.execute(
        "UPDATE run_candidates SET payload_json=? WHERE impression_id=?",
        (json.dumps(first_payload), first["impression_id"]),
    )
    services.db.execute(
        "UPDATE videos SET up_mid=NULL WHERE bvid=?", (video["bvid"],)
    )
    by_name = _event(
        "follow-before-mid",
        first["impression_id"],
        "FOLLOW",
        _platform_metadata(first, "FOLLOW", target=f"up:{video['up_name']}"),
    )
    assert client.post(
        "/api/events/batch", json={"events": [by_name]}
    ).json()["accepted"] == 1
    assert services.db.scalar(
        "SELECT target FROM interaction_events WHERE id='follow-before-mid'"
    ) == f"up:{video['up_name']}"

    services.db.execute(
        "UPDATE videos SET up_mid=? WHERE bvid=?", (original_mid, video["bvid"])
    )
    second_feed = _feed(client)
    second = next(
        item
        for item in second_feed["candidates"]
        if item["video"]["bvid"] == video["bvid"]
    )
    by_mid = _event(
        "follow-after-mid",
        second["impression_id"],
        "FOLLOW",
        _platform_metadata(second, "FOLLOW", target=f"up:{original_mid}"),
    )
    duplicate = client.post(
        "/api/events/batch", json={"events": [by_mid]}
    ).json()

    assert duplicate == {"accepted": 0, "duplicates": 1, "errors": []}
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE event_type='FOLLOW'"
    ) == 1
    assert services.db.scalar(
        "SELECT evidence_count FROM feature_posteriors WHERE feature_key=?",
        (f"up:{original_mid}",),
    ) == pytest.approx(2.0)

    revoked = _event(
        "follow-mid-revoked",
        second["impression_id"],
        "FOLLOW",
        _platform_metadata(second, "FOLLOW", delta=-1, target=f"up:{original_mid}"),
    )
    assert client.post(
        "/api/events/batch", json={"events": [revoked]}
    ).json()["accepted"] == 1
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE event_type='FOLLOW'"
    ) == 2
    assert services.db.scalar("SELECT COUNT(*) FROM feature_posteriors") == 0


def test_same_name_distinct_uploader_mids_are_independent_follow_states(api) -> None:
    client, services = api
    feed = _feed(client, limit=2)
    first, second = feed["candidates"]
    first_video, second_video = first["video"], second["video"]
    assert first_video["up_mid"] != second_video["up_mid"]
    shared_name = first_video["up_name"]
    services.db.execute(
        "UPDATE videos SET up_name=? WHERE bvid=?",
        (shared_name, second_video["bvid"]),
    )
    payload = json.loads(
        services.db.scalar(
            "SELECT payload_json FROM run_candidates WHERE impression_id=?",
            (second["impression_id"],),
        )
    )
    payload["feature_snapshot"]["up_name"] = shared_name
    services.db.execute(
        "UPDATE run_candidates SET payload_json=? WHERE impression_id=?",
        (json.dumps(payload), second["impression_id"]),
    )
    events = [
        _event(
            "same-name-follow-one",
            first["impression_id"],
            "FOLLOW",
            _platform_metadata(
                first, "FOLLOW", target=f"up:{first_video['up_mid']}"
            ),
        ),
        _event(
            "same-name-follow-two",
            second["impression_id"],
            "FOLLOW",
            _platform_metadata(
                second, "FOLLOW", target=f"up:{second_video['up_mid']}"
            ),
        ),
    ]

    response = client.post("/api/events/batch", json={"events": events}).json()

    assert response == {"accepted": 2, "duplicates": 0, "errors": []}
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE event_type='FOLLOW'"
    ) == 2
    assert services.db.scalar(
        "SELECT evidence_count FROM feature_posteriors WHERE feature_key=?",
        (f"up:{first_video['up_mid']}",),
    ) == pytest.approx(2.0)
    assert services.db.scalar(
        "SELECT evidence_count FROM feature_posteriors WHERE feature_key=?",
        (f"up:{second_video['up_mid']}",),
    ) == pytest.approx(2.0)


def test_current_interactions_hydrates_reduced_video_and_uploader_state(api) -> None:
    client, services = api
    feed = _feed(client, limit=2)
    first, same_up = feed["candidates"]
    first_video, same_up_video = first["video"], same_up["video"]
    services.db.execute(
        "UPDATE videos SET up_mid=?,up_name=? WHERE bvid=?",
        (
            first_video["up_mid"],
            first_video["up_name"],
            same_up_video["bvid"],
        ),
    )
    events = [
        _event(
            "hydrate-like",
            first["impression_id"],
            "LIKE",
            _platform_metadata(first, "LIKE"),
        ),
        _event(
            "hydrate-triple",
            first["impression_id"],
            "TRIPLE",
            _platform_metadata(first, "TRIPLE"),
        ),
        _event(
            "hydrate-follow",
            first["impression_id"],
            "FOLLOW",
            _platform_metadata(
                first, "FOLLOW", target=f"up:{first_video['up_mid']}"
            ),
        ),
        _event(
            "hydrate-vote-added",
            first["impression_id"],
            "VOTE",
            _platform_metadata(first, "VOTE"),
        ),
        _event(
            "hydrate-vote-revoked",
            first["impression_id"],
            "VOTE",
            _platform_metadata(first, "VOTE", delta=-1),
        ),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json() == {
        "accepted": 5,
        "duplicates": 0,
        "errors": [],
    }

    response = client.post(
        "/api/interactions/current",
        json={
            "bvids": [
                first_video["bvid"],
                same_up_video["bvid"],
                "BV0000000000",
                first_video["bvid"],
            ]
        },
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [
            {"bvid": first_video["bvid"], "active": ["TRIPLE", "FOLLOW"]},
            {"bvid": same_up_video["bvid"], "active": ["FOLLOW"]},
            {"bvid": "BV0000000000", "active": []},
        ]
    }
    oversized = client.post(
        "/api/interactions/current",
        json={"bvids": [f"BV{index:010d}" for index in range(101)]},
    )
    assert oversized.status_code == 422


def test_current_interactions_hydrates_name_only_follow(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    video = candidate["video"]
    payload = json.loads(
        services.db.scalar(
            "SELECT payload_json FROM run_candidates WHERE impression_id=?",
            (candidate["impression_id"],),
        )
    )
    payload["feature_snapshot"]["up_mid"] = None
    services.db.execute(
        "UPDATE run_candidates SET payload_json=? WHERE impression_id=?",
        (json.dumps(payload), candidate["impression_id"]),
    )
    services.db.execute(
        "UPDATE videos SET up_mid=NULL WHERE bvid=?", (video["bvid"],)
    )
    follow = _event(
        "hydrate-name-only-follow",
        candidate["impression_id"],
        "FOLLOW",
        _platform_metadata(
            candidate, "FOLLOW", target=f"up:{video['up_name']}"
        ),
    )

    assert client.post(
        "/api/events/batch", json={"events": [follow]}
    ).json()["accepted"] == 1
    assert client.post(
        "/api/interactions/current", json={"bvids": [video["bvid"]]}
    ).json() == {
        "items": [{"bvid": video["bvid"], "active": ["FOLLOW"]}]
    }


def test_feature_snapshot_prevents_metadata_enrichment_replay_drift(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    video = candidate["video"]
    local_like = _event(
        "snapshot-local-like",
        candidate["impression_id"],
        "LIKE",
        {"source": "local_ui", "signal_kind": "recommendation_feedback"},
    )
    assert client.post(
        "/api/events/batch", json={"events": [local_like]}
    ).json()["accepted"] == 1
    before = {
        row["feature_key"]: (
            row["alpha"],
            row["beta"],
            row["evidence_count"],
        )
        for row in services.db.fetch_all("SELECT * FROM policy_feature_posteriors")
    }
    services.db.execute(
        "UPDATE videos SET tags_json='[\"mutated-tag\"]',tname='mutated-area',"
        "duration=9999,up_mid=999999 WHERE bvid=?",
        (video["bvid"],),
    )

    assert services.events.rebuild_posteriors() == 1
    after = {
        row["feature_key"]: (
            row["alpha"],
            row["beta"],
            row["evidence_count"],
        )
        for row in services.db.fetch_all("SELECT * FROM policy_feature_posteriors")
    }
    assert after == before
    assert f"tag:{video['tags'][0].casefold()}" in after
    assert "tag:mutated-tag" not in after


def test_malformed_numeric_metadata_is_permanent_batch_error(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    events = [
        _event(
            "malformed-impression",
            candidate["impression_id"],
            "IMPRESSION",
            {"visible_ms": {}},
        ),
        _event(
            "malformed-watch",
            candidate["impression_id"],
            "WATCH",
            {"watch_seconds": {}, "duration": None},
        ),
    ]

    response = client.post("/api/events/batch", json={"events": events}).json()

    assert response["accepted"] == 0
    assert {item["event_id"] for item in response["errors"]} == {
        "malformed-impression",
        "malformed-watch",
    }
    assert all(item["retryable"] is False for item in response["errors"])
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE id IN (?,?)",
        ("malformed-impression", "malformed-watch"),
    ) == 0


def test_verified_target_cannot_point_at_another_video_or_uploader(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    bad_target = "video:BV1NOTCURRENT"
    metadata = {
        **_platform_metadata(candidate, "COIN"),
        "target": bad_target,
        "dedupe_key": f"bilibili:{bad_target}:coin",
    }

    response = client.post(
        "/api/events/batch",
        json={
            "events": [
                _event(
                    "wrong-target",
                    candidate["impression_id"],
                    "COIN",
                    metadata,
                )
            ]
        },
    ).json()

    assert response["accepted"] == 0
    assert response["errors"][0]["event_id"] == "wrong-target"
    assert "current impression" in response["errors"][0]["error"]
    assert response["errors"][0]["retryable"] is False
    assert services.db.scalar(
        "SELECT COUNT(*) FROM interaction_events WHERE id='wrong-target'"
    ) == 0


def test_delayed_settlement_writes_complete_system_provenance(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    impression_id = candidate["impression_id"]
    exposure = _event(
        "old-qualified-exposure",
        impression_id,
        "IMPRESSION",
        {"visible_ms": 1_000},
    )
    assert client.post(
        "/api/events/batch", json={"events": [exposure]}
    ).json()["accepted"] == 1
    services.db.execute(
        "UPDATE impressions SET occurred_at=? WHERE id=?",
        (time.time_ns() // 1_000_000 - 25 * 3_600_000, impression_id),
    )

    settled = services.feedback.settle_due()
    fact = services.db.fetch_one(
        "SELECT source,target,delta,verified,verification,dedupe_key,ingested_at "
        "FROM interaction_events WHERE event_type='WEAK_NEGATIVE_SETTLED'"
    )

    assert settled["weak_negative"] == 1
    assert fact is not None
    assert fact["source"] == "system"
    assert fact["target"] == f"video:{candidate['video']['bvid']}"
    assert fact["delta"] == 1
    assert fact["verified"] == 0
    assert fact["verification"] == "system"
    assert fact["dedupe_key"] is None
    assert fact["ingested_at"] > 0
