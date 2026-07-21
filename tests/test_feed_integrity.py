from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.cocoon.config import Settings
from backend.cocoon.llm import LLMError
from backend.cocoon.main import create_app
from backend.cocoon.util import json_dumps, now_ms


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


def create_preference(services, *, scope_type: str, scope_value: str, hard: bool) -> str:
    [preference_id] = services.preferences.create_from_actions(
        [
            {
                "polarity": "negative" if hard else "positive",
                "scope_type": scope_type,
                "scope_value": scope_value,
                "condition": "不要耗时投入的长篇内容" if scope_type == "semantic" else "",
                "exceptions": [],
                "weight": 0.9,
                "hard_filter": hard,
            }
        ],
        lifecycle="persistent",
        source="confirmed",
        evidence_id=f"integrity-{scope_type}-{scope_value}",
    )
    return preference_id


def test_unavailable_semantic_hard_rule_fails_closed_and_empty_run_is_retrievable(api) -> None:
    client, services = api
    create_preference(
        services, scope_type="semantic", scope_value="太肝", hard=True
    )

    response = client.post("/api/feed-runs", json={"mode": "shadow", "limit": 12})

    assert response.status_code == 200
    feed = response.json()
    assert feed["candidates"] == []
    assert feed["filter_status"]["state"] == "all_filtered"
    assert feed["filter_status"]["semantic_state"] == "unavailable"
    assert feed["filter_status"]["semantic"]["hard_rule_count"] == 1
    assert feed["provider"]["candidate_pool"]["hard_filter_relaxed"] is False
    assert client.get(f"/api/feed-runs/{feed['run_id']}/candidates").json() == {
        "run_id": feed["run_id"],
        "candidates": [],
    }
    assert client.get("/api/feed-runs/run-does-not-exist/candidates").status_code == 404


def test_partial_semantic_failure_withholds_only_unevaluated_batch(
    api, tmp_path: Path
) -> None:
    client, services = api
    items = [
        {
            "bvid": f"BVPARTIAL{index:02d}",
            "title": f"候选 {index}",
            "up_mid": index + 1,
            "up_name": f"UP {index}",
            "duration": 300,
            "tname": "游戏",
            "tags": [],
            "source": "fixture",
        }
        for index in range(30)
    ]
    fixture_path = tmp_path / "partial-semantic.json"
    fixture_path.write_text(json.dumps({"items": items}), encoding="utf-8")
    services.feed.fixture.path = fixture_path
    create_preference(
        services, scope_type="semantic", scope_value="太肝", hard=True
    )

    class PartialClassifier:
        enabled = True

        def __init__(self) -> None:
            self.calls = 0

        async def complete_json(self, messages, *, max_tokens: int = 800):
            del messages, max_tokens
            self.calls += 1
            if self.calls == 2:
                raise LLMError("injected second-batch failure")
            return {"matches": []}

    services.feed.deepseek = PartialClassifier()
    feed = client.post(
        "/api/feed-runs", json={"mode": "shadow", "limit": 12}
    ).json()

    assert len(feed["candidates"]) == 12
    assert feed["filter_status"]["semantic_state"] == "partial"
    assert feed["filter_status"]["semantic"]["evaluated_candidates"] == 24
    assert feed["filter_status"]["semantic"]["failed_batches"] == 1
    assert feed["filter_status"]["removed"] == 6
    assert all(
        int(candidate["video"]["bvid"].removeprefix("BVPARTIAL")) < 24
        for candidate in feed["candidates"]
    )


