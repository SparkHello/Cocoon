from __future__ import annotations

import math
from datetime import datetime

import pytest

from backend.cocoon.config import SHANGHAI
from backend.cocoon.recommender import (
    Posterior,
    Recommender,
    apply_hard_filters,
    context_bucket,
    context_shrink,
    decay_factor,
    examination_propensity,
    position_weight_factor,
    preference_matches,
    prepare_homepage_candidates,
    quality_prior,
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

    assert short_half == pytest.approx(0.5)
    assert long_attention == pytest.approx(0.675)
    assert short_half < long_attention
    assert satisfaction_reward(-10, 30) == 0
    assert satisfaction_reward(9999, 30) == 1
    assert satisfaction_reward(20, 20) == 1
    assert satisfaction_reward(3600, 3600) == 1
    assert satisfaction_reward(1200, 0) == pytest.approx(0.35)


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


def test_tag_rule_falls_back_to_homepage_title_when_tags_are_missing() -> None:
    preference = {
        "id": "pref-title-tag",
        "scope_type": "tag",
        "scope_value": "硬核生存",
        "polarity": "negative",
        "active": True,
        "shadow": False,
        "hard_filter": True,
        "confidence": 0.95,
        "weight": 0.8,
    }
    candidate = {
        **_candidate(1),
        "title": "硬核生存一百天挑战",
        "tags": [],
    }

    assert preference_matches(preference, candidate) == pytest.approx(0.45)
    filtered, status = apply_hard_filters([candidate], [preference])
    assert filtered == []
    assert status["state"] == "all_filtered"
    assert status["removed"] == 1


def test_explicit_preference_layer_stably_changes_homepage_without_learning() -> None:
    candidates = [
        {**_candidate(0), "title": "普通内容", "tags": []},
        {**_candidate(1), "title": "轻松建造实况", "tags": []},
        {**_candidate(2), "title": "另一个普通内容", "tags": ["轻松"]},
    ]
    preference = {
        "id": "pref-next-light",
        "scope_type": "tag",
        "scope_value": "轻松",
        "polarity": "positive",
        "active": True,
        "shadow": False,
        "hard_filter": False,
        "confidence": 0.95,
        "weight": 0.7,
        "lifecycle": "next_run",
    }

    ordered, status = prepare_homepage_candidates(candidates, [preference])

    # Exact tag first, lower-strength title fallback second, unrelated card last.
    assert [item["bvid"] for item in ordered] == [
        candidates[2]["bvid"],
        candidates[1]["bvid"],
        candidates[0]["bvid"],
    ]
    assert status["state"] == "applied"
    assert status["next_run_count"] == 1
    assert status["reordered"] is True
    assert "首页优先" in ordered[0]["_homepage_reason"]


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


def test_all_unseen_features_shrink_to_one_global_draw() -> None:
    first = {**_candidate(0, up_mid=100), "official_position": 0}
    first["tags"] = []
    second = {
        **first,
        "bvid": "BV1OTHER000",
        "up_mid": 200,
        "up_name": "Other UP",
        "tags": ["new-a", "new-b", "new-c", "new-d", "new-e"],
    }
    at = datetime(2026, 7, 15, 20, 0, tzinfo=SHANGHAI)

    scores = Recommender().score([first, second], [], seed=2026, at=at)

    assert scores[0].model_score == pytest.approx(scores[1].model_score)
    # Extra unknown tags no longer receive a novelty bonus in the main rank;
    # cold-start discovery is reserved for the explicit exploration slots.
    assert scores[0].final_score == pytest.approx(scores[1].final_score)


def test_quality_prior_is_scale_and_age_normalized_and_strictly_capped() -> None:
    at = datetime(2026, 7, 15, 20, 0, tzinfo=SHANGHAI)
    published_recently = int(at.timestamp()) - 2 * 86_400
    published_long_ago = int(at.timestamp()) - 200 * 86_400
    medium = {
        **_candidate(1),
        "pubdate": published_recently,
        "stat": {"view": 100_000, "like": 10_000, "coin": 2_000, "favorite": 3_000},
    }
    large = {
        **medium,
        "stat": {"view": 1_000_000, "like": 100_000, "coin": 20_000, "favorite": 30_000},
    }
    old = {**medium, "pubdate": published_long_ago}

    # Equal engagement ratios stay close despite a 10x popularity scale, while
    # the same scale over a shorter age receives a modest velocity advantage.
    assert quality_prior(medium, at) == pytest.approx(quality_prior(large, at), abs=0.015)
    assert quality_prior(medium, at) > quality_prior(old, at)

    [score] = Recommender().score([large], [], seed=9, at=at)
    assert 0 < score.quality_adjustment <= 0.03
    assert "低权重质量先验" in score.reason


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


def test_decay_factor_halves_at_half_life_and_handles_edges() -> None:
    assert decay_factor(0) == 1.0
    assert decay_factor(-5) == 1.0
    assert decay_factor(100, half_life_ms=0) == 1.0
    assert decay_factor(45 * 86_400_000) == pytest.approx(0.5)
    assert decay_factor(2 * 45 * 86_400_000) == pytest.approx(0.25)


def test_examination_propensity_falls_with_position() -> None:
    assert examination_propensity(None) == 1.0
    assert examination_propensity(0) == pytest.approx(1.0)
    assert examination_propensity(1) == pytest.approx(1 / math.log2(3))
    assert examination_propensity(11) == pytest.approx(1 / math.log2(13))
    assert examination_propensity(11) < examination_propensity(1) < 1.0


def test_position_weight_factor_exempts_explicit_and_bounds_uplift() -> None:
    for event_type in ("LIKE", "DISLIKE", "LESS"):
        assert position_weight_factor(event_type, 11) == 1.0
    assert position_weight_factor("WEAK_NEGATIVE_SETTLED", 0) == pytest.approx(1.0)
    assert position_weight_factor("WEAK_NEGATIVE_SETTLED", 11) == pytest.approx(
        1 / math.log2(13)
    )
    assert position_weight_factor("WATCH", 0) == pytest.approx(1.0)
    assert position_weight_factor("WATCH", 1) == pytest.approx(math.log2(3))
    assert position_weight_factor("WATCH", 11) == pytest.approx(2.0)
    assert position_weight_factor("WATCH", None) == 1.0


def test_exploration_slots_displace_the_weakest_cards_not_the_strongest() -> None:
    # Twenty distinct uploaders: eight carry real evidence, the rest are cold.
    candidates = [_candidate(index, up_mid=index) for index in range(20)]
    posteriors: dict[str, Posterior] = {
        "global": Posterior(alpha=1 + 40 * 0.6, beta=1 + 40 * 0.4, evidence_count=40)
    }
    for index in range(8):
        posteriors[f"up:{index}"] = Posterior(
            alpha=1 + 20 * 0.95, beta=1 + 20 * 0.05, evidence_count=20
        )
    at = datetime(2026, 7, 15, 20, 0, tzinfo=SHANGHAI)

    for seed in range(25):
        ranked = Recommender(posteriors=posteriors).rank(
            candidates, seed=seed, at=at, limit=12
        )
        explored = [index for index, item in enumerate(ranked) if item.exploration]
        if not explored:
            continue
        # An uncertain item takes the tail of the feed; the head keeps the
        # strongest cards the ranker actually believes in.
        assert min(explored) >= len(ranked) - 2, f"seed {seed} displaced a top card"
        # Every exploited card outscores the uncertain ones it kept ahead of.
        exploited = [item.final_score for item in ranked if not item.exploration]
        assert min(exploited) >= max(
            item.final_score for item in ranked if item.exploration
        )

        up_counts: dict[object, int] = {}
        for item in ranked:
            up_counts[item.candidate["up_mid"]] = (
                up_counts.get(item.candidate["up_mid"], 0) + 1
            )
        assert max(up_counts.values()) <= 2
