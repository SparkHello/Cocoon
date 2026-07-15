from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from .config import SHANGHAI
from .util import clamp


ALGORITHM_VERSION = "bililens-v1"


def satisfaction_reward(watch_seconds: float, duration_seconds: float) -> float:
    """Reward balances absolute attention and completion for short and long videos."""
    watch = max(0.0, float(watch_seconds))
    duration = max(0.0, float(duration_seconds))
    absolute = min(1.0, math.log1p(watch) / math.log(1201))
    completion = min(1.0, watch / duration) if duration > 0 else 0.0
    return clamp(0.5 * absolute + 0.5 * completion)


def duration_bucket(duration_seconds: int | float) -> str:
    duration = max(0, int(duration_seconds))
    if duration < 60:
        return "lt_1m"
    if duration < 300:
        return "1_5m"
    if duration < 900:
        return "5_15m"
    if duration < 2400:
        return "15_40m"
    return "gte_40m"


def context_bucket(value: datetime) -> str:
    localized = value.replace(tzinfo=SHANGHAI) if value.tzinfo is None else value.astimezone(SHANGHAI)
    hour = localized.hour
    if hour < 5:
        return "00_05"
    if hour < 11:
        return "05_11"
    if hour < 14:
        return "11_14"
    if hour < 18:
        return "14_18"
    return "18_24"


def context_shrink(sample: float, global_mean: float, n: float, k: float = 12.0) -> float:
    weight = max(0.0, n) / (max(0.0, n) + max(0.0, k)) if n or k else 1.0
    return global_mean + weight * (sample - global_mean)


def video_features(video: Mapping[str, Any], at: datetime) -> list[tuple[str, float, bool]]:
    localized_at = at.replace(tzinfo=SHANGHAI) if at.tzinfo is None else at.astimezone(SHANGHAI)
    time_key = context_bucket(localized_at)
    day_key = "weekend" if localized_at.weekday() >= 5 else "weekday"
    duration_key = duration_bucket(video.get("duration", 0))
    features: list[tuple[str, float, bool]] = [
        (f"up:{video.get('up_mid') or video.get('up_name') or 'unknown'}", 3.0, False),
        (f"tname:{video.get('tname') or 'unknown'}", 0.5, False),
        (f"duration:{duration_key}", 0.5, False),
        (f"duration_time:{duration_key}:{time_key}", 0.5, True),
        (f"day:{day_key}", 0.25, True),
    ]
    for tag in list(video.get("tags") or [])[:5]:
        normalized = str(tag).strip().casefold()
        if normalized:
            features.append((f"tag:{normalized}", 1.0, False))
            features.append((f"tag_time:{normalized}:{time_key}", 0.4, True))
            features.append((f"tag_day:{normalized}:{day_key}", 0.3, True))
    return features


def _tag_set(video: Mapping[str, Any]) -> set[str]:
    return {str(tag).strip().casefold() for tag in video.get("tags", []) if str(tag).strip()}