def test_semantic_stage_has_an_end_to_end_timeout(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, services = api
    create_preference(
        services, scope_type="semantic", scope_value="太肝", hard=True
    )

    class SlowClassifier:
        enabled = True

        async def complete_json(self, messages, *, max_tokens: int = 800):
            del messages, max_tokens
            await asyncio.sleep(0.1)
            return {"matches": []}

    services.feed.deepseek = SlowClassifier()
    monkeypatch.setattr(
        "backend.cocoon.services.feed.SEMANTIC_ENRICHMENT_TIMEOUT_SECONDS",
        0.01,
    )

    response = client.post(
        "/api/feed-runs", json={"mode": "shadow", "limit": 12}
    )

    assert response.status_code == 200
    feed = response.json()
    assert feed["candidates"] == []
    assert feed["filter_status"]["semantic_state"] == "unavailable"
    assert feed["filter_status"]["semantic"]["reason"] == "semantic_classifier_timeout"
    assert feed["filter_status"]["semantic"]["timeout_seconds"] == pytest.approx(0.01)


def test_provider_collection_is_timeboxed_before_local_fallback(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, services = api
    object.__setattr__(services.settings, "experimental_bili_enabled", True)
    services.db.execute(
        "INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?)",
        ("bili_contract_verified", '{"verified_at":1}', now_ms()),
    )

    async def slow_collect(*, pages: int, page_size: int, manual_probe: bool):
        del pages, page_size, manual_probe
        await asyncio.sleep(0.1)
        return []

    monkeypatch.setattr(services.bili, "collect", slow_collect)
    monkeypatch.setattr(
        "backend.cocoon.services.feed.PROVIDER_COLLECTION_TIMEOUT_SECONDS",
        0.01,
    )

    response = client.post(
        "/api/feed-runs", json={"mode": "shadow", "limit": 12}
    )

    assert response.status_code == 200
    feed = response.json()
    assert len(feed["candidates"]) == 12
    assert feed["provider"]["name"] == "fixture"
    assert feed["provider"]["reason"] == "collection_timeout"
    assert feed["provider"]["collection_timeout_seconds"] == pytest.approx(0.01)


def test_concurrent_feed_requests_consume_next_run_rule_once(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, services = api
    [preference_id] = services.preferences.create_from_actions(
        [
            {
                "polarity": "positive",
                "scope_type": "tag",
                "scope_value": "轻松",
                "condition": "",
                "exceptions": [],
                "weight": 0.9,
            }
        ],
        lifecycle="next_run",
        source="confirmed",
        evidence_id="concurrent-next-run",
    )
    original_collect = services.feed._collect

    async def delayed_collect(request, *, policy_active=False):
        await asyncio.sleep(0.05)
        return await original_collect(request, policy_active=policy_active)

    monkeypatch.setattr(services.feed, "_collect", delayed_collect)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                client.post,
                "/api/feed-runs",
                json={"mode": "shadow", "limit": 12},
            )
            for _ in range(2)
        ]
        responses = [future.result() for future in futures]

    assert all(response.status_code == 200 for response in responses)
    feeds = [response.json() for response in responses]
    assert sorted(feed["filter_status"]["next_run_count"] for feed in feeds) == [0, 1]
    expired = services.db.fetch_all(
        "SELECT payload_json FROM preference_events WHERE preference_id=? "
        "AND event_type='EXPIRED'",
        (preference_id,),
    )
    assert len(expired) == 1
    assert json.loads(expired[0]["payload_json"])["consumed_by_run"] in {
        feed["run_id"] for feed in feeds
    }


def test_next_run_consumption_rolls_back_with_failed_run(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, services = api
    [preference_id] = services.preferences.create_from_actions(
        [
            {
                "polarity": "positive",
                "scope_type": "tag",
                "scope_value": "轻松",
                "condition": "",
                "exceptions": [],
                "weight": 0.9,
            }
        ],
        lifecycle="next_run",
        source="confirmed",
        evidence_id="atomic-next-run",
    )
    original_consume = services.preferences.consume_next_run_in_transaction

    def fail_consumption(connection, preference_ids, run_id):
        del connection, preference_ids, run_id
        raise RuntimeError("injected feed finalization failure")

    monkeypatch.setattr(
        services.preferences, "consume_next_run_in_transaction", fail_consumption
    )
    with pytest.raises(RuntimeError, match="finalization"):
        client.post("/api/feed-runs", json={"mode": "shadow", "limit": 12})

    assert services.db.scalar("SELECT COUNT(*) FROM feed_runs") == 0
    assert services.db.scalar("SELECT COUNT(*) FROM run_candidates") == 0
    assert services.db.scalar(
        "SELECT active FROM preferences_current WHERE id=?", (preference_id,)
    ) == 1
    assert services.db.scalar(
        "SELECT COUNT(*) FROM preference_events WHERE preference_id=? "
        "AND event_type='EXPIRED'",
        (preference_id,),
    ) == 0

    monkeypatch.setattr(
        services.preferences, "consume_next_run_in_transaction", original_consume
    )
    retried = client.post(
        "/api/feed-runs", json={"mode": "shadow", "limit": 12}
    )
    assert retried.status_code == 200
    assert services.db.scalar(
        "SELECT active FROM preferences_current WHERE id=?", (preference_id,)
    ) == 0


def test_run_audit_captures_title_posterior_watermark_and_immutable_features(api) -> None:
    client, services = api
    services.db.execute(
        "INSERT INTO feature_posteriors"
        "(feature_key,alpha,beta,evidence_count,updated_at) VALUES(?,?,?,?,?)",
        ("tag:unrelated-to-this-pool", 9.0, 2.0, 9.0, now_ms()),
    )
    feed = client.post(
        "/api/feed-runs", json={"mode": "mine", "limit": 2}
    ).json()
    metadata = json.loads(
        services.db.scalar(
            "SELECT metadata_json FROM feed_runs WHERE id=?", (feed["run_id"],)
        )
    )

    assert metadata["candidate_snapshot"][0]["title"]
    assert metadata["posterior_snapshot"]["feature_count"] == len(
        metadata["posterior_snapshot"]["features"]
    )
    assert len(metadata["posterior_snapshot"]["input_hash"]) == 64
    assert "tag:unrelated-to-this-pool" not in {
        item["feature_key"]
        for item in metadata["posterior_snapshot"]["features"]
    }
    assert set(metadata["fact_watermark"]) == {
        "impressions",
        "interaction_events",
        "watch_observations",
        "preference_events",
    }

    first = feed["candidates"][0]
    row = services.db.fetch_one(
        "SELECT payload_json FROM run_candidates WHERE impression_id=?",
        (first["impression_id"],),
    )
    assert row is not None
    snapshot = json.loads(row["payload_json"])["feature_snapshot"]
    assert snapshot["title"] == first["video"]["title"]
    assert {
        "bvid",
        "title",
        "up_mid",
        "up_name",
        "duration",
        "tname",
        "tags",
        "pubdate",
        "stat",
        "source",
    } <= snapshot.keys()

    services.db.execute(
        "UPDATE videos SET title='later mutable title',tags_json='[\"later-tag\"]' "
        "WHERE bvid=?",
        (first["video"]["bvid"],),
    )
    refreshed = client.get(
        f"/api/feed-runs/{feed['run_id']}/candidates"
    ).json()["candidates"][0]
    assert refreshed["video"]["title"] == snapshot["title"]
    assert refreshed["video"]["tags"] == snapshot["tags"]
    assert refreshed["feature_snapshot"] == snapshot


def test_sparse_upsert_returns_the_persisted_merged_feature_state(api) -> None:
    _client, services = api
    repository = services.feed.videos
    rich = repository.upsert(
        {
            "bvid": "BVMERGEDSTATE",
            "title": "rich title",
            "up_mid": 42,
            "up_name": "rich up",
            "duration": 600,
            "tname": "知识",
            "tags": ["深度", "教程"],
            "pubdate": 1_700_000_000,
            "stat": {"view": 10_000, "like": 800},
            "source": "detail",
            "official_position": 9,
        }
    )
    assert rich["tags"] == ["深度", "教程"]

    merged = repository.upsert(
        {
            "bvid": "BVMERGEDSTATE",
            "title": "fresh homepage title",
            "tags": [],
            "stat": {},
            "source": "fixture",
            "official_position": 3,
        }
    )

    assert merged["title"] == "fresh homepage title"
    assert merged["up_mid"] == 42
    assert merged["up_name"] == "rich up"
    assert merged["duration"] == 600
    assert merged["tname"] == "知识"
    assert merged["tags"] == ["深度", "教程"]
    assert merged["stat"] == {"view": 10_000, "like": 800}
    assert merged["source"] == "fixture"
    assert merged["official_position"] == 3


def test_cache_supplement_deduplicates_before_the_query_limit(api, tmp_path: Path) -> None:
    client, services = api
    empty_fixture = tmp_path / "empty-candidates.json"
    empty_fixture.write_text(json.dumps({"items": []}), encoding="utf-8")
    services.feed.fixture.path = empty_fixture
    timestamp = now_ms()

    duplicate = services.feed.videos.upsert(
        {
            "bvid": "BVCACHEDUPE",
            "title": "recent duplicate",
            "up_name": "cache",
            "duration": 120,
            "tname": "游戏",
            "source": "fixture",
        }
    )
    for index in range(120):
        services.db.execute(
            "INSERT INTO candidate_cache"
            "(id,bvid,source,official_position,fetched_at,expires_at,payload_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                f"cache-duplicate-{index}",
                duplicate["bvid"],
                "fixture",
                0,
                timestamp + index,
                timestamp + 86_400_000,
                json_dumps(duplicate),
            ),
        )
    for index in range(12):
        video = services.feed.videos.upsert(
            {
                "bvid": f"BVCACHEUNIQUE{index:02d}",
                "title": f"older unique {index}",
                "up_name": "cache",
                "duration": 120,
                "tname": "游戏",
                "source": "fixture",
            }
        )
        services.db.execute(
            "INSERT INTO candidate_cache"
            "(id,bvid,source,official_position,fetched_at,expires_at,payload_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                f"cache-unique-{index}",
                video["bvid"],
                "fixture",
                index + 1,
                timestamp - 1_000 - index,
                timestamp + 86_400_000,
                json_dumps(video),
            ),
        )

    response = client.post(
        "/api/feed-runs", json={"mode": "shadow", "limit": 12}
    )

    assert response.status_code == 200
    feed = response.json()
    assert len(feed["candidates"]) == 12
    assert len({item["video"]["bvid"] for item in feed["candidates"]}) == 12
    assert feed["provider"]["candidate_pool"]["cache_supplemented"] == 13


