from __future__ import annotations

import random
from typing import Any, Mapping

from ..db import Database
from ..util import now_ms


class MetricsService:
    def __init__(self, db: Database):
        self.db = db

    def summary(self, period_days: int = 30) -> dict[str, Any]:
        since = now_ms() - max(1, period_days) * 86_400_000
        serious = int(self.db.scalar(
            "SELECT COUNT(*) FROM impressions WHERE serious=1 AND occurred_at>=?", (since,)
        ) or 0)
        clicks = int(self.db.scalar(
            "SELECT COUNT(DISTINCT e.impression_id) FROM interaction_events e "
            "JOIN impressions i ON i.id=e.impression_id WHERE i.serious=1 "
            "AND e.event_type='CLICK' AND i.occurred_at>=?", (since,)
        ) or 0)
        direct = self.db.fetch_one(
            "SELECT COUNT(*) AS rated,SUM(o.satisfaction_rating='worth') AS worth "
            "FROM effective_outcomes o JOIN impressions i ON i.id=o.impression_id "
            "WHERE i.serious=1 AND i.occurred_at>=? AND o.satisfaction_event_id IS NOT NULL",
            (since,),
        ) or {"rated": 0, "worth": 0}
        direct_count, worth_count = int(direct["rated"] or 0), int(direct["worth"] or 0)
        engagement = self.db.fetch_one(
            "SELECT COUNT(*) AS outcomes,AVG(o.watch_reward) AS average_watch_reward "
            "FROM effective_outcomes o JOIN impressions i ON i.id=o.impression_id "
            "WHERE i.serious=1 AND i.occurred_at>=? AND o.watch_observation_id IS NOT NULL",
            (since,),
        ) or {"outcomes": 0, "average_watch_reward": None}
        outcome_count = int(engagement["outcomes"] or 0)
        average_watch_reward = (
            float(engagement["average_watch_reward"])
            if engagement["average_watch_reward"] is not None else None
        )
        utility_score = float(self.db.scalar(
            "SELECT AVG(COALESCE(o.effective_reward,0)) FROM impressions i "
            "LEFT JOIN effective_outcomes o ON o.impression_id=i.id "
            "WHERE i.serious=1 AND i.occurred_at>=?", (since,)
        ) or 0)

        daily_rows = self.db.fetch_all(
            "SELECT date(i.occurred_at/1000,'unixepoch','+8 hours') AS date,COUNT(*) AS impressions,"
            "SUM(o.satisfaction_event_id IS NOT NULL) AS ratings,"
            "SUM(o.satisfaction_rating='worth') AS worth,"
            "SUM(o.watch_observation_id IS NOT NULL) AS watch_outcomes,"
            "AVG(CASE WHEN o.watch_observation_id IS NOT NULL THEN o.watch_reward END) AS watch_reward,"
            "AVG(COALESCE(o.effective_reward,0)) AS utility "
            "FROM impressions i LEFT JOIN effective_outcomes o ON o.impression_id=i.id "
            "WHERE i.serious=1 AND i.occurred_at>=? GROUP BY date ORDER BY date", (since,)
        )
        satisfaction_daily: list[dict[str, Any]] = []
        engagement_daily: list[dict[str, Any]] = []
        utility_daily: list[dict[str, Any]] = []
        for row in daily_rows:
            ratings, watches = int(row["ratings"] or 0), int(row["watch_outcomes"] or 0)
            impressions = int(row["impressions"])
            satisfaction_daily.append({
                "date": row["date"], "ratings": ratings, "worth": int(row["worth"] or 0),
                "worth_rate": int(row["worth"] or 0) / ratings if ratings else None,
            })
            engagement_daily.append({
                "date": row["date"], "outcomes": watches,
                "average_watch_reward": float(row["watch_reward"]) if row["watch_reward"] is not None else None,
                "coverage_rate": watches / impressions,
            })
            utility_daily.append({
                "date": row["date"], "impressions": impressions, "score": float(row["utility"] or 0),
            })

        experiment_rows = self.db.fetch_all(
            "SELECT r.ranker,COALESCE(o.effective_reward,0) AS utility,o.watch_seconds,"
            "o.duration_seconds,(o.impression_id IS NOT NULL) AS has_result,"
            "EXISTS(SELECT 1 FROM interaction_events e WHERE e.impression_id=i.id "
            "AND e.event_type='CLICK') AS clicked FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id JOIN feed_runs f ON f.id=r.run_id "
            "LEFT JOIN effective_outcomes o ON o.impression_id=i.id "
            "WHERE i.serious=1 AND i.occurred_at>=? AND f.mode='interleaving'", (since,)
        )
        by_team: dict[str, list[float]] = {"bili": [], "mine": []}
        bounce_counts: dict[str, list[int]] = {"bili": [0, 0], "mine": [0, 0]}
        valid_results = 0
        for row in experiment_rows:
            team = str(row["ranker"])
            by_team.setdefault(team, []).append(float(row["utility"]))
            valid_results += int(bool(row["has_result"]))
            if row["clicked"] and row["duration_seconds"]:
                bounce_counts.setdefault(team, [0, 0])[1] += 1
                if float(row["watch_seconds"] or 0) / float(row["duration_seconds"]) < 0.1:
                    bounce_counts[team][0] += 1
        means = {team: sum(values) / len(values) if values else 0.0 for team, values in by_team.items()}
        lift = (means["mine"] - means["bili"]) / means["bili"] if means["bili"] else 0.0
        probability = 0.5
        if by_team["mine"] and by_team["bili"]:
            rng, wins = random.Random(20260715), 0
            for _ in range(4000):
                mine = rng.betavariate(1 + sum(by_team["mine"]), 1 + len(by_team["mine"]) - sum(by_team["mine"]))
                bili = rng.betavariate(1 + sum(by_team["bili"]), 1 + len(by_team["bili"]) - sum(by_team["bili"]))
                wins += mine > bili
            probability = wins / 4000

        coverage_rows = self.db.fetch_all(
            "SELECT r.ranker,COUNT(*) AS n,COUNT(DISTINCT COALESCE(v.up_mid,v.up_name)) AS up_n "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id JOIN videos v ON v.bvid=i.bvid "
            "WHERE i.serious=1 AND i.occurred_at>=? AND f.mode='interleaving' GROUP BY r.ranker", (since,)
        )
        up_coverage = {row["ranker"]: row["up_n"] / row["n"] if row["n"] else 0 for row in coverage_rows}
        tag_rows = self.db.fetch_all(
            "SELECT r.ranker,COUNT(DISTINCT i.id) AS n,COUNT(DISTINCT j.value) AS tag_n "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id JOIN videos v ON v.bvid=i.bvid "
            "LEFT JOIN json_each(v.tags_json) j WHERE i.serious=1 AND i.occurred_at>=? "
            "AND f.mode='interleaving' GROUP BY r.ranker", (since,)
        )
        tag_coverage = {row["ranker"]: row["tag_n"] / row["n"] if row["n"] else 0 for row in tag_rows}

        def coverage_change(values: Mapping[str, float]) -> float:
            return ((values.get("mine", 0) - values.get("bili", 0)) / values["bili"] if values.get("bili", 0) else -1.0)

        up_delta, tag_delta = coverage_change(up_coverage), coverage_change(tag_coverage)
        bounce = {team: value[0] / value[1] if value[1] else 0.0 for team, value in bounce_counts.items()}
        bounce_ok = bool(bounce_counts["mine"][1] and bounce_counts["bili"][1]) and bounce["mine"] <= bounce["bili"]
        coverage_ok = up_delta >= -0.10 and tag_delta >= -0.10
        interleaving_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(i.occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE i.serious=1 AND i.occurred_at>=? "
            "AND f.mode='interleaving'", (since,)
        ) or 0)
        sample_ok = valid_results >= 200 and interleaving_days >= 14
        eligible = sample_ok and lift >= 0.05 and probability >= 0.95 and coverage_ok and bounce_ok
        active_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions WHERE serious=1 AND occurred_at>=?", (since,)
        ) or 0)
        reasons = self.db.fetch_all(
            "SELECT COALESCE(NULLIF(v.tname,''),'其他') AS label,COUNT(*) AS value "
            "FROM interaction_events e JOIN impressions i ON i.id=e.impression_id "
            "JOIN run_candidates r ON r.impression_id=e.impression_id JOIN videos v ON v.bvid=r.bvid "
            "WHERE i.serious=1 AND e.event_type='CLICK' AND e.occurred_at>=? "
            "GROUP BY label ORDER BY value DESC LIMIT 6", (since,)
        )
        legacy_daily = [{
            "date": day["date"], "impressions": day["impressions"], "reward": day["score"],
            "watches": next(item["outcomes"] for item in engagement_daily if item["date"] == day["date"]),
        } for day in utility_daily]
        return {
            "period_days": period_days,
            "satisfaction": {"worth": worth_count, "rated": direct_count, "worth_rate": worth_count / direct_count if direct_count else None, "daily": satisfaction_daily},
            "engagement": {"average_watch_reward": average_watch_reward, "outcomes": outcome_count, "serious_impressions": serious, "coverage_rate": outcome_count / serious if serious else 0.0, "daily": engagement_daily},
            "utility": {"score": utility_score, "serious_impressions": serious, "daily": utility_daily},
            "deprecated": True, "effective_impressions": serious, "clicks": clicks,
            "weighted_ctr": utility_score, "average_reward": utility_score,
            "bounce_rate": sum(v[0] for v in bounce_counts.values()) / sum(v[1] for v in bounce_counts.values()) if sum(v[1] for v in bounce_counts.values()) else 0.0,
            "coverage_delta": min(up_delta, tag_delta), "up_coverage_delta": up_delta, "tag_coverage_delta": tag_delta,
            "active_days": active_days, "attributed_watches": outcome_count, "daily": legacy_daily, "reasons": reasons,
            "interleaving": {"bili_reward": means["bili"], "mine_reward": means["mine"], "mine_win_probability": probability, "relative_lift": lift, "samples": valid_results, "active_days": interleaving_days, "bounce": bounce, "up_coverage": up_coverage, "tag_coverage": tag_coverage, "up_coverage_delta": up_delta, "tag_coverage_delta": tag_delta},
            "promotion_gate": {"eligible": eligible, "reward_lift_ok": lift >= 0.05, "probability_ok": probability >= 0.95, "sample_ok": sample_ok, "coverage_ok": coverage_ok, "bounce_ok": bounce_ok},
        }
