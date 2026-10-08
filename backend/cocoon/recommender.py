from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from .config import SHANGHAI
from .util import clamp


def satisfaction_reward(watch_seconds: float, duration_seconds: float) -> float:
    """Duration-neutral engagement reward used by the v7 outcome projection.

    Completion keeps a fully watched short or long video at 1. Unknown duration
    can only contribute the attention component, capped at 0.35.
    """
    watch = max(0.0, float(watch_seconds))
    duration = max(0.0, float(duration_seconds))
    completion = min(1.0, watch / duration) if duration > 0 else 0.0
    attention_denominator = min(duration, 1200.0) if duration > 0 else 1200.0
    attention = min(1.0, watch / attention_denominator)
    return clamp(0.65 * completion + 0.35 * attention)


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


def _stat_value(stat: Mapping[str, Any], key: str) -> float:
    try:
        return max(0.0, float(stat.get(key, 0) or 0))
    except (TypeError, ValueError):
        return 0.0


def quality_prior(video: Mapping[str, Any], at: datetime) -> float:
    """Return a conservative, normalized platform-quality prior.

    Engagement is normalized by views, while view velocity is normalized by the
    video's age.  The result deliberately stays neutral when metadata is missing;
    the caller applies a separate, small cap so popularity cannot masquerade as a
    personal preference.
    """
    stat = video.get("stat")
    if not isinstance(stat, Mapping):
        return 0.5
    views = _stat_value(stat, "view")
    if views <= 0:
        return 0.5

    # Coins, favourites and shares are rarer intentional actions than likes;
    # replies/danmaku are weak quality evidence and therefore receive low weight.
    engagement_units = (
        _stat_value(stat, "like")
        + 1.5 * _stat_value(stat, "coin")
        + 1.5 * _stat_value(stat, "favorite")
        + 2.0 * _stat_value(stat, "share")
        + 0.2 * _stat_value(stat, "reply")
        + 0.1 * _stat_value(stat, "danmaku")
    )
    engagement_rate = engagement_units / views
    saturated_rate = 1.0 - math.exp(-engagement_rate / 0.08)
    # Small samples shrink to neutral instead of letting a handful of actions
    # create an extreme prior.
    reliability = views / (views + 2_000.0)
    engagement_score = 0.5 + reliability * (saturated_rate - 0.5)

    raw_pubdate = video.get("pubdate")
    try:
        pubdate = float(raw_pubdate or 0)
    except (TypeError, ValueError):
        pubdate = 0.0
    if pubdate > 10_000_000_000:
        pubdate /= 1_000.0
    age_seconds = at.timestamp() - pubdate if pubdate > 0 else 0.0
    if age_seconds <= 0:
        return clamp(engagement_score)

    age_days = max(1.0, age_seconds / 86_400.0)
    views_per_day = views / age_days
    velocity_score = clamp(math.log1p(views_per_day) / math.log1p(100_000.0))
    # Velocity is useful for cold start, but ratio-based engagement dominates.
    return clamp(0.85 * engagement_score + 0.15 * velocity_score)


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
        evaluated = {
            str(item) for item in video.get("_semantic_evaluated", []) or []
        }
        if preference_id in evaluated or preference.get("hard_filter", False):
            # A completed negative classification is authoritative.  An
            # unevaluated hard rule is handled fail-closed by apply_hard_filters
            # and must not be reinterpreted as a title-only condition here.
            return 0.0
        # Preserve the deterministic literal fallback for soft preferences when
        # cloud classification is unavailable (for example "来点轻松的").
        # This can reorder/downrank but can never bypass a hard exclusion.
        haystack = " ".join(
            [
                str(video.get("title", "")),
                str(video.get("tname", "")),
                *map(str, video.get("tags", [])),
            ]
        ).casefold()
        return 0.8 if value in haystack else 0.0
    tags = _tag_set(video)
    if scope_type == "tag":
        if value in tags:
            return 1.0
        fuzzy = max((0.7 for tag in tags if value in tag or tag in value), default=0.0)
        if fuzzy:
            return fuzzy
        # Homepage recommendation envelopes commonly omit tags.  Title/area are
        # already present in that envelope and provide a safe, lower-strength
        # fallback without issuing detail requests for the entire candidate pool.
        title_and_area = f"{video.get('title', '')} {video.get('tname', '')}".casefold()
        return 0.45 if value in title_and_area else 0.0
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


