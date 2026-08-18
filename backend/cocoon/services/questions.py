from __future__ import annotations

from datetime import datetime
from typing import Any

from ..config import SHANGHAI
from ..db import Database
from ..llm import DeepSeekAdapter, DeterministicLLM, KimiAdapter, LLMError
from ..models import InstructionAction
from ..preferences import PreferenceService
from ..recommender import candidate_similarity, preference_matches
from ..util import clamp, json_dumps, json_loads, new_id, now_ms
from .videos import VideoRepository


class QuestionService:
    def __init__(
        self,
        db: Database,
        preferences: PreferenceService,
        kimi: KimiAdapter | None = None,
        deepseek: DeepSeekAdapter | None = None,
    ):
        self.db, self.preferences, self.kimi, self.deepseek = db, preferences, kimi, deepseek
        self.fallback = DeterministicLLM()

    def rebuild_states(self) -> int:
        """Rebuild mutable question status from the append-only question event log."""
        rebuilt = 0
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE questions SET status='pending',answer_json=NULL,extracted_json='[]',"
                "asked_at=NULL,answered_at=NULL,ignored_count=0,cooldown_until=NULL"
            )
            events = connection.execute(
                "SELECT * FROM question_events ORDER BY occurred_at,id"
            ).fetchall()
            ignored_counts: dict[str, int] = {}
            for raw in events:
                event = dict(raw)
                question_id = str(event["question_id"])
                payload = json_loads(event.get("payload_json"), {})
                if event["event_type"] == "ASKED":
                    connection.execute(
                        "UPDATE questions SET status='asked',asked_at=? WHERE id=?",
                        (event["occurred_at"], question_id),
                    )
                elif event["event_type"] == "ANSWERED":
                    connection.execute(
                        "UPDATE questions SET status='answered',answer_json=?,extracted_json=?,"
                        "answered_at=? WHERE id=?",
                        (
                            json_dumps({
                                "answer": payload.get("answer", ""),
                                "option_id": payload.get("option_id"),
                            }),
                            json_dumps(payload.get("preference_ids", [])),
                            event["occurred_at"],
                            question_id,
                        ),
                    )
                elif event["event_type"] == "IGNORED":
                    count = ignored_counts.get(question_id, 0) + 1
                    ignored_counts[question_id] = count
                    cooldown = (
                        int(event["occurred_at"]) + 7 * 86_400_000 if count >= 2 else None
                    )
                    connection.execute(
                        "UPDATE questions SET status='ignored',ignored_count=?,cooldown_until=? "
                        "WHERE id=?",
                        (count, cooldown, question_id),
                    )
                rebuilt += 1
        return rebuilt

    def queue_conflicted_preferences(self) -> int:
        timestamp = now_ms()
        queued = 0
        rows = self.db.fetch_all(
            "SELECT * FROM preferences_current WHERE active=1 AND evidence_count>=3 AND confidence<0.35"
        )
        for preference in rows:
            scope_key = f"preference-review:{preference['id']}"
            if self.db.scalar(
                "SELECT 1 FROM questions WHERE scope_key=? AND created_at>=? LIMIT 1",
                (scope_key, timestamp - 30 * 86_400_000),
            ):
                continue
            question_id = new_id("question")
            self.db.execute(
                "INSERT INTO questions(id,scope_key,trigger_json,question,options_json,status,created_at) "
                "VALUES(?,?,?,?,?,'pending',?)",
                (
                    question_id,
                    scope_key,
                    json_dumps({"type": "preference_conflict", "preference_id": preference["id"]}),
                    f"最近的选择似乎和“{preference['scope_value']}”这条偏好不太一致，要怎么处理？",
                    json_dumps([
                        {"id": "retain", "label": "继续保留"},
                        {"id": "temporary", "label": "改成仅下一轮"},
                        {"id": "deactivate", "label": "停用这条偏好"},
                    ]),
                    timestamp,
                ),
            )
            queued += 1
        direction_rows = self.db.fetch_all(
            "SELECT * FROM preferences_current "
            "WHERE active=1 AND evidence_count>=5 AND confidence>=0.65 "
            "AND scope_type IN ('tag','up','tname')"
        )
        for preference in direction_rows:
            scope_type = str(preference["scope_type"])
            scope_value = str(preference["scope_value"]).strip().casefold()
            if scope_type == "tag":
                feature_key = f"tag:{scope_value}"
            elif scope_type == "up":
                feature_key = f"up:{scope_value}"
            else:
                feature_key = f"tname:{scope_value}"
            posterior = self.db.fetch_one(
                "SELECT alpha,beta FROM feature_posteriors WHERE feature_key=?",
                (feature_key,),
            )
            if not posterior:
                continue
            mean = float(posterior["alpha"]) / max(1e-9, float(posterior["alpha"]) + float(posterior["beta"]))
            positive = preference["polarity"] == "positive"
            conflicted = (positive and mean < 0.40) or (not positive and mean > 0.60)
            if not conflicted:
                continue
            scope_key = f"preference-direction:{preference['id']}"
            if self.db.scalar(
                "SELECT 1 FROM questions WHERE scope_key=? AND created_at>=? LIMIT 1",
                (scope_key, timestamp - 14 * 86_400_000),
            ):
                continue
            verb = "多看" if positive else "少看"
            observed = "实际很少点开" if positive else "实际经常点开"
            question_id = new_id("question")
            self.db.execute(
                "INSERT INTO questions(id,scope_key,trigger_json,question,options_json,status,created_at) "
                "VALUES(?,?,?,?,?,'pending',?)",
                (
                    question_id,
                    scope_key,
                    json_dumps({
                        "type": "preference_direction_conflict",
                        "preference_id": preference["id"],
                        "posterior_mean": round(mean, 3),
                    }),
                    f"你说过想{verb}「{preference['scope_value']}」，但{observed}。要调整这条偏好吗？",
                    json_dumps([
                        {"id": "retain", "label": "保留偏好，我会注意的"},
                        {"id": "flip", "label": "反转偏好方向"},
                        {"id": "deactivate", "label": "停用这条偏好"},
                    ]),
                    timestamp,
                ),
            )
            queued += 1
        return queued

    async def detect_and_queue(
        self, impression_id: str, *, qualifying_reward: float | None = None
    ) -> dict[str, Any] | None:
        clicked_row = self.db.fetch_one(
            "SELECT i.occurred_at,r.run_id,r.bvid,v.*,"
            "(SELECT MIN(e.occurred_at) FROM interaction_events e "
            " WHERE e.impression_id=i.id AND e.event_type='CLICK') AS clicked_at "
            "FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id JOIN videos v ON v.bvid=r.bvid "
            "WHERE i.id=?",
            (impression_id,),
        )
        if not clicked_row or (
            clicked_row.get("clicked_at") is None and qualifying_reward is None
        ):
            return None
        latest_reward = float(self.db.scalar(
            "SELECT reward FROM watch_observations WHERE impression_id=? AND ambiguous=0 "
            "ORDER BY (source_observation_id LIKE 'history:%') DESC,observed_at DESC,id DESC LIMIT 1",
            (impression_id,)
        ) or 0)
        if qualifying_reward is not None:
            latest_reward = max(latest_reward, clamp(float(qualifying_reward)))
        if latest_reward < 0.6:
            return None
        clicked = VideoRepository.from_row(clicked_row)
        reference_at = int(clicked_row.get("clicked_at") or now_ms())
        recent_rows = self.db.fetch_all(
            "SELECT i.id AS impression_id,i.occurred_at,r.bvid,v.* FROM impressions i "
            "JOIN run_candidates r ON r.impression_id=i.id JOIN videos v ON v.bvid=r.bvid "
            "WHERE i.serious=1 AND i.occurred_at<=? ORDER BY i.occurred_at DESC LIMIT 12",
            (reference_at,),
        )
        skipped: list[dict[str, Any]] = []
        for row in recent_rows:
            if row["impression_id"] == impression_id:
                continue
            was_clicked = self.db.scalar(
                "SELECT 1 FROM interaction_events WHERE impression_id=? AND event_type='CLICK' LIMIT 1",
                (row["impression_id"],),
            )
            video = VideoRepository.from_row(row)
            if not was_clicked and candidate_similarity(clicked, video) >= 0.4:
                video["impression_id"] = row["impression_id"]
                skipped.append(video)
        if len(skipped) < 3:
            return None
        active = [
            preference for preference in self.preferences.list(active_only=True)
            if float(preference.get("confidence", 0)) >= 0.75
        ]
        run_metadata = self.db.scalar(
            "SELECT metadata_json FROM feed_runs WHERE id=?", (clicked_row["run_id"],)
        )
        snapshot_preferences = json_loads(run_metadata, {}).get("applied_preferences", [])
        active.extend(
            preference for preference in snapshot_preferences
            if float(preference.get("confidence", 0)) >= 0.75
            and all(existing.get("id") != preference.get("id") for existing in active)
        )
        if any(
            preference.get("polarity") == "positive" and preference_matches(preference, clicked)
            for preference in active
        ):
            return None
        if any(
            preference.get("polarity") == "negative"
            and sum(bool(preference_matches(preference, item)) for item in skipped) >= 3
            for preference in active
        ):
            return None
        clicked_tags = {str(tag).casefold(): str(tag) for tag in clicked.get("tags", [])}
        tag_counts: dict[str, int] = {}
        for item in skipped:
            for tag in item.get("tags", []):
                normalized = str(tag).casefold()
                if normalized in clicked_tags:
                    tag_counts[normalized] = tag_counts.get(normalized, 0) + 1
        shared_tag = max(tag_counts, key=tag_counts.get) if tag_counts else None
        scope_key = (
            f"tag:{shared_tag}" if shared_tag else f"tname:{str(clicked.get('tname') or 'similar').casefold()}"
        )
        timestamp = now_ms()
        duplicate = self.db.scalar(
            "SELECT 1 FROM questions WHERE scope_key=? AND created_at>=? LIMIT 1",
            (scope_key, timestamp - 30 * 86_400_000),
        )
        if duplicate:
            return None
        recent_outcomes = self.db.fetch_all(
            "SELECT event_type,occurred_at FROM question_events WHERE event_type IN ('ANSWERED','IGNORED') "
            "ORDER BY occurred_at DESC LIMIT 2"
        )
        if (
            len(recent_outcomes) == 2
            and all(row["event_type"] == "IGNORED" for row in recent_outcomes)
            and timestamp - recent_outcomes[0]["occurred_at"] < 7 * 86_400_000
        ):
            return None
        skipped_ups = {item.get("up_name") for item in skipped}
        differences = []
        if clicked.get("up_name") not in skipped_ups:
            differences.append("UP 主不同")
        if clicked.get("duration") and skipped:
            average = sum(item.get("duration", 0) for item in skipped) / len(skipped)
            if abs(clicked["duration"] - average) >= 300:
                differences.append("视频时长明显不同")
        if self.deepseek and self.deepseek.enabled:
            try:
                public_fields = ("title", "up_name", "duration", "tname", "tags")
                extracted = await self.deepseek.complete_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                "比较一次视频选择：用户认真跳过至少3条相似视频后满意观看了另一条。"
                                "只提取候选元数据能直接支持的可解释差异，不猜测人格或身份。"
                                "只返回JSON {differences:[string]}，最多3项。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": json_dumps(
                                {
                                    "clicked": {key: clicked.get(key) for key in public_fields},
                                    "skipped": [
                                        {key: item.get(key) for key in public_fields}
                                        for item in skipped[:12]
                                    ],
                                }
                            ),
                        },
                    ],
                    max_tokens=240,
                )
                cloud_differences = [
                    str(item).strip()[:80]
                    for item in extracted.get("differences", [])[:3]
                    if isinstance(item, str) and item.strip()
                ]
                if cloud_differences:
                    differences = cloud_differences
            except (LLMError, TypeError):
                pass
        if not differences:
            return None
        generated = self.fallback.question(
            "、".join(differences) or "同主题下选择不同", clicked["title"], len(skipped)
        )
        if self.kimi and self.kimi.enabled:
            try:
                cloud = await self.kimi.complete_json(
                    [
                        {"role": "system", "content": "把给定的固定原因写成自然、中性、不评判用户的一个中文问题。只返回JSON {question}，不要新增或改写原因。"},
                        {"role": "user", "content": json_dumps({"clicked": clicked["title"], "skipped_count": len(skipped), "differences": differences})},
                    ],
                    max_tokens=300,
                )
                if isinstance(cloud.get("question"), str) and cloud["question"].strip():
                    generated["question"] = cloud["question"].strip()[:240]
            except LLMError:
                pass
        question_id = new_id("question")
        trigger = {
            "clicked_impression_id": impression_id, "clicked_bvid": clicked["bvid"],
            "clicked_up": clicked.get("up_name"), "clicked_title": clicked["title"],
            "skipped_impression_ids": [item["impression_id"] for item in skipped],
            "reward": latest_reward, "differences": differences,
        }
        insert_sql = (
            "INSERT INTO questions(id,scope_key,trigger_json,question,options_json,status,created_at) "
            "VALUES(?,?,?,?,?,'pending',?)"
        )
        with self.db.transaction() as connection:
            # Re-check the 30-day duplicate window inside the write
            # transaction: the earlier check raced with concurrent queueing
            # across the LLM awaits above.
            duplicate = connection.execute(
                "SELECT 1 FROM questions WHERE scope_key=? AND created_at>=? LIMIT 1",
                (scope_key, timestamp - 30 * 86_400_000),
            ).fetchone()
            if duplicate:
                return None
            connection.execute(
                insert_sql,
                (question_id, scope_key, json_dumps(trigger), generated["question"], json_dumps(generated["options"]), timestamp),
            )
        return {"id": question_id, "scope_key": scope_key, "question": generated["question"]}

    def next(self) -> dict[str, Any] | None:
        self.queue_conflicted_preferences()
        timestamp = now_ms()
        row = self.db.fetch_one(
            "SELECT * FROM questions WHERE status IN ('pending','asked') "
            "AND (cooldown_until IS NULL OR cooldown_until<=?) ORDER BY "
            "CASE status WHEN 'asked' THEN 0 ELSE 1 END, created_at LIMIT 1",
            (timestamp,),
        )
        if not row:
            return None
        if row["status"] == "pending":
            last = self.db.scalar("SELECT MAX(asked_at) FROM questions WHERE asked_at IS NOT NULL")
            today = self.db.scalar(
                "SELECT COUNT(*) FROM questions WHERE asked_at>=?",
                (int(datetime.now(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000),),
            )
            if (last and timestamp - int(last) < 4 * 3_600_000) or int(today or 0) >= 1:
                return None
            with self.db.transaction() as connection:
                connection.execute(
                    "UPDATE questions SET status='asked',asked_at=? WHERE id=?",
                    (timestamp, row["id"]),
                )
                connection.execute(
                    "INSERT INTO question_events"
                    "(id,question_id,event_type,occurred_at,payload_json) VALUES(?,?,?,?, '{}')",
                    (new_id("qe"), row["id"], "ASKED", timestamp),
                )
        return {
            "id": row["id"], "question": row["question"],
            "options": json_loads(row["options_json"], []), "scope_key": row["scope_key"],
        }

    async def answer(
        self, question_id: str, answer: str, option_id: str | None
    ) -> dict[str, Any]:
        row = self.db.fetch_one("SELECT * FROM questions WHERE id=?", (question_id,))
        if not row:
            raise KeyError(question_id)
        if row["status"] == "answered":
            return {
                "question_id": question_id,
                "status": "answered",
                "preference_ids": json_loads(row.get("extracted_json"), []),
            }
        if row["status"] not in {"pending", "asked"}:
            raise ValueError("question is no longer answerable")
        actions: list[InstructionAction] = []
        preference_event: tuple[str, str, dict[str, Any]] | None = None
        trigger = json_loads(row["trigger_json"], {})
        if trigger.get("type") == "preference_conflict":
            preference_id = str(trigger["preference_id"])
            if option_id == "deactivate":
                preference_event = (
                    preference_id, "DEACTIVATED", {"question_id": question_id}
                )
            elif option_id == "temporary":
                preference_event = (
                    preference_id,
                    "CONFIRMED",
                    {
                        "lifecycle": "next_run", "consume_after_run": 1,
                        "alpha": 6.0, "beta": 2.0, "evidence_count": 0.0,
                        "question_id": question_id,
                    },
                )
            else:
                preference_event = (
                    preference_id,
                    "CONFIRMED",
                    {
                        "alpha": 6.0, "beta": 2.0, "evidence_count": 0.0,
                        "question_id": question_id,
                    },
                )
            actions = []
        elif trigger.get("type") == "preference_direction_conflict":
            preference_id = str(trigger["preference_id"])
            if option_id == "deactivate":
                preference_event = (
                    preference_id, "DEACTIVATED", {"question_id": question_id}
                )
            elif option_id == "flip":
                low_engagement = trigger.get("posterior_mean", 0.5) < 0.5
                preference_event = (
                    preference_id,
                    "CONFIRMED",
                    {
                        "polarity": "negative" if low_engagement else "positive",
                        "alpha": 2.0 if low_engagement else 6.0,
                        "beta": 6.0 if low_engagement else 2.0,
                        "question_id": question_id,
                    },
                )
            else:
                preference_event = (
                    preference_id,
                    "CONFIRMED",
                    {"question_id": question_id},
                )
            actions = []
        elif option_id == "effort":
            actions = [InstructionAction(polarity="negative", scope_type="semantic", scope_value="太肝", condition="投入度高或长篇连载", weight=0.8)]
        elif option_id == "up_style" and trigger.get("clicked_up"):
            actions = [InstructionAction(polarity="positive", scope_type="up", scope_value=str(trigger["clicked_up"]), weight=0.8)]
        elif option_id == "packaging":
            actions = [InstructionAction(
                polarity="positive",
                scope_type="semantic",
                scope_value="标题或封面更吸引",
                condition="标题或封面表达清晰、能快速说明看点",
                weight=0.6,
            )]
        elif answer:
            if self.deepseek and self.deepseek.enabled:
                try:
                    payload = await self.deepseek.complete_json(
                        [
                            {
                                "role": "system",
                                "content": (
                                    "把用户对一次推荐差异问题的回答拆成最多3个偏好动作。"
                                    "只返回JSON {actions:[{polarity,scope_type,scope_value,condition,"
                                    "exceptions,weight,hard_filter}]}。polarity 只能是 positive 或 "
                                    "negative；scope_type 只能是 tag、up、tname、duration、semantic "
                                    "之一，拿不准就用 semantic；condition 与 exceptions 没有内容时分别"
                                    "用空字符串和空数组，不要输出 null。不要补充用户未表达的偏好。"
                                ),
                            },
                            {
                                "role": "user",
                                "content": json_dumps(
                                    {
                                        "answer": answer,
                                        "known_differences": trigger.get("differences", []),
                                        "clicked_title": trigger.get("clicked_title"),
                                    }
                                ),
                            },
                        ],
                        max_tokens=420,
                    )
                    actions = [
                        InstructionAction.model_validate(item)
                        for item in payload.get("actions", [])[:3]
                    ]
                except (LLMError, ValueError, TypeError):
                    actions = []
            if not actions:
                actions = self.fallback.parse_instruction(answer).actions
        timestamp = now_ms()
        with self.db.transaction() as connection:
            # The status check above races with concurrent answers across the
            # LLM await; claim the question atomically inside the write
            # transaction so a double-answer cannot double-apply preferences.
            claimed = connection.execute(
                "UPDATE questions SET status='answered',answer_json=?,answered_at=? "
                "WHERE id=? AND status IN ('pending','asked')",
                (
                    json_dumps({"answer": answer, "option_id": option_id}),
                    timestamp,
                    question_id,
                ),
            )
            if claimed.rowcount != 1:
                current = connection.execute(
                    "SELECT status,extracted_json FROM questions WHERE id=?",
                    (question_id,),
                ).fetchone()
                if current is None:
                    raise KeyError(question_id)
                if current["status"] == "answered":
                    return {
                        "question_id": question_id,
                        "status": "answered",
                        "preference_ids": json_loads(current["extracted_json"], []),
                    }
                raise ValueError("question is no longer answerable")
            if preference_event:
                preference_id, event_type, event_payload = preference_event
                self.preferences.append_in_transaction(
                    connection,
                    preference_id,
                    event_type,
                    event_payload,
                    source="stated",
                    occurred_at=timestamp,
                )
                self.preferences.rebuild_in_transaction(connection)
                ids = [preference_id]
            elif actions:
                ids = self.preferences.create_from_actions_in_transaction(
                    connection,
                    actions,
                    lifecycle="persistent",
                    source="anomaly",
                    evidence_id=question_id,
                )
            else:
                ids = []
            connection.execute(
                "UPDATE questions SET extracted_json=? WHERE id=?",
                (json_dumps(ids), question_id),
            )
            connection.execute(
                "INSERT INTO question_events(id,question_id,event_type,occurred_at,payload_json) "
                "VALUES(?,?,?,?,?)",
                (
                    new_id("qe"), question_id, "ANSWERED", timestamp,
                    json_dumps({
                        "answer": answer,
                        "option_id": option_id,
                        "preference_ids": ids,
                        "actions": [action.model_dump() for action in actions],
                    }),
                ),
            )
        return {"question_id": question_id, "status": "answered", "preference_ids": ids}

    def ignore(self, question_id: str) -> dict[str, Any]:
        row = self.db.fetch_one(
            "SELECT status,ignored_count,cooldown_until FROM questions WHERE id=?",
            (question_id,),
        )
        if not row:
            raise KeyError(question_id)
        if row["status"] == "ignored":
            return {
                "question_id": question_id,
                "status": "ignored",
                "cooldown_until": row["cooldown_until"],
            }
        if row["status"] == "answered":
            raise ValueError("question is already answered")
        count, timestamp = int(row["ignored_count"]) + 1, now_ms()
        cooldown = timestamp + 7 * 86_400_000 if count >= 2 else None
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE questions SET status='ignored',ignored_count=?,cooldown_until=? WHERE id=?",
                (count, cooldown, question_id),
            )
            connection.execute(
                "INSERT INTO question_events"
                "(id,question_id,event_type,occurred_at,payload_json) VALUES(?,?,?,?, '{}')",
                (new_id("qe"), question_id, "IGNORED", timestamp),
            )
        return {"question_id": question_id, "status": "ignored", "cooldown_until": cooldown}
