from __future__ import annotations

import hashlib
import math
from typing import Any, Mapping, Sequence

from .db import Database
from .models import InstructionAction
from .util import clamp, json_dumps, json_loads, new_id, now_ms


EVENT_TYPES = {
    "CREATED",
    "CONFIRMED",
    "EVIDENCE_ADDED",
    "EVIDENCE_SET",
    "EVIDENCE_REBASED",
    "WEIGHT_CHANGED",
    "DEACTIVATED",
    "REACTIVATED",
    "SUPERSEDED",
    "EXPIRED",
    "REVERTED",
}


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    max_iterations, epsilon, floor = 200, 3e-14, 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    d = 1.0 / (floor if abs(d) < floor else d)
    result = d
    for iteration in range(1, max_iterations + 1):
        m2 = 2 * iteration
        aa = iteration * (b - iteration) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = floor if abs(d) < floor else d
        c = 1.0 + aa / c
        c = floor if abs(c) < floor else c
        d = 1.0 / d
        result *= d * c
        aa = -(a + iteration) * (qab + iteration) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = floor if abs(d) < floor else d
        c = 1.0 + aa / c
        c = floor if abs(c) < floor else c
        d = 1.0 / d
        delta = d * c
        result *= delta
        if abs(delta - 1.0) < epsilon:
            break
    return result


def regularized_beta(x: float, alpha: float, beta: float) -> float:
    if alpha <= 0 or beta <= 0:
        raise ValueError("alpha and beta must be positive")
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    log_term = (
        math.lgamma(alpha + beta)
        - math.lgamma(alpha)
        - math.lgamma(beta)
        + alpha * math.log(x)
        + beta * math.log1p(-x)
    )
    front = math.exp(log_term)
    if x < (alpha + 1.0) / (alpha + beta + 2.0):
        return front * _beta_continued_fraction(alpha, beta, x) / alpha
    return 1.0 - front * _beta_continued_fraction(beta, alpha, 1.0 - x) / beta


def beta_confidence(alpha: float, beta: float, threshold: float = 0.5) -> float:
    return clamp(1.0 - regularized_beta(threshold, alpha, beta))


def initial_beta(source: str) -> tuple[float, float]:
    if source in {"confirmed", "stated"}:
        return 6.0, 2.0
    if source == "anomaly":
        return 4.0, 2.0
    return 2.0, 2.0


def confidence_status(confidence: float) -> str:
    if confidence >= 0.75:
        return "effective"
    if confidence >= 0.55:
        return "weak"
    return "dormant"