def _effective_preference(preference: Mapping[str, Any]) -> bool:
    if not preference.get("active", True) or preference.get("shadow", False):
        return False
    try:
        return float(preference.get("confidence", 0.0)) >= 0.55
    except (TypeError, ValueError):
        return False


def _preference_effects(
    preferences: Sequence[Mapping[str, Any]],
    video: Mapping[str, Any],
    *,
    cap: float = 0.35,
) -> tuple[float, list[tuple[Mapping[str, Any], float]]]:
    adjustment = 0.0
    matched: list[tuple[Mapping[str, Any], float]] = []
    for preference in preferences:
        if not _effective_preference(preference) or _matches_exception(preference, video):
            continue
        confidence = float(preference.get("confidence", 0.0))
        confidence_factor = 1.0 if confidence >= 0.75 else 0.5
        match = preference_matches(preference, video)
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
        matched.append((preference, match))
    return max(-cap, min(cap, adjustment)), matched


def apply_hard_filters(
    candidates: Sequence[Mapping[str, Any]], preferences: Sequence[Mapping[str, Any]]
) -> tuple[list[Mapping[str, Any]], dict[str, Any]]:
    hard_filters = [
        preference
        for preference in preferences
        if _effective_preference(preference)
        and preference.get("hard_filter", False)
        and preference.get("polarity") == "negative"
        and float(preference.get("confidence", 0)) >= 0.75
    ]
    if not hard_filters:
        return list(candidates), {
            "state": "not_applied",
            "removed": 0,
            "remaining": len(candidates),
            "active_count": 0,
            "reasons": [],
        }
    output: list[Mapping[str, Any]] = []
    removed = 0
    removed_by: dict[str, int] = {}
    unavailable_by: dict[str, int] = {}
    for candidate in candidates:
        blockers: list[Mapping[str, Any]] = []
        unavailable: list[Mapping[str, Any]] = []
        evaluated = {
            str(preference_id)
            for preference_id in candidate.get("_semantic_evaluated", []) or []
        }
        for preference in hard_filters:
            if _matches_exception(preference, candidate):
                continue
            preference_id = str(preference.get("id", ""))
            if (
                preference.get("scope_type") == "semantic"
                and preference_id not in evaluated
            ):
                # Unknown is not equivalent to a negative classification for a
                # user-requested hard exclusion.  Keep the safety boundary by
                # withholding this candidate until it can be evaluated.
                blockers.append(preference)
                unavailable.append(preference)
            elif preference_matches(preference, candidate) > 0:
                blockers.append(preference)
        blocked = bool(blockers)
        if blocked:
            removed += 1
            for preference in blockers:
                key = str(preference.get("id") or preference.get("scope_value") or "unknown")
                removed_by[key] = removed_by.get(key, 0) + 1
            for preference in unavailable:
                key = str(preference.get("id") or preference.get("scope_value") or "unknown")
                unavailable_by[key] = unavailable_by.get(key, 0) + 1
        else:
            output.append(candidate)
    state = "all_filtered" if not output and candidates else "applied"
    reasons = []
    for preference in hard_filters:
        key = str(preference.get("id") or preference.get("scope_value") or "unknown")
        count = removed_by.get(key, 0)
        unavailable_count = unavailable_by.get(key, 0)
        matched_count = max(0, count - unavailable_count)
        if matched_count:
            reasons.append(
                f"过滤「{preference.get('scope_value')}」{matched_count} 条"
            )
        if unavailable_count:
            reasons.append(
                f"语义规则「{preference.get('scope_value')}」未能验证，"
                f"安全拦截 {unavailable_count} 条"
            )
    return output, {
        "state": state,
        "removed": removed,
        "remaining": len(output),
        "active_count": len(hard_filters),
        "reasons": reasons,
    }


