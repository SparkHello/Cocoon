from __future__ import annotations

from pathlib import Path

import pytest

from backend.cocoon import preferences as preference_module
from backend.cocoon.db import Database
from backend.cocoon.preferences import PreferenceService, beta_confidence


@pytest.fixture
def preference_service(tmp_path: Path) -> PreferenceService:
    database = Database(tmp_path / "preferences.db")
    database.initialize()
    service = PreferenceService(database)
    try:
        yield service
    finally:
        database.close()


def _action(*, polarity: str = "negative") -> dict[str, object]:
    return {
        "polarity": polarity,
        "scope_type": "tag",
        "scope_value": "太肝",
        "condition": "",
        "exceptions": [],
        "weight": 0.7,
    }


def test_confirmed_preference_uses_independent_beta_confidence(
    preference_service: PreferenceService,
) -> None:
    [preference_id] = preference_service.create_from_actions(
        [_action()], lifecycle="persistent", source="confirmed", evidence_id="instruction-1"
    )

    current = preference_service.list()[0]

    assert current["id"] == preference_id
    assert current["alpha"] == 6
    assert current["beta"] == 2
    assert current["confidence"] == pytest.approx(beta_confidence(6, 2))
    assert current["confidence"] >= 0.75
    assert current["status"] == "effective"
    assert current["weight"] == 0.7


def test_negative_preference_evidence_uses_one_minus_reward(
    preference_service: PreferenceService,
) -> None:
    [preference_id] = preference_service.create_from_actions(
        [_action()], lifecycle="persistent", source="confirmed", evidence_id="instruction-2"
    )

    preference_service.add_evidence(
        preference_id,
        reward=0.8,
        match_strength=0.5,
        signal_quality=0.4,
        evidence_id="watch-1",
    )
    current = preference_service.list()[0]

    # Evidence weight is 0.2. A negative preference receives 0.2 support and
    # 0.8 counter-evidence when the matching video was satisfying.
    assert current["alpha"] == pytest.approx(6 + 0.2 * 0.2)
    assert current["beta"] == pytest.approx(2 + 0.8 * 0.2)
    assert current["evidence_count"] == pytest.approx(0.2)


def test_rebuild_and_rollback_append_compensation_without_deleting_history(
    preference_service: PreferenceService, monkeypatch: pytest.MonkeyPatch
) -> None:
    [preference_id] = preference_service.create_from_actions(
        [_action(polarity="positive")],
        lifecycle="persistent",
        source="confirmed",
        evidence_id="instruction-3",
    )
    created_at = int(
        preference_service.db.scalar(
            "SELECT occurred_at FROM preference_events WHERE preference_id=? AND event_type='CREATED'",
            (preference_id,),
        )
    )
    preference_service.append_event(
        preference_id,
        "WEIGHT_CHANGED",
        {"weight": 0.2},
        source="user",
        occurred_at=created_at + 1_000,
    )
    assert preference_service.list()[0]["weight"] == pytest.approx(0.2)

    preview = preference_service.rollback_preview(created_at)
    assert preview["changes"]
    monkeypatch.setattr(preference_module, "now_ms", lambda: created_at + 2_000)
    result = preference_service.rollback(created_at, preview["preview_token"])

    assert result["rollback_group"].startswith("rollback_")
    assert preference_service.list()[0]["weight"] == pytest.approx(0.7)
    assert preference_service.replay()[preference_id]["weight"] == pytest.approx(0.7)
    events = preference_service.db.fetch_all(
        "SELECT event_type, rollback_group FROM preference_events "
        "WHERE preference_id=? ORDER BY occurred_at, id",
        (preference_id,),
    )
    assert [event["event_type"] for event in events] == [
        "CREATED",
        "WEIGHT_CHANGED",
        "REVERTED",
    ]
    assert events[-1]["rollback_group"] == result["rollback_group"]
    assert preference_service.rebuild()[0]["weight"] == pytest.approx(0.7)


def test_stale_rollback_preview_is_rejected(preference_service: PreferenceService) -> None:
    [preference_id] = preference_service.create_from_actions(
        [_action()], lifecycle="persistent", source="confirmed", evidence_id="instruction-4"
    )
    created_at = int(preference_service.db.scalar("SELECT MIN(occurred_at) FROM preference_events"))
    preview = preference_service.rollback_preview(created_at)
    preference_service.append_event(
        preference_id,
        "WEIGHT_CHANGED",
        {"weight": 0.4},
        source="user",
    )

    with pytest.raises(ValueError, match="预览已过期"):
        preference_service.rollback(created_at, preview["preview_token"])


def test_preference_crud_operations(preference_service: PreferenceService) -> None:
    # 1. Create manual rule
    pref_id = preference_service.create_manual(
        polarity="positive",
        scope_type="tag",
        scope_value="数码测评",
        weight=0.85,
        hard_filter=False,
        lifecycle="persistent",
    )
    assert pref_id
    item = preference_service.list()[0]
    assert item["id"] == pref_id
    assert item["scope_value"] == "数码测评"
    assert item["active"] == 1
    assert item["weight"] == pytest.approx(0.85)

    # 2. Toggle active state
    updated = preference_service.toggle(pref_id)
    assert updated["active"] == 0

    re_updated = preference_service.toggle(pref_id)
    assert re_updated["active"] == 1

    # 3. Update weight and hard_filter
    modified = preference_service.update_preference(pref_id, weight=0.95, hard_filter=True)
    assert modified["weight"] == pytest.approx(0.95)
    assert modified["hard_filter"] == 1

    # 4. Delete preference
    del_res = preference_service.delete(pref_id)
    assert del_res["deleted"] is True
    assert preference_service.list()[0]["active"] == 0
