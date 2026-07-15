from __future__ import annotations

import math
from datetime import datetime

import pytest

from backend.bililens.config import SHANGHAI
from backend.bililens.recommender import (
    Posterior,
    Recommender,
    context_bucket,
    context_shrink,
    preference_matches,
    satisfaction_reward,
    team_draft_interleave,
)


def _candidate(index: int, *, up_mid: int | None = None) -> dict[str, object]:
    return {
        "bvid": f"BV1TEST{index:03d}",
        "title": f"Minecraft survival episode {index}",
        "up_mid": up_mid if up_mid is not None else index,
        "up_name": f"UP {up_mid if up_mid is not None else index}",
        "duration": 120 + index * 30,
        "tname": "游戏",
        "tags": ["Minecraft", "生存", f"系列{index % 3}"],
        "official_position": index,
    }


def test_satisfaction_reward_balances_short_and_long_videos() -> None:
    short_half = satisfaction_reward(15, 30)
    long_attention = satisfaction_reward(1200, 2400)

    assert short_half == pytest.approx(
        0.5 * (math.log(16) / math.log(1201)) + 0.5 * 0.5
    )
    assert short_half == pytest.approx(0.4455, abs=0.001)
    assert long_attention == pytest.approx(0.75)
    assert short_half < long_attention
    assert satisfaction_reward(-10, 30) == 0
    assert satisfaction_reward(9999, 30) == 1


def test_semantic_model_only_supplies_condition_match_not_rank_order() -> None:
    preference = {
        "id": "pref-semantic",
        "scope_type": "semantic",
        "scope_value": "太肝",
    }
    video = {
        **_candidate(1),
        "title": "普通标题",
        "tags": ["游戏"],
        "_semantic_matches": {"pref-semantic": 0.82},
    }

    assert preference_matches(preference, video) == pytest.approx(0.82)


@pytest.mark.parametrize(
    ("hour", "expected"),
    [(0, "00_05"), (4, "00_05"), (5, "05_11"), (11, "11_14"), (14, "14_18"), (18, "18_24"), (23, "18_24")],
)
def test_context_bucket_boundaries(hour: int, expected: str) -> None:
    assert context_bucket(datetime(2026, 7, 15, hour, tzinfo=SHANGHAI)) == expected


def test_sparse_context_shrinks_toward_global_mean() -> None:
    assert context_shrink(0.9, 0.4, n=0) == pytest.approx(0.4)
    assert context_shrink(0.9, 0.4, n=12) == pytest.approx(0.65)
    assert context_shrink(0.9, 0.4, n=120) == pytest.approx(
        0.4 + (120 / 132) * 0.5
    )


def test_rank_is_reproducible_for_one_run_seed() -> None:
    candidates = [_candidate(index, up_mid=1 if index < 4 else index) for index in range(10)]
    recommender = Recommender(
        posteriors={
            "global": Posterior(alpha=4, beta=3, evidence_count=20),
            "tag:minecraft": Posterior(alpha=8, beta=2, evidence_count=10),
        }
    )
    at = datetime(2026, 7, 15, 20, 0, tzinfo=SHANGHAI)

    first = recommender.rank(candidates, seed=1729, at=at, limit=8)
    second = recommender.rank(candidates, seed=1729, at=at, limit=8)

    assert [item.candidate["bvid"] for item in first] == [
        item.candidate["bvid"] for item in second
    ]
    assert [item.final_score for item in first] == pytest.approx(
        [item.final_score for item in second]
    )
    assert [item.exploration for item in first] == [item.exploration for item in second]
    assert sum(item.candidate["up_mid"] == 1 for item in first[:8]) <= 2


def test_rerank_never_breaks_strict_two_cards_per_up_cap() -> None:
    candidates = [_candidate(index, up_mid=7) for index in range(8)]

    ranked = Recommender().rank(
        candidates,
        seed=7,
        at=datetime(2026, 7, 15, 20, 0, tzinfo=SHANGHAI),
        limit=8,
    )

    assert len(ranked) == 2
    assert all(item.candidate["up_mid"] == 7 for item in ranked)


def test_team_draft_is_deterministic_unique_and_uses_same_snapshot() -> None:
    official = [_candidate(index) for index in range(8)]
    mine = list(reversed(official))

    first = team_draft_interleave(official, mine, seed=42, limit=8)
    second = team_draft_interleave(official, mine, seed=42, limit=8)

    assert first == second
    assert len({video["bvid"] for video, _ in first}) == 8
    assert {video["bvid"] for video, _ in first} == {video["bvid"] for video in official}
    assert {owner for _, owner in first} == {"bili", "mine"}