def test_manual_cache_deduplicates_before_its_pool_limit(api, tmp_path: Path) -> None:
    client, services = api
    empty_fixture = tmp_path / "empty-manual-candidates.json"
    empty_fixture.write_text(json.dumps({"items": []}), encoding="utf-8")
    services.feed.fixture.path = empty_fixture
    timestamp = now_ms()
    videos = []
    for index in range(12):
        video = services.feed.videos.upsert(
            {
                "bvid": f"BVMANUALUNIQUE{index:02d}",
                "title": f"manual {index}",
                "up_name": "manual",
                "duration": 120,
                "source": "manual",
            }
        )
        videos.append(video)
        services.db.execute(
            "INSERT INTO candidate_cache"
            "(id,bvid,source,official_position,fetched_at,expires_at,payload_json) "
            "VALUES(?,?,?,?,?,NULL,?)",
            (
                f"manual-unique-{index}", video["bvid"], "manual", index,
                timestamp - 1_000 - index, json_dumps(video),
            ),
        )
    for index in range(30):
        services.db.execute(
            "INSERT INTO candidate_cache"
            "(id,bvid,source,official_position,fetched_at,expires_at,payload_json) "
            "VALUES(?,?,?,?,?,NULL,?)",
            (
                f"manual-duplicate-{index}", videos[0]["bvid"], "manual", 0,
                timestamp + index, json_dumps(videos[0]),
            ),
        )

    feed = client.post(
        "/api/feed-runs", json={"mode": "shadow", "limit": 12}
    ).json()

    assert len(feed["candidates"]) == 12
    assert feed["provider"]["manual_injected"] == 12
