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
        exposures = int(self.db.scalar("SELECT COUNT(*) FROM impressions WHERE occurred_at>=?", (since,)) or 0)
        clicks = int(self.db.scalar(
            "SELECT COUNT(DISTINCT impression_id) FROM interaction_events WHERE event_type='CLICK' AND occurred_at>=?",
            (since,),
        ) or 0)
        # History-sync progress is exact; a client-side away-time estimate must
        # never shadow it just because it was observed later.
        rows = self.db.fetch_all(
            "WITH latest_watch AS ("
            " SELECT * FROM (SELECT w.*,ROW_NUMBER() OVER(PARTITION BY impression_id "
            " ORDER BY (source_observation_id LIKE 'history:%') DESC,observed_at DESC,id DESC) AS rn "
            " FROM watch_observations w "
            " WHERE ambiguous=0 AND impression_id IS NOT NULL) WHERE rn=1) "
            "SELECT r.ranker,f.mode,i.id AS impression_id,i.occurred_at,COALESCE(w.reward,0) AS reward,"
            "w.progress,w.duration,EXISTS(SELECT 1 FROM interaction_events e "
            " WHERE e.impression_id=i.id AND e.event_type='CLICK') AS clicked "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id JOIN feed_runs f ON f.id=r.run_id "
            "LEFT JOIN latest_watch w ON w.impression_id=i.id WHERE i.occurred_at>=?",
            (since,),
        )
        inter_rows = [row for row in rows if row["mode"] == "interleaving"]
        by_team = {"bili": [], "mine": []}
        bounce_by_team = {"bili": [0, 0], "mine": [0, 0]}
        attributed = sum(row["progress"] is not None for row in rows)
        attributed_interleaving = 0
        total_bounces = total_clicked_with_watch = 0
        for row in rows:
            if row["clicked"] and row["duration"]:
                total_clicked_with_watch += 1
                if (row["duration"] if row["progress"] == -1 else max(0, row["progress"] or 0)) / row["duration"] < 0.1:
                    total_bounces += 1
        for row in inter_rows:
            by_team.setdefault(row["ranker"], []).append(float(row["reward"]))
            if row["progress"] is not None:
                attributed_interleaving += 1
            if row["clicked"] and row["duration"]:
                bounce_by_team.setdefault(row["ranker"], [0, 0])[1] += 1
                progress = row["duration"] if row["progress"] == -1 else max(0, row["progress"] or 0)
                if progress / row["duration"] < 0.1:
                    bounce_by_team[row["ranker"]][0] += 1
        means = {team: sum(values) / len(values) if values else 0.0 for team, values in by_team.items()}
        lift = (means["mine"] - means["bili"]) / means["bili"] if means["bili"] else 0.0
        rng = random.Random(20260715)
        mine_values, bili_values = by_team["mine"], by_team["bili"]
        probability = 0.5
        if mine_values and bili_values:
            wins = 0
            for _ in range(4000):
                mine = rng.betavariate(1 + sum(mine_values), 1 + len(mine_values) - sum(mine_values))
                bili = rng.betavariate(1 + sum(bili_values), 1 + len(bili_values) - sum(bili_values))
                wins += mine > bili
            probability = wins / 4000
        coverage_rows = self.db.fetch_all(
            "SELECT r.ranker,COUNT(*) AS n,COUNT(DISTINCT COALESCE(v.up_mid,v.up_name)) AS up_n "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id JOIN videos v ON v.bvid=i.bvid "
            "WHERE i.occurred_at>=? AND f.mode='interleaving' GROUP BY r.ranker",
            (since,),
        )
        up_coverage = {row["ranker"]: row["up_n"] / row["n"] if row["n"] else 0 for row in coverage_rows}
        tag_rows = self.db.fetch_all(
            "SELECT r.ranker,COUNT(DISTINCT i.id) AS n,COUNT(DISTINCT j.value) AS tag_n "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id JOIN videos v ON v.bvid=i.bvid "
            "LEFT JOIN json_each(v.tags_json) j WHERE i.occurred_at>=? AND f.mode='interleaving' "
            "GROUP BY r.ranker", (since,)
        )
        tag_coverage = {row["ranker"]: row["tag_n"] / row["n"] if row["n"] else 0 for row in tag_rows}
        def coverage_change(values: Mapping[str, float]) -> float:
            return (
                (values.get("mine", 0) - values.get("bili", 0)) / values["bili"]
                if values.get("bili", 0) else -1.0
            )
        up_coverage_delta = coverage_change(up_coverage)
        tag_coverage_delta = coverage_change(tag_coverage)
        coverage_delta = min(up_coverage_delta, tag_coverage_delta)
        team_bounce = {
            team: values[0] / values[1] if values[1] else 0.0
            for team, values in bounce_by_team.items()
        }
        bounce_ok = bool(bounce_by_team["mine"][1] and bounce_by_team["bili"][1]) and (
            team_bounce["mine"] <= team_bounce["bili"]
        )
        coverage_ok = up_coverage_delta >= -0.10 and tag_coverage_delta >= -0.10
        interleaving_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(i.occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions i JOIN run_candidates r ON r.impression_id=i.id "
            "JOIN feed_runs f ON f.id=r.run_id WHERE i.occurred_at>=? AND f.mode='interleaving'",
            (since,),
        ) or 0)
        sample_ok = attributed_interleaving >= 200 and interleaving_days >= 14
        eligible = sample_ok and lift >= 0.05 and probability >= 0.95 and coverage_ok and bounce_ok
        active_days = int(self.db.scalar(
            "SELECT COUNT(DISTINCT date(occurred_at/1000,'unixepoch','+8 hours')) "
            "FROM impressions WHERE occurred_at>=?", (since,)
        ) or 0)
        daily = self.db.fetch_all(
            "WITH latest_watch AS (SELECT * FROM (SELECT w.*,ROW_NUMBER() OVER(PARTITION BY impression_id "
            "ORDER BY (source_observation_id LIKE 'history:%') DESC,observed_at DESC,id DESC) rn "
            "FROM watch_observations w WHERE ambiguous=0) WHERE rn=1) "
            "SELECT date(i.occurred_at/1000,'unixepoch','+8 hours') AS date,COUNT(*) AS impressions,"
            "COUNT(w.id) AS watches,AVG(COALESCE(w.reward,0)) AS reward FROM impressions i "
            "LEFT JOIN latest_watch w ON w.impression_id=i.id WHERE i.occurred_at>=? GROUP BY date ORDER BY date",
            (since,),
        )
        reasons = self.db.fetch_all(
            "SELECT COALESCE(NULLIF(v.tname,''),'其他') AS label,COUNT(*) AS value FROM interaction_events e "
            "JOIN run_candidates r ON r.impression_id=e.impression_id JOIN videos v ON v.bvid=r.bvid "
            "WHERE e.event_type='CLICK' AND e.occurred_at>=? GROUP BY label ORDER BY value DESC LIMIT 6",
            (since,),
        )
        return {
            "period_days": period_days, "effective_impressions": exposures, "clicks": clicks,
            "weighted_ctr": sum(float(row["reward"]) for row in rows) / exposures if exposures else 0.0,
            "average_reward": sum(float(row["reward"]) for row in rows) / len(rows) if rows else 0.0,
            "bounce_rate": total_bounces / total_clicked_with_watch if total_clicked_with_watch else 0.0,
            "coverage_delta": coverage_delta, "up_coverage_delta": up_coverage_delta,
            "tag_coverage_delta": tag_coverage_delta, "active_days": active_days,
            "attributed_watches": attributed, "daily": daily, "reasons": reasons,
            "interleaving": {"bili_reward": means["bili"], "mine_reward": means["mine"], "mine_win_probability": probability, "relative_lift": lift, "samples": attributed_interleaving, "active_days": interleaving_days, "bounce": team_bounce, "up_coverage": up_coverage, "tag_coverage": tag_coverage, "up_coverage_delta": up_coverage_delta, "tag_coverage_delta": tag_coverage_delta},
            "promotion_gate": {"eligible": eligible, "reward_lift_ok": lift >= 0.05, "probability_ok": probability >= 0.95, "sample_ok": sample_ok, "coverage_ok": coverage_ok, "bounce_ok": bounce_ok},
        }