def prepare_homepage_candidates(
    candidates: Sequence[Mapping[str, Any]],
    preferences: Sequence[Mapping[str, Any]],
    *,
    preference_cap: float = 0.35,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Apply the deterministic user-rule layer shared by every feed phase.

    This layer intentionally contains no Thompson samples, learned posterior or
    quality prior.  It lets explicit persistent/next-run instructions affect the
    homepage immediately while keeping the later learning experiment separable.
    """
    filtered, hard_status = apply_hard_filters(candidates, preferences)
    effective = [preference for preference in preferences if _effective_preference(preference)]
    prepared: list[tuple[int, dict[str, Any], float, list[tuple[Mapping[str, Any], float]]]] = []
    match_counts: dict[str, int] = {}
    for index, raw_candidate in enumerate(filtered):
        candidate = dict(raw_candidate)
        adjustment, matches = _preference_effects(
            effective, candidate, cap=preference_cap
        )
        for preference, _strength in matches:
            key = str(preference.get("id") or preference.get("scope_value") or "unknown")
            match_counts[key] = match_counts.get(key, 0) + 1
        candidate["_homepage_preference_adjustment"] = adjustment
        prepared.append((index, candidate, adjustment, matches))

    # Python's sort is stable, so ties preserve the provider's homepage order.
    prepared.sort(key=lambda item: -item[2])
    removed = int(hard_status.get("removed", 0))
    ordered: list[dict[str, Any]] = []
    for _index, candidate, adjustment, matches in prepared:
        positive = [
            str(preference.get("scope_value"))
            for preference, _ in matches
            if preference.get("polarity") == "positive"
        ]
        negative = [
            str(preference.get("scope_value"))
            for preference, _ in matches
            if preference.get("polarity") == "negative"
        ]
        if adjustment > 0 and positive:
            reason = f"明确偏好：首页优先「{'、'.join(positive[:2])}」"
        elif adjustment < 0 and negative:
            reason = f"明确偏好：首页后移「{'、'.join(negative[:2])}」"
        elif matches:
            reason = "明确偏好：首页规则综合调整"
        elif removed:
            reason = "硬筛选后保留首页原序"
        else:
            reason = "首页原始候选顺序"
        candidate["_homepage_reason"] = reason
        ordered.append(candidate)

    before = [str(candidate.get("bvid")) for candidate in filtered]
    after = [str(candidate.get("bvid")) for candidate in ordered]
    reasons = list(hard_status.get("reasons", []))
    for preference in effective:
        key = str(preference.get("id") or preference.get("scope_value") or "unknown")
        count = match_counts.get(key, 0)
        if not count or (
            preference.get("hard_filter") and preference.get("polarity") == "negative"
        ):
            continue
        verb = "优先" if preference.get("polarity") == "positive" else "后移"
        reasons.append(f"{verb}「{preference.get('scope_value')}」{count} 条")

    state = hard_status.get("state", "not_applied")
    if state != "all_filtered":
        state = "applied" if effective else "not_applied"
    return ordered, {
        "state": state,
        "removed": removed,
        "remaining": len(ordered),
        "active_count": len(effective),
        "matched": sum(match_counts.values()),
        "reordered": before != after,
        "reasons": reasons,
        "persistent_count": sum(
            preference.get("lifecycle") != "next_run" for preference in effective
        ),
        "next_run_count": sum(
            preference.get("lifecycle") == "next_run" for preference in effective
        ),
    }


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
    quality_adjustment: float = 0.0
    policy_adjustment: float = 0.0
    exploration: bool = False
    reason: str = ""


@dataclass(slots=True)
class Recommender:
    posteriors: Mapping[str, Posterior | Mapping[str, Any]] = field(default_factory=dict)
    policy_posteriors: Mapping[str, Posterior | Mapping[str, Any]] = field(default_factory=dict)
    mmr_lambda: float = 0.8
    context_k: float = 12.0
    feature_k: float = 6.0
    preference_cap: float = 0.35
    quality_prior_cap: float = 0.03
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

    def _policy_posterior(self, key: str) -> Posterior:
        raw = self.policy_posteriors.get(key)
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
                # Unknown UPs/tags used to receive independent Beta(1,1) draws,
                # which let cold-start randomness dominate the main rank.  Every
                # feature now shrinks toward the run's global draw; contextual
                # crosses shrink more strongly.  Explicit exploration slots below
                # remain the sole source of proactive cold-start exploration.
                sampled = context_shrink(
                    sampled,
                    global_sample,
                    posterior.evidence_count,
                    self.context_k if contextual else self.feature_k,
                )
                sample_cache[key] = sampled
            return sample_cache[key]

        total_evidence = sum(
            self._posterior(key).evidence_count
            for key in sample_cache
        ) + sum(
            (raw.evidence_count if isinstance(raw, Posterior) else float(raw.get("evidence_count", 0)))
            for raw in self.posteriors.values()
        )
        base_weight = max(0.15, 0.35 - 0.20 * min(1.0, total_evidence / 200.0))
        model_weight = 1.0 - base_weight

        count = max(1, len(candidates) - 1)
        output: list[Score] = []
        for official_index, raw_candidate in enumerate(candidates):
            candidate = dict(raw_candidate)
            official_position = int(candidate.get("official_position", official_index))
            base = clamp(1.0 - official_position / count)
            weighted_samples: list[tuple[float, float]] = []
            for key, weight, contextual in video_features(candidate, at):
                weighted_samples.append((feature_sample(key, contextual), weight))
            total_weight = sum(weight for _, weight in weighted_samples) or 1.0
            model = sum(value * weight for value, weight in weighted_samples) / total_weight

            policy_samples: list[tuple[float, float]] = []
            policy_global = self._policy_posterior("global")
            for key, weight, contextual in video_features(candidate, at):
                posterior = self._policy_posterior(key)
                value = context_shrink(
                    posterior.mean,
                    policy_global.mean,
                    posterior.evidence_count,
                    self.context_k if contextual else self.feature_k,
                )
                policy_samples.append((value, weight))
            policy_weight = sum(weight for _, weight in policy_samples) or 1.0
            policy_score = (
                sum(value * weight for value, weight in policy_samples) / policy_weight
                if policy_samples
                else policy_global.mean
            )
            policy_adjustment = max(
                -0.20, min(0.20, (policy_score - 0.5) * 0.4)
            )

            adjustment, preference_matches_for_candidate = _preference_effects(
                preferences, candidate, cap=self.preference_cap
            )
            matched = [
                f"{preference.get('polarity')}:{preference.get('scope_value')}"
                for preference, _ in preference_matches_for_candidate
            ]
            prior = quality_prior(candidate, at)
            quality_adjustment = min(
                self.quality_prior_cap,
                max(0.0, (prior - 0.5) * 2.0 * self.quality_prior_cap),
            )
            final = clamp(
                base_weight * base
                + model_weight * model
                + adjustment
                + policy_adjustment
                + quality_adjustment
                - float(candidate.get("_recency_penalty", 0))
            )
            reason = "偏好命中 " + "、".join(matched[:2]) if matched else "统计兴趣与多样性"
            if quality_adjustment >= 0.005:
                reason += "；低权重质量先验"
            output.append(
                Score(
                    candidate=candidate,
                    base_score=base,
                    model_score=model,
                    preference_adjustment=adjustment,
                    final_score=final,
                    quality_adjustment=quality_adjustment,
                    policy_adjustment=policy_adjustment,
                    reason=reason,
                )
            )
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
            # Scan from the tail and stop at the first eligible slot, so an
            # uncertain item always displaces the weakest remaining card. The
            # per-UP cap is enforced by prospective_count, so there is no reason
            # to prefer a same-uploader victim at the cost of a stronger slot.
            for index in range(len(selected) - 1, -1, -1):
                victim = selected[index]
                if victim.exploration:
                    continue
                prospective_count = sum(
                    1
                    for other_index, other in enumerate(selected)
                    if other_index != index
                    and str(other.candidate.get("up_mid") or other.candidate.get("up_name"))
                    == new_up
                )
                if prospective_count < 2:
                    replacement_index = index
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


DEFAULT_POSTERIOR_HALF_LIFE_MS = 45 * 86_400_000


def decay_factor(
    elapsed_ms: float, half_life_ms: float = DEFAULT_POSTERIOR_HALF_LIFE_MS
) -> float:
    """Exponential evidence decay; a non-positive half-life disables it."""
    if half_life_ms <= 0 or elapsed_ms <= 0:
        return 1.0
    return 0.5 ** (elapsed_ms / half_life_ms)


POSITION_UPLIFT_CAP = 2.0
POSITION_EXPLICIT_TYPES = frozenset({"LIKE", "DISLIKE", "LESS"})


def examination_propensity(position: int | None) -> float:
    """Estimated probability that a card at this display position was examined."""
    if position is None:
        return 1.0
    return 1.0 / math.log2(max(0, int(position)) + 2)


def position_weight_factor(event_type: str, position: int | None) -> float:
    """Position-debias implicit evidence; deliberate acts need no correction.

    A settled non-click deep in the feed may simply never have been seen, so
    the weak negative is discounted by the examination propensity. Implicit
    positives (watch outcomes) get a bounded inverse-propensity uplift: the
    user had to pass more cards to reach them. Explicit LIKE/DISLIKE/LESS and
    verified Bilibili interactions stay untouched.
    """
    if position is None or event_type in POSITION_EXPLICIT_TYPES:
        return 1.0
    propensity = examination_propensity(position)
    if event_type == "WEAK_NEGATIVE_SETTLED":
        return propensity
    return min(1.0 / propensity, POSITION_UPLIFT_CAP)
