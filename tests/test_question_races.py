from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.cocoon.config import Settings
from backend.cocoon.main import create_app


ROOT = Path(__file__).resolve().parents[1]
NOW = time.time_ns() // 1_000_000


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


def test_concurrent_answers_apply_preferences_once(api) -> None:
    client, services = api
    services.db.execute(
        "INSERT INTO questions(id,scope_key,trigger_json,question,options_json,status,created_at) "
        "VALUES('q-race','tag:x','{}','为什么？','[]','asked',?)",
        (NOW,),
    )

    async def slow_llm(messages, **kwargs):
        # Both concurrent answers pass the pre-transaction status check and
        # interleave at this await before either opens its write transaction.
        await asyncio.sleep(0.05)
        return {
            "actions": [
                {
                    "polarity": "negative",
                    "scope_type": "tag",
                    "scope_value": "肝",
                    "condition": "",
                    "exceptions": [],
                    "weight": 0.8,
                }
            ]
        }

    services.questions.deepseek = SimpleNamespace(
        enabled=True, complete_json=AsyncMock(side_effect=slow_llm)
    )

    async def run_both():
        return await asyncio.gather(
            services.questions.answer("q-race", "太肝了", None),
            services.questions.answer("q-race", "太肝了", None),
        )

    first, second = asyncio.run(run_both())

    assert first["status"] == "answered"
    assert first["preference_ids"]
    assert second == first
    assert services.db.scalar("SELECT COUNT(*) FROM preferences_current") == 1
    assert services.db.scalar(
        "SELECT COUNT(*) FROM question_events WHERE question_id='q-race' "
        "AND event_type='ANSWERED'"
    ) == 1


def test_detect_and_queue_dedupes_repeated_detection(api) -> None:
    client, services = api
    response = client.post("/api/feed-runs", json={"mode": "shadow", "limit": 12})
    assert response.status_code == 200, response.text
    candidates = response.json()["candidates"]
    clicked = candidates[0]
    skipped = candidates[1:4]
    shared_tags = clicked["video"]["tags"]
    for candidate in skipped:
        services.db.execute(
            "UPDATE videos SET tags_json=?,tname=? WHERE bvid=?",
            (
                json.dumps(shared_tags, ensure_ascii=False),
                clicked["video"]["tname"],
                candidate["video"]["bvid"],
            ),
        )
    events = [
        _event(
            f"serious-{index}",
            candidate["impression_id"],
            "SERIOUS_IMPRESSION",
            {"visible_ms": 2500},
        )
        for index, candidate in enumerate(skipped)
    ]
    events.append(
        _event("imp-clicked", clicked["impression_id"], "IMPRESSION", {"visible_ms": 1500})
    )
    events.append(_event("click-clicked", clicked["impression_id"], "CLICK", {}))
    duration = int(clicked["video"]["duration"] or 600)
    events.append(
        _event(
            "watch-clicked",
            clicked["impression_id"],
            "WATCH",
            {"watch_seconds": duration, "duration": duration},
        )
    )
    result = client.post("/api/events/batch", json={"events": events}).json()
    assert result["errors"] == []

    created = services.db.scalar("SELECT COUNT(*) FROM questions")
    assert created == 1

    again = asyncio.run(
        services.questions.detect_and_queue(clicked["impression_id"])
    )
    assert again is None
    assert services.db.scalar("SELECT COUNT(*) FROM questions") == 1
