from __future__ import annotations

from typing import Any, Sequence

from ..db import Database
from ..llm import DeepSeekAdapter, DeterministicLLM, parse_with_fallback
from ..models import InstructionAction
from ..preferences import PreferenceService
from ..util import json_dumps, json_loads, new_id, now_ms


class InstructionService:
    def __init__(
        self, db: Database, preferences: PreferenceService, deepseek: DeepSeekAdapter | None
    ):
        self.db, self.preferences, self.deepseek = db, preferences, deepseek
        self.fallback = DeterministicLLM()

    async def parse(self, text: str, default_lifecycle: str = "persistent") -> dict[str, Any]:
        parsed = await parse_with_fallback(
            text,
            deepseek=self.deepseek,
            fallback=self.fallback,
            default_lifecycle=default_lifecycle,
        )
        instruction_id, timestamp = new_id("instruction"), now_ms()
        status = (
            "awaiting_clarification"
            if parsed.parse_confidence < 0.7
            else "awaiting_confirmation"
            if parsed.needs_confirmation
            else "applied"
        )
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO instruction_drafts(id,text,lifecycle,parse_confidence,needs_confirmation,clarification,"
                "actions_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    instruction_id, text, parsed.lifecycle, parsed.parse_confidence,
                    int(parsed.needs_confirmation), parsed.clarification,
                    json_dumps([action.model_dump() for action in parsed.actions]), status, timestamp, timestamp,
                ),
            )
            if not parsed.needs_confirmation:
                ids = self.preferences.create_from_actions_in_transaction(
                    connection,
                    parsed.actions,
                    lifecycle=parsed.lifecycle,
                    source="confirmed",
                    evidence_id=instruction_id,
                )
                connection.executemany(
                    "INSERT INTO instruction_preferences(instruction_id,preference_id) VALUES(?,?)",
                    [(instruction_id, pref_id) for pref_id in ids],
                )
        return {
            "instruction_id": instruction_id, "text": text, "lifecycle": parsed.lifecycle,
            "parse_confidence": parsed.parse_confidence, "needs_confirmation": parsed.needs_confirmation,
            "clarification": parsed.clarification, "parser": parsed.parser,
            "actions": [action.model_dump() for action in parsed.actions], "status": status,
        }

    def confirm(
        self, instruction_id: str, confirmed: bool, actions: Sequence[InstructionAction] | None
    ) -> dict[str, Any]:
        draft = self.db.fetch_one("SELECT * FROM instruction_drafts WHERE id=?", (instruction_id,))
        if not draft:
            raise KeyError(instruction_id)
        if draft["status"] == "awaiting_clarification":
            raise ValueError("低置信解析必须用澄清后的单句重新解析")
        if draft["status"] == "applied":
            return {"instruction_id": instruction_id, "status": "applied", "preference_ids": [
                row["preference_id"] for row in self.db.fetch_all(
                    "SELECT preference_id FROM instruction_preferences WHERE instruction_id=?", (instruction_id,)
                )
            ]}
        if not confirmed:
            self.db.execute(
                "UPDATE instruction_drafts SET status='cancelled',updated_at=? WHERE id=?",
                (now_ms(), instruction_id),
            )
            return {"instruction_id": instruction_id, "status": "cancelled", "preference_ids": []}
        selected = list(actions) if actions is not None else [
            InstructionAction.model_validate(action) for action in json_loads(draft["actions_json"], [])
        ]
        with self.db.transaction() as connection:
            latest = connection.execute(
                "SELECT status FROM instruction_drafts WHERE id=?", (instruction_id,)
            ).fetchone()
            if not latest or latest["status"] != "awaiting_confirmation":
                raise ValueError("instruction state changed; parse again")
            ids = self.preferences.create_from_actions_in_transaction(
                connection,
                selected,
                lifecycle=draft["lifecycle"],
                source="confirmed",
                evidence_id=instruction_id,
            )
            connection.executemany(
                "INSERT INTO instruction_preferences(instruction_id,preference_id) VALUES(?,?)",
                [(instruction_id, pref_id) for pref_id in ids],
            )
            connection.execute(
                "UPDATE instruction_drafts SET status='applied',updated_at=? WHERE id=?",
                (now_ms(), instruction_id),
            )
        return {"instruction_id": instruction_id, "status": "applied", "preference_ids": ids}

    def undo(self, instruction_id: str) -> dict[str, Any]:
        rows = self.db.fetch_all(
            "SELECT preference_id FROM instruction_preferences WHERE instruction_id=?", (instruction_id,)
        )
        if not rows:
            raise KeyError(instruction_id)
        for row in rows:
            self.preferences.append_event(
                row["preference_id"], "REVERTED", {"restore_state": None, "instruction_id": instruction_id},
                source="undo",
            )
        self.db.execute(
            "UPDATE instruction_drafts SET status='undone',updated_at=? WHERE id=?",
            (now_ms(), instruction_id),
        )
        return {"instruction_id": instruction_id, "status": "undone"}