def _public_state(state: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(state)
    # The replay ledger makes append-only evidence state transitions reversible;
    # it is projection bookkeeping rather than part of the public preference.
    result.pop("_evidence_state", None)
    result["exceptions"] = json_loads(result.pop("exceptions_json", "[]"), [])
    result["condition"] = result.pop("condition_text", "")
    result["active"] = bool(result.get("active"))
    result["shadow"] = bool(result.get("shadow"))
    result["hard_filter"] = bool(result.get("hard_filter"))
    result["status"] = confidence_status(float(result.get("confidence", 0)))
    return result


class PreferenceService:
    def __init__(self, db: Database):
        self.db = db

    def append_in_transaction(
        self,
        connection: Any,
        preference_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        source: str,
        occurred_at: int | None = None,
        rollback_group: str | None = None,
        event_id: str | None = None,
    ) -> str:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unsupported preference event: {event_type}")
        event_id = event_id or new_id("pe")
        connection.execute(
            "INSERT INTO preference_events"
            "(id, preference_id, event_type, occurred_at, source, payload_json, "
            " rollback_group) VALUES(?,?,?,?,?,?,?)",
            (
                event_id,
                preference_id,
                event_type,
                occurred_at or now_ms(),
                source,
                json_dumps(dict(payload)),
                rollback_group,
            ),
        )
        return event_id

    def append_event(
        self,
        preference_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        source: str,
        occurred_at: int | None = None,
    ) -> str:
        with self.db.transaction() as connection:
            event_id = self.append_in_transaction(
                connection,
                preference_id,
                event_type,
                payload,
                source=source,
                occurred_at=occurred_at,
            )
            self.rebuild_in_transaction(connection)
        return event_id

    @staticmethod
    def _apply_event(
        states: dict[str, dict[str, Any]], event: Mapping[str, Any]
    ) -> None:
        preference_id = str(event["preference_id"])
        event_type = str(event["event_type"])
        payload = json_loads(event.get("payload_json"), {})
        if event_type == "CREATED":
            states[preference_id] = dict(payload["state"])
            return
        if event_type == "REVERTED":
            restored = payload.get("restore_state")
            if restored is None:
                states.pop(preference_id, None)
            else:
                states[preference_id] = dict(restored)
            return
        state = states.get(preference_id)
        if not state:
            return
        if event_type == "CONFIRMED":
            state.update(payload)
            state["source"] = "stated"
            state["shadow"] = 0
            state["active"] = 1
        elif event_type == "EVIDENCE_ADDED":
            state["alpha"] = float(state["alpha"]) + float(payload.get("alpha_delta", 0))
            state["beta"] = float(state["beta"]) + float(payload.get("beta_delta", 0))
            state["evidence_count"] = float(state.get("evidence_count", 0)) + float(
                payload.get("evidence_weight", 0)
            )
        elif event_type == "EVIDENCE_SET":
            evidence_id = str(payload.get("evidence_id") or "")
            if not evidence_id:
                return
            ledger = state.setdefault("_evidence_state", {})
            previous = ledger.get(evidence_id, {})
            alpha_delta = max(0.0, float(payload.get("alpha_delta", 0)))
            beta_delta = max(0.0, float(payload.get("beta_delta", 0)))
            evidence_weight = max(0.0, float(payload.get("evidence_weight", 0)))
            state["alpha"] = max(
                1e-9,
                float(state["alpha"])
                - float(previous.get("alpha_delta", 0))
                + alpha_delta,
            )
            state["beta"] = max(
                1e-9,
                float(state["beta"])
                - float(previous.get("beta_delta", 0))
                + beta_delta,
            )
            state["evidence_count"] = max(
                0.0,
                float(state.get("evidence_count", 0))
                - float(previous.get("evidence_weight", 0))
                + evidence_weight,
            )
            if evidence_weight > 0:
                ledger[evidence_id] = {
                    "alpha_delta": alpha_delta,
                    "beta_delta": beta_delta,
                    "evidence_weight": evidence_weight,
                }
            else:
                ledger.pop(evidence_id, None)
        elif event_type == "EVIDENCE_REBASED":
            # v7 clears legacy additive behavior mass while preserving the
            # user's declared rule and every immutable event that led to it.
            state["alpha"] = max(1e-9, float(payload.get("alpha", state["alpha"])))
            state["beta"] = max(1e-9, float(payload.get("beta", state["beta"])))
            state["evidence_count"] = max(0.0, float(payload.get("evidence_count", 0)))
            state["_evidence_state"] = {}
        elif event_type == "WEIGHT_CHANGED":
            state["weight"] = clamp(float(payload["weight"]))
            if "hard_filter" in payload:
                state["hard_filter"] = int(bool(payload["hard_filter"]))
        elif event_type in {"DEACTIVATED", "SUPERSEDED", "EXPIRED"}:
            state["active"] = 0
        elif event_type == "REACTIVATED":
            state["active"] = 1
        state["updated_at"] = int(event["occurred_at"])
        state["confidence"] = beta_confidence(float(state["alpha"]), float(state["beta"]))

    def replay(self, *, until: int | None = None) -> dict[str, dict[str, Any]]:
        sql = "SELECT * FROM preference_events"
        params: tuple[Any, ...] = ()
        if until is not None:
            sql += " WHERE occurred_at <= ?"
            params = (until,)
        sql += " ORDER BY occurred_at, seq"
        states: dict[str, dict[str, Any]] = {}
        for event in self.db.fetch_all(sql, params):
            self._apply_event(states, event)
        return states

    def rebuild_in_transaction(self, connection: Any) -> None:
        rows = [dict(row) for row in connection.execute(
            "SELECT * FROM preference_events ORDER BY occurred_at, seq"
        ).fetchall()]
        states: dict[str, dict[str, Any]] = {}
        for event in rows:
            self._apply_event(states, event)
        connection.execute("DELETE FROM preferences_current")
        for state in states.values():
            state["confidence"] = beta_confidence(float(state["alpha"]), float(state["beta"]))
            connection.execute(
                "INSERT INTO preferences_current"
                "(id, polarity, scope_type, scope_value, condition_text, exceptions_json, "
                " weight, source, alpha, beta, confidence, evidence_count, lifecycle, active, "
                " shadow, hard_filter, consume_after_run, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    state["id"], state["polarity"], state["scope_type"], state["scope_value"],
                    state.get("condition_text", ""), state.get("exceptions_json", "[]"),
                    state.get("weight", 0.7), state.get("source", "inferred"),
                    state["alpha"], state["beta"], state["confidence"],
                    state.get("evidence_count", 0), state.get("lifecycle", "persistent"),
                    int(bool(state.get("active", True))), int(bool(state.get("shadow", False))),
                    int(bool(state.get("hard_filter", False))),
                    int(bool(state.get("consume_after_run", False))), state["created_at"],
                    state.get("updated_at", state["created_at"]),
                ),
            )

    def rebase_behavior_evidence_in_transaction(self, connection: Any) -> int:
        """Append one v7 baseline event per current preference.

        Replaying only declaration/rule lifecycle events recovers the user's
        stated prior without deleting any legacy behavior facts. The appended
        rebase then becomes an auditable boundary for canonical v7 evidence.
        """
        rows = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM preference_events ORDER BY occurred_at,seq"
            ).fetchall()
        ]
        baseline: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row["event_type"] in {
                "EVIDENCE_ADDED",
                "EVIDENCE_SET",
                "EVIDENCE_REBASED",
            }:
                continue
            self._apply_event(baseline, row)
        current_ids = {
            str(row["id"])
            for row in connection.execute("SELECT id FROM preferences_current").fetchall()
        }
        timestamp = now_ms()
        appended = 0
        for preference_id in sorted(current_ids):
            state = baseline.get(preference_id)
            if not state:
                continue
            self.append_in_transaction(
                connection,
                preference_id,
                "EVIDENCE_REBASED",
                {
                    "alpha": float(state["alpha"]),
                    "beta": float(state["beta"]),
                    "evidence_count": float(state.get("evidence_count", 0)),
                    "projection_version": 7,
                },
                source="migration_v7",
                occurred_at=timestamp,
            )
            appended += 1
        if appended:
            self.rebuild_in_transaction(connection)
        return appended

    def rebuild(self) -> list[dict[str, Any]]:
        with self.db.transaction() as connection:
            self.rebuild_in_transaction(connection)
        return self.list()

    def list(
        self, *, active_only: bool = False, include_events: bool = False
    ) -> list[dict[str, Any]]:
        where = "WHERE active=1" if active_only else ""
        rows = self.db.fetch_all(
            f"SELECT * FROM preferences_current {where} ORDER BY active DESC, weight DESC, updated_at DESC"
        )
        items = [_public_state(row) for row in rows]
        if not include_events:
            return items
        summaries = {
            "CREATED": "创建偏好",
            "CONFIRMED": "用户确认偏好",
            "EVIDENCE_ADDED": "新增行为证据",
            "EVIDENCE_SET": "同步已验证互动证据",
            "EVIDENCE_REBASED": "按可信结果重基行为证据",
            "WEIGHT_CHANGED": "调整偏好权重",
            "DEACTIVATED": "停用偏好",
            "REACTIVATED": "重新启用偏好",
            "SUPERSEDED": "被新偏好取代",
            "EXPIRED": "临时偏好已消费或过期",
            "REVERTED": "通过补偿事件回档",
        }
        safe_payload_keys = {
            "alpha_delta", "beta_delta", "evidence_weight", "weight", "target_at",
            "consumed_by_run", "instruction_id", "evidence_id", "signal_type",
            "signal_event_id", "verified",
        }
        for item in items:
            timeline = self.db.fetch_all(
                "SELECT id,event_type,occurred_at,source,payload_json FROM preference_events "
                "WHERE preference_id=? ORDER BY occurred_at,seq", (item["id"],)
            )
            item["events"] = []
            for event in timeline:
                payload = json_loads(event.pop("payload_json"), {})
                event["type"] = event["event_type"]
                event["summary"] = summaries.get(event["event_type"], event["event_type"])
                event["payload"] = {
                    key: value for key, value in payload.items() if key in safe_payload_keys
                }
                item["events"].append(event)
        return items

    def create_from_actions(
        self,
        actions: Sequence[InstructionAction | Mapping[str, Any]],
        *,
        lifecycle: str,
        source: str,
        evidence_id: str,
    ) -> list[str]:
        with self.db.transaction() as connection:
            return self.create_from_actions_in_transaction(
                connection,
                actions,
                lifecycle=lifecycle,
                source=source,
                evidence_id=evidence_id,
            )

    def create_from_actions_in_transaction(
        self,
        connection: Any,
        actions: Sequence[InstructionAction | Mapping[str, Any]],
        *,
        lifecycle: str,
        source: str,
        evidence_id: str,
    ) -> list[str]:
        created: list[str] = []
        timestamp = now_ms()
        alpha, beta = initial_beta(source)
        for action_model in actions:
            action = (
                action_model.model_dump() if isinstance(action_model, InstructionAction) else dict(action_model)
            )
            preference_id = new_id("pref")
            state = {
                "id": preference_id,
                "polarity": action["polarity"],
                "scope_type": action["scope_type"],
                "scope_value": str(action["scope_value"]),
                "condition_text": str(action.get("condition", "")),
                "exceptions_json": json_dumps(action.get("exceptions", [])),
                "weight": clamp(float(action.get("weight", 0.7))),
                "source": "stated" if source in {"confirmed", "stated"} else source,
                "alpha": alpha,
                "beta": beta,
                "confidence": beta_confidence(alpha, beta),
                "evidence_count": 0.0,
                "lifecycle": lifecycle,
                "active": 1,
                "shadow": int(source == "inferred"),
                "hard_filter": int(bool(action.get("hard_filter", False))),
                "consume_after_run": int(lifecycle == "next_run"),
                "created_at": timestamp,
                "updated_at": timestamp,
            }
            self.append_in_transaction(
                connection,
                preference_id,
                "CREATED",
                {"state": state, "evidence_id": evidence_id},
                source=source,
                occurred_at=timestamp,
            )
            created.append(preference_id)
        self.rebuild_in_transaction(connection)
        return created

    def add_evidence(
        self,
        preference_id: str,
        *,
        reward: float,
        match_strength: float,
        signal_quality: float,
        evidence_id: str,
    ) -> str:
        with self.db.transaction() as connection:
            event_id = self.add_evidence_in_transaction(
                connection,
                preference_id,
                reward=reward,
                match_strength=match_strength,
                signal_quality=signal_quality,
                evidence_id=evidence_id,
            )
            if event_id:
                self.rebuild_in_transaction(connection)
        return event_id or "duplicate"

    def add_evidence_in_transaction(
        self,
        connection: Any,
        preference_id: str,
        *,
        reward: float,
        match_strength: float,
        signal_quality: float,
        evidence_id: str,
    ) -> str | None:
        current_row = connection.execute(
            "SELECT * FROM preferences_current WHERE id=?", (preference_id,)
        ).fetchone()
        if not current_row:
            raise KeyError(preference_id)
        current = dict(current_row)
        support = clamp(reward) if current["polarity"] == "positive" else 1.0 - clamp(reward)
        evidence_weight = max(0.0, match_strength) * max(0.0, signal_quality)
        event_id = new_id("pe")
        claimed = connection.execute(
            "INSERT OR IGNORE INTO preference_evidence_keys(preference_id,evidence_id,event_id) "
            "VALUES(?,?,?)", (preference_id, evidence_id, event_id)
        )
        if claimed.rowcount <= 0:
            return None
        self.append_in_transaction(
            connection,
            preference_id,
            "EVIDENCE_ADDED",
            {
                "alpha_delta": support * evidence_weight,
                "beta_delta": (1.0 - support) * evidence_weight,
                "evidence_weight": evidence_weight,
                "evidence_id": evidence_id,
            },
            source="behavior",
            event_id=event_id,
        )
        return event_id

    def set_verified_evidence_in_transaction(
        self,
        connection: Any,
        preference_id: str,
        *,
        reward: float,
        match_strength: float,
        signal_quality: float,
        evidence_id: str,
        signal_type: str,
        signal_event_id: str,
    ) -> str:
        """Append the complete current contribution for one verified signal.

        Unlike ``EVIDENCE_ADDED``, a later event with the same ``evidence_id``
        replaces the earlier contribution during replay. A zero quality therefore
        retracts evidence without deleting facts or applying unsafe negative priors.
        """
        current_row = connection.execute(
            "SELECT * FROM preferences_current WHERE id=?", (preference_id,)
        ).fetchone()
        if not current_row:
            raise KeyError(preference_id)
        current = dict(current_row)
        support = (
            clamp(reward)
            if current["polarity"] == "positive"
            else 1.0 - clamp(reward)
        )
        evidence_weight = max(0.0, match_strength) * max(0.0, signal_quality)
        return self.append_in_transaction(
            connection,
            preference_id,
            "EVIDENCE_SET",
            {
                "alpha_delta": support * evidence_weight,
                "beta_delta": (1.0 - support) * evidence_weight,
                "evidence_weight": evidence_weight,
                "evidence_id": evidence_id,
                "signal_type": signal_type,
                "signal_event_id": signal_event_id,
                "verified": True,
            },
            source="verified_behavior",
        )

    def consume_next_run_in_transaction(
        self, connection: Any, preference_ids: Sequence[str], run_id: str
    ) -> list[str]:
        """Expire still-active one-shot preferences in the caller's transaction.

        Feed creation uses this form so the run rows and the consumption event
        commit or roll back together.  Re-checking the projection protects other
        callers that may hold a stale list of preference IDs.
        """
        consumed: list[str] = []
        for preference_id in dict.fromkeys(preference_ids):
            current = connection.execute(
                "SELECT active,lifecycle,consume_after_run FROM preferences_current "
                "WHERE id=?",
                (preference_id,),
            ).fetchone()
            if (
                not current
                or not bool(current["active"])
                or current["lifecycle"] != "next_run"
                or not bool(current["consume_after_run"])
            ):
                continue
            self.append_in_transaction(
                connection,
                preference_id,
                "EXPIRED",
                {"consumed_by_run": run_id},
                source="system",
            )
            consumed.append(preference_id)
        if consumed:
            self.rebuild_in_transaction(connection)
        return consumed

    def consume_next_run(self, preference_ids: Sequence[str], run_id: str) -> None:
        if not preference_ids:
            return
        with self.db.transaction() as connection:
            self.consume_next_run_in_transaction(connection, preference_ids, run_id)

    def rollback_preview(self, target_at: int) -> dict[str, Any]:
        before = {item["id"]: item for item in self.list()}
        after = {key: _public_state(value) for key, value in self.replay(until=target_at).items()}
        changes = []
        for preference_id in sorted(before.keys() | after.keys()):
            if before.get(preference_id) != after.get(preference_id):
                changes.append(
                    {"preference_id": preference_id, "before": before.get(preference_id), "after": after.get(preference_id)}
                )
        watermark_row = self.db.fetch_one(
            "SELECT COUNT(*) AS count, COALESCE(MAX(occurred_at),0) AS max_time, "
            "COALESCE(MAX(seq),0) AS max_id FROM preference_events"
        ) or {"count": 0, "max_time": 0, "max_id": ""}
        watermark = f"{watermark_row['count']}:{watermark_row['max_time']}:{watermark_row['max_id']}"
        token = hashlib.sha256(f"{target_at}:{watermark}".encode()).hexdigest()
        return {"target_at": target_at, "preview_token": token, "changes": changes}

    def rollback(self, target_at: int, preview_token: str | None) -> dict[str, Any]:
        preview = self.rollback_preview(target_at)
        if not preview_token:
            raise ValueError("必须先生成回档预览")
        if preview_token != preview["preview_token"]:
            raise ValueError("回档预览已过期，请重新预览")
        group = new_id("rollback")
        target_states = self.replay(until=target_at)
        with self.db.transaction() as connection:
            for change in preview["changes"]:
                preference_id = change["preference_id"]
                self.append_in_transaction(
                    connection,
                    preference_id,
                    "REVERTED",
                    {"restore_state": target_states.get(preference_id), "target_at": target_at},
                    source="rollback",
                    rollback_group=group,
                )
            self.rebuild_in_transaction(connection)
        return {"rollback_group": group, "changes": preview["changes"], "items": self.list()}

    def toggle(self, preference_id: str) -> dict[str, Any]:
        row = self.db.fetch_one("SELECT * FROM preferences_current WHERE id=?", (preference_id,))
        if not row:
            raise KeyError(preference_id)
        is_active = bool(row["active"])
        event_type = "DEACTIVATED" if is_active else "REACTIVATED"
        self.append_event(
            preference_id,
            event_type,
            {"manual": True},
            source="user",
        )
        updated = self.db.fetch_one("SELECT * FROM preferences_current WHERE id=?", (preference_id,))
        return _public_state(updated) if updated else {}

    def delete(self, preference_id: str) -> dict[str, Any]:
        row = self.db.fetch_one("SELECT * FROM preferences_current WHERE id=?", (preference_id,))
        if not row:
            raise KeyError(preference_id)
        self.append_event(
            preference_id,
            "DEACTIVATED",
            {"deleted": True},
            source="user",
        )
        return {"deleted": True, "id": preference_id}

    def update_preference(
        self,
        preference_id: str,
        *,
        weight: float | None = None,
        hard_filter: bool | None = None,
    ) -> dict[str, Any]:
        row = self.db.fetch_one("SELECT * FROM preferences_current WHERE id=?", (preference_id,))
        if not row:
            raise KeyError(preference_id)
        payload: dict[str, Any] = {}
        if weight is not None:
            payload["weight"] = clamp(float(weight))
        if hard_filter is not None:
            payload["hard_filter"] = bool(hard_filter)
        if not payload:
            return _public_state(row)
        if "weight" not in payload:
            payload["weight"] = float(row["weight"])
        self.append_event(
            preference_id,
            "WEIGHT_CHANGED",
            payload,
            source="user",
        )
        updated = self.db.fetch_one("SELECT * FROM preferences_current WHERE id=?", (preference_id,))
        return _public_state(updated) if updated else {}

    def create_manual(
        self,
        *,
        polarity: str,
        scope_type: str,
        scope_value: str,
        weight: float = 0.7,
        hard_filter: bool = False,
        lifecycle: str = "persistent",
        condition: str = "",
        exceptions: Sequence[Mapping[str, Any]] = (),
    ) -> str:
        action = InstructionAction(
            polarity=polarity,
            scope_type=scope_type,
            scope_value=scope_value,
            weight=weight,
            hard_filter=hard_filter,
            condition=condition,
            exceptions=list(exceptions),
        )
        ids = self.create_from_actions(
            [action],
            lifecycle=lifecycle,
            source="stated",
            evidence_id=new_id("manual_pref"),
        )
        return ids[0] if ids else ""
