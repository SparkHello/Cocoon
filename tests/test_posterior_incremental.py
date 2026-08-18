from __future__ import annotations

import time
from pathlib import Path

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
        "dedupe_key": f"bilibili:{actual_target}:{event_type.lower()}",
        "run_id": "frontend-run",
        "bvid": video["bvid"],
        "position": candidate["position"],
        "recorded_via": "cocoon_card",
    }


def _posteriors(services) -> dict[str, tuple[float, float, float]]:
    return {
        row["feature_key"]: (
            row["alpha"],
            row["beta"],
            row["evidence_count"],
        )
        for row in services.db.fetch_all("SELECT * FROM feature_posteriors")
    }


def _assert_matches_replay(services, before: dict[str, tuple[float, float, float]]) -> None:
    services.events.rebuild_posteriors()
    replayed = _posteriors(services)
    assert set(replayed) == set(before)
    for key, (alpha, beta, evidence_count) in before.items():
        r_alpha, r_beta, r_evidence = replayed[key]
        # The incremental path may keep an older as-of timestamp after
        # cancelling the newest evidence; read-time decay composes, so the
        # stored mass can differ by sub-second decay between the two paths.
        assert r_alpha == pytest.approx(alpha, rel=1e-6, abs=1e-9), key
        assert r_beta == pytest.approx(beta, rel=1e-6, abs=1e-9), key
        assert r_evidence == pytest.approx(evidence_count, rel=1e-6, abs=1e-9), key


def test_incremental_verified_updates_match_full_replay_at_each_step(api) -> None:
    client, services = api
    candidate = _feed(client, limit=1)["candidates"][0]
    video = candidate["video"]
    up_target = f"up:{video['up_mid'] or video['up_name']}"
    steps = [
        _event("inc-like", candidate["impression_id"], "LIKE", _platform_metadata(candidate, "LIKE")),
        _event("inc-triple", candidate["impression_id"], "TRIPLE", _platform_metadata(candidate, "TRIPLE")),
        _event("inc-triple-revoke", candidate["impression_id"], "TRIPLE", _platform_metadata(candidate, "TRIPLE", delta=-1)),
        _event("inc-like-revoke", candidate["impression_id"], "LIKE", _platform_metadata(candidate, "LIKE", delta=-1)),
        _event("inc-follow", candidate["impression_id"], "FOLLOW", _platform_metadata(candidate, "FOLLOW", target=up_target)),
        _event("inc-follow-revoke", candidate["impression_id"], "FOLLOW", _platform_metadata(candidate, "FOLLOW", delta=-1, target=up_target)),
    ]
    for step in steps:
        response = client.post("/api/events/batch", json={"events": [step]}).json()
        assert response == {"accepted": 1, "duplicates": 0, "errors": []}
        _assert_matches_replay(services, _posteriors(services))
    assert services.db.scalar("SELECT COUNT(*) FROM feature_posteriors") == 0


def test_entity_filtered_signals_match_unfiltered_subset(api) -> None:
    client, services = api
    feed = _feed(client, limit=2)
    first, second = feed["candidates"]
    events = [
        _event("flt-like-one", first["impression_id"], "LIKE", _platform_metadata(first, "LIKE")),
        _event("flt-coin-two", second["impression_id"], "COIN", _platform_metadata(second, "COIN")),
        _event(
            "flt-follow",
            first["impression_id"],
            "FOLLOW",
            _platform_metadata(
                first, "FOLLOW", target=f"up:{first['video']['up_mid']}"
            ),
        ),
    ]
    assert client.post("/api/events/batch", json={"events": events}).json()["accepted"] == 3

    entities = [
        ("bilibili", f"video:{first['video']['bvid']}"),
        ("bilibili", f"video:{second['video']['bvid']}"),
        ("bilibili", f"up:{first['video']['up_mid']}"),
    ]
    with services.db.transaction(immediate=False) as connection:
        unfiltered = services.events._effective_verified_signals(connection)
        for entity in entities:
            filtered = services.events._effective_verified_signals(connection, entity)
            expected = {entity: unfiltered[entity]} if entity in unfiltered else {}
            assert set(filtered) == set(expected)
            for key, (video, signals) in expected.items():
                f_video, f_signals = filtered[key]
                assert f_video["bvid"] == video["bvid"]
                assert [s.evidence_id for s in f_signals] == [s.evidence_id for s in signals]
                for f_signal, signal in zip(f_signals, signals):
                    assert f_signal.reward == signal.reward
                    assert f_signal.weight == signal.weight
                    assert f_signal.scope == signal.scope
                    assert f_signal.occurred_at == signal.occurred_at