def candidate_similarity(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
    left_tags, right_tags = _tag_set(left), _tag_set(right)
    union = left_tags | right_tags
    tag_similarity = len(left_tags & right_tags) / len(union) if union else 0.0
    same_up = bool(left.get("up_mid") and left.get("up_mid") == right.get("up_mid"))
    same_area = bool(left.get("tname") and left.get("tname") == right.get("tname"))
    return clamp(0.55 * tag_similarity + 0.35 * float(same_up) + 0.10 * float(same_area))


def preference_matches(preference: Mapping[str, Any], video: Mapping[str, Any]) -> float:
    scope_type = str(preference.get("scope_type", ""))
    value = str(preference.get("scope_value", "")).strip().casefold()
    if not value:
        return 0.0
    if scope_type == "semantic":
        semantic_matches = video.get("_semantic_matches", {})
        preference_id = str(preference.get("id", ""))
        if isinstance(semantic_matches, Mapping) and preference_id in semantic_matches:
            return clamp(float(semantic_matches[preference_id]))
    tags = _tag_set(video)
    if scope_type == "tag":
        return 1.0 if value in tags else max((0.7 for tag in tags if value in tag or tag in value), default=0.0)
    if scope_type == "up":
        identities = {str(video.get("up_mid", "")).casefold(), str(video.get("up_name", "")).casefold()}
        return 1.0 if value in identities else 0.0
    if scope_type == "tname":
        return 1.0 if value == str(video.get("tname", "")).casefold() else 0.0
    if scope_type == "duration":
        return 1.0 if value == duration_bucket(video.get("duration", 0)) else 0.0
    haystack = " ".join(
        [str(video.get("title", "")), str(video.get("tname", "")), *map(str, video.get("tags", []))]
    ).casefold()
    return 0.8 if value in haystack else 0.0


def _matches_exception(preference: Mapping[str, Any], video: Mapping[str, Any]) -> bool:
    for exception in preference.get("exceptions", []) or []:
        exception_type = str(exception.get("type", ""))
        value = str(exception.get("value", "")).casefold()
        if exception_type == "up" and value in {
            str(video.get("up_mid", "")).casefold(),
            str(video.get("up_name", "")).casefold(),
        }:
            return True
        if exception_type == "tag" and value in _tag_set(video):
            return True
    return False


def apply_hard_filters(
    candidates: Sequence[Mapping[str, Any]], preferences: Sequence[Mapping[str, Any]]
) -> tuple[list[Mapping[str, Any]], dict[str, Any]]:
    hard_filters = [
        preference
        for preference in preferences
        if preference.get("active", True)
        and not preference.get("shadow", False)
        and preference.get("hard_filter", False)
        and preference.get("polarity") == "negative"
        and float(preference.get("confidence", 0)) >= 0.75
    ]
    if not hard_filters:
        return list(candidates), {"state": "not_applied", "removed": 0}
    output: list[Mapping[str, Any]] = []
    removed = 0
    for candidate in candidates:
        blocked = any(
            preference_matches(preference, candidate) > 0
            and not _matches_exception(preference, candidate)
            for preference in hard_filters
        )
        if blocked:
            removed += 1
        else:
            output.append(candidate)
    state = "all_filtered" if not output and candidates else "applied"
    return output, {"state": state, "removed": removed, "remaining": len(output)}


@dataclass(slots=True)
class Posterior:
    alpha: float = 1.0
    beta: float = 1.0
    evidence_count: float = 0.0

    @property
    def mean(self) -> float:
        total = self.alpha + self.beta
        return self.alpha / total if total else 0.5


@dataclass(slots=True)
class Score:
    candidate: dict[str, Any]
    base_score: float
    model_score: float
    preference_adjustment: float
    final_score: float
    exploration: bool = False
    reason: str = ""


@dataclass(slots=True)
class Recommender:
    posteriors: Mapping[str, Posterior | Mapping[str, Any]] = field(default_factory=dict)
    mmr_lambda: float = 0.8
    context_k: float = 12.0
    preference_cap: float = 0.35
    last_filter_status: dict[str, Any] = field(default_factory=dict, init=False)

    def _posterior(self, key: str) -> Posterior:
        raw = self.posteriors.get(key)
        if isinstance(raw, Posterior):
            return raw
        if raw:
            return Posterior(
                alpha=float(raw.get("alpha", 1.0)),
                beta=float(raw.get("beta", 1.0)),
                evidence_count=float(raw.get("evidence_count", 0.0)),
            )
        return Posterior()

    def score(
        self,
        candidates: Sequence[Mapping[str, Any]],
        preferences: Sequence[Mapping[str, Any]],
        *,
        seed: int,
        at: datetime,
    ) -> list[Score]:
        rng = random.Random(seed)
        sample_cache: dict[str, float] = {}
        global_posterior = self._posterior("global")
        global_sample = rng.betavariate(global_posterior.alpha, global_posterior.beta)
        sample_cache["global"] = global_sample

        def feature_sample(key: str, contextual: bool) -> float:
            if key not in sample_cache:
                posterior = self._posterior(key)
                sampled = rng.betavariate(max(posterior.alpha, 1e-6), max(posterior.beta, 1e-6))
                if contextual:
                    sampled = context_shrink(
                        sampled, global_sample, posterior.evidence_count, self.context_k
                    )
                sample_cache[key] = sampled
            return sample_cache[key]

        count = max(1, len(candidates) - 1)
        output: list[Score] = []
        for official_index, raw_candidate in enumerate(candidates):
            candidate = dict(raw_candidate)
            official_position = int(candidate.get("official_position", official_index))
            base = clamp(1.0 - official_position / count)
            weighted_samples: list[tuple[float, float]] = []
            unseen = 0
            for key, weight, contextual in video_features(candidate, at):
                posterior = self._posterior(key)
                unseen += int(posterior.evidence_count <= 0)
                weighted_samples.append((feature_sample(key, contextual), weight))
            total_weight = sum(weight for _, weight in weighted_samples) or 1.0
            model = sum(value * weight for value, weight in weighted_samples) / total_weight
            novelty = min(0.05, unseen * 0.005)

            adjustment = 0.0
            matched: list[str] = []
            for preference in preferences:
                if not preference.get("active", True) or preference.get("shadow", False):
                    continue
                confidence = float(preference.get("confidence", 0.0))
                if confidence < 0.55:
                    continue
                confidence_factor = 1.0 if confidence >= 0.75 else 0.5
                match = preference_matches(preference, candidate)
                if not match:
                    continue
                sign = 1.0 if preference.get("polarity") == "positive" else -1.0
                adjustment += (
                    sign
                    * match
                    * float(preference.get("weight", 0.5))
                    * confidence_factor
                    * 0.15
                )
                matched.append(f"{preference.get('polarity')}:{preference.get('scope_value')}")
            adjustment = max(-self.preference_cap, min(self.preference_cap, adjustment))
            final = clamp(0.35 * base + 0.65 * model + novelty + adjustment)
            reason = "偏好命中 " + "、".join(matched[:2]) if matched else "统计兴趣与多样性"
            output.append(Score(candidate, base, model, adjustment, final, False, reason))
        return output

    def rank(
        self,
        candidates: Sequence[Mapping[str, Any]],
        preferences: Sequence[Mapping[str, Any]] = (),
        *,
        seed: int,
        at: datetime,
        limit: int = 12,
    ) -> list[Score]:
        filtered, self.last_filter_status = apply_hard_filters(candidates, preferences)
        if not filtered:
            return []
        scored = self.score(filtered, preferences, seed=seed, at=at)
        remaining = sorted(scored, key=lambda item: (-item.final_score, item.candidate.get("bvid", "")))
        selected: list[Score] = []
        up_counts: dict[str, int] = {}
        while remaining and len(selected) < limit:
            eligible = [
                item
                for item in remaining
                if up_counts.get(str(item.candidate.get("up_mid") or item.candidate.get("up_name")), 0)
                < 2
            ]
            if not eligible:
                # The diversity contract is strict for the final rerank: it is
                # better to return fewer cards than exceed two from one UP.
                break
            best = max(
                eligible,
                key=lambda item: self.mmr_lambda * item.final_score
                - (1.0 - self.mmr_lambda)
                * max(
                    (candidate_similarity(item.candidate, prior.candidate) for prior in selected),
                    default=0.0,
                ),
            )
            remaining.remove(best)
            selected.append(best)
            up_key = str(best.candidate.get("up_mid") or best.candidate.get("up_name"))
            up_counts[up_key] = up_counts.get(up_key, 0) + 1

        # Exploration stays inside the top 70% of the official baseline and reserves
        # up to two uncertain items without replacing already selected candidates.
        rng = random.Random(seed ^ 0xB11B1)
        top_baseline = sorted(scored, key=lambda item: -item.base_score)[: max(1, math.ceil(len(scored) * 0.7))]
        selected_ids = {str(item.candidate.get("bvid")) for item in selected}
        exploration_pool = [
            item
            for item in top_baseline
            if str(item.candidate.get("bvid")) not in selected_ids
            and any(
                self._posterior(key).evidence_count < 3
                for key, _, contextual in video_features(item.candidate, at)
                if not contextual
            )
        ]
        rng.shuffle(exploration_pool)
        inserted = 0
        for item in exploration_pool:
            if inserted >= 2 or not selected:
                break
            new_up = str(item.candidate.get("up_mid") or item.candidate.get("up_name"))
            replacement_index: int | None = None
            for index in range(len(selected) - 1, -1, -1):
                victim = selected[index]
                if victim.exploration:
                    continue
                victim_up = str(victim.candidate.get("up_mid") or victim.candidate.get("up_name"))
                prospective_count = sum(
                    1
                    for other_index, other in enumerate(selected)
                    if other_index != index
                    and str(other.candidate.get("up_mid") or other.candidate.get("up_name"))
                    == new_up
                )
                if prospective_count < 2:
                    replacement_index = index
                    if victim_up == new_up:
                        break
            if replacement_index is None:
                continue
            item.exploration = True
            item.reason = "探索位：基础候选中的新兴趣信号"
            selected[replacement_index] = item
            inserted += 1
        return selected


def team_draft_interleave(
    bili_order: Sequence[Mapping[str, Any]],
    mine_order: Sequence[Mapping[str, Any]],
    *,
    seed: int,
    limit: int | None = None,
) -> list[tuple[dict[str, Any], str]]:
    """Deterministic Team-Draft Interleaving over the same candidate snapshot."""
    limit = min(len(bili_order), len(mine_order)) if limit is None else max(0, limit)
    teams = ["bili", "mine"]
    if random.Random(seed).random() < 0.5:
        teams.reverse()
    orders = {"bili": list(bili_order), "mine": list(mine_order)}
    cursors = {"bili": 0, "mine": 0}
    chosen: set[str] = set()
    result: list[tuple[dict[str, Any], str]] = []
    turn = 0
    while len(result) < limit:
        owner = teams[turn % 2]
        order = orders[owner]
        candidate: Mapping[str, Any] | None = None
        while cursors[owner] < len(order):
            possible = order[cursors[owner]]
            cursors[owner] += 1
            key = str(possible.get("bvid") or id(possible))
            if key not in chosen:
                candidate = possible
                chosen.add(key)
                break
        if candidate is None:
            other = teams[(turn + 1) % 2]
            order = orders[other]
            while cursors[other] < len(order):
                possible = order[cursors[other]]
                cursors[other] += 1
                key = str(possible.get("bvid") or id(possible))
                if key not in chosen:
                    candidate = possible
                    chosen.add(key)
                    owner = other
                    break
        if candidate is None:
            break
        result.append((dict(candidate), owner))
        turn += 1
    return result


def posterior_updates(
    video: Mapping[str, Any], reward: float, evidence_weight: float, at: datetime
) -> Iterable[tuple[str, float, float]]:
    """Yield additive alpha/beta evidence for replayable posterior projection."""
    bounded_reward = clamp(reward)
    weight = max(0.0, evidence_weight)
    yield "global", weight * bounded_reward, weight * (1.0 - bounded_reward)
    for key, _, _ in video_features(video, at):
        yield key, weight * bounded_reward, weight * (1.0 - bounded_reward)
