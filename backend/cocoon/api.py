from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from .llm import LLMError
from .models import (
    CloudSettingsRequest,
    EventBatchRequest,
    FeedRunRequest,
    InstructionConfirmRequest,
    InstructionParseRequest,
    InstructionUndoRequest,
    InteractionStateRequest,
    InteractionStateResponse,
    ManualImportRequest,
    PhaseOverrideRequest,
    PreferenceManualRequest,
    PreferenceUpdateRequest,
    QuestionAnswerRequest,
    RollbackApplyRequest,
    RollbackRequest,
)
from .util import now_ms, utc_iso


def _services(request: Request):
    return request.app.state.services


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.post("/feed-runs")
    async def create_feed_run(payload: FeedRunRequest, request: Request):
        return await _services(request).feed.create_run(payload)

    @router.get("/feed-runs/{run_id}/candidates")
    async def feed_run_candidates(run_id: str, request: Request):
        feed = _services(request).feed
        items = feed.run_candidates(run_id)
        if not items and not feed.run_exists(run_id):
            raise HTTPException(404, "feed run not found")
        return {"run_id": run_id, "candidates": items}

    @router.post("/events/batch")
    async def events_batch(payload: EventBatchRequest, request: Request):
        return await _services(request).events.ingest(payload.events)

    @router.post("/interactions/current", response_model=InteractionStateResponse)
    async def current_interactions(payload: InteractionStateRequest, request: Request):
        return _services(request).events.current_verified_interactions(payload.bvids)

    @router.post("/instructions/parse")
    async def parse_instruction(payload: InstructionParseRequest, request: Request):
        return await _services(request).instructions.parse(
            payload.text, payload.default_lifecycle
        )

    @router.post("/instructions/confirm")
    async def confirm_instruction(payload: InstructionConfirmRequest, request: Request):
        try:
            result = _services(request).instructions.confirm(
                payload.instruction_id, payload.confirmed, payload.actions
            )
        except KeyError as exc:
            raise HTTPException(404, "instruction not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, **result}

    @router.post("/instructions/undo")
    async def undo_instruction(payload: InstructionUndoRequest, request: Request):
        try:
            result = _services(request).instructions.undo(payload.instruction_id)
        except KeyError as exc:
            raise HTTPException(404, "instruction not found") from exc
        return {"ok": True, **result}

    @router.get("/preferences")
    async def preferences(request: Request):
        return {
            "projected_at": utc_iso(),
            "items": _services(request).preferences.list(include_events=True),
        }

    @router.post("/preferences/{preference_id}/toggle")
    async def toggle_preference(preference_id: str, request: Request):
        try:
            result = _services(request).preferences.toggle(preference_id)
        except KeyError as exc:
            raise HTTPException(404, "preference not found") from exc
        return {"ok": True, "preference": result}

    @router.post("/preferences/{preference_id}/delete")
    async def delete_preference(preference_id: str, request: Request):
        try:
            result = _services(request).preferences.delete(preference_id)
        except KeyError as exc:
            raise HTTPException(404, "preference not found") from exc
        return {"ok": True, **result}

    @router.post("/preferences/{preference_id}/update")
    async def update_preference(
        preference_id: str, payload: PreferenceUpdateRequest, request: Request
    ):
        try:
            result = _services(request).preferences.update_preference(
                preference_id, weight=payload.weight, hard_filter=payload.hard_filter
            )
        except KeyError as exc:
            raise HTTPException(404, "preference not found") from exc
        return {"ok": True, "preference": result}

    @router.post("/preferences/manual")
    async def create_manual_preference(
        payload: PreferenceManualRequest, request: Request
    ):
        try:
            preference_id = _services(request).preferences.create_manual(
                polarity=payload.polarity,
                scope_type=payload.scope_type,
                scope_value=payload.scope_value,
                weight=payload.weight,
                hard_filter=payload.hard_filter,
                lifecycle=payload.lifecycle,
                condition=payload.condition,
                exceptions=payload.exceptions,
            )
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "preference_id": preference_id}

    @router.post("/preferences/rollback-preview")
    async def rollback_preview(payload: RollbackRequest, request: Request):
        return _services(request).preferences.rollback_preview(payload.target_at)

    @router.post("/preferences/rollback")
    async def rollback(payload: RollbackApplyRequest, request: Request):
        try:
            result = _services(request).preferences.rollback(payload.target_at, payload.preview_token)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, **result}

    @router.get("/questions/next")
    async def next_question(request: Request):
        return {"question": _services(request).questions.next()}

    @router.post("/questions/{question_id}/answer")
    async def answer_question(
        question_id: str, payload: QuestionAnswerRequest, request: Request
    ):
        try:
            result = await _services(request).questions.answer(
                question_id, payload.answer, payload.option_id
            )
        except KeyError as exc:
            raise HTTPException(404, "question not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, **result}

    @router.post("/questions/{question_id}/ignore")
    async def ignore_question(question_id: str, request: Request):
        try:
            result = _services(request).questions.ignore(question_id)
        except KeyError as exc:
            raise HTTPException(404, "question not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, **result}

    @router.get("/metrics")
    async def metrics(request: Request, days: int = 30):
        days = min(365, max(1, days))
        result = _services(request).metrics.summary(days)
        interleaving = result["interleaving"]
        result.update(
            valid_impressions=result["effective_impressions"],
            interleaving_samples=interleaving["samples"],
            relative_lift=interleaving["relative_lift"],
            win_probability=interleaving["mine_win_probability"],
            # 默认 30 天窗口时复用已算好的 summary，避免晋升门控再跑一次蒙特卡洛。
            phase=_services(request).feed.current_phase(result if days == 30 else None),
        )
        return result

    @router.get("/system/health")
    async def health(request: Request):
        services = _services(request)
        db_ok = services.db.integrity_check()
        circuit = services.bili.breaker.state()
        risk_count = int(services.db.scalar(
            "SELECT COUNT(*) FROM provider_failures WHERE provider='bilibili' "
            "AND occurred_at>=? AND code IN (-352,-412)",
            (now_ms() - 7 * 86_400_000,),
        ) or 0)
        last_backup = services.db.fetch_one(
            "SELECT * FROM backups ORDER BY created_at DESC LIMIT 1"
        )
        last_good_backup = services.db.fetch_one(
            "SELECT * FROM backups WHERE integrity_ok=1 ORDER BY created_at DESC LIMIT 1"
        )
        pending = int(services.db.scalar(
            "SELECT COUNT(*) FROM pending_history_checks WHERE status='pending'"
        ) or 0)
        db_drive = services.settings.database_path.drive.casefold()
        backup_drive = services.settings.backup_dir.drive.casefold()
        separate_target = bool(db_drive and backup_drive and db_drive != backup_drive)
        contract = services.db.fetch_one(
            "SELECT value_json FROM app_settings WHERE key='bili_contract_verified'"
        )
        contract_verified = bool(contract)
        provider_state = (
            "disabled"
            if not services.settings.experimental_bili_enabled
            else "probe_required"
            if not contract_verified
            else circuit["state"]
        )
        backup_state = "pending"
        if last_backup:
            backup_path_exists = bool(
                last_good_backup and Path(last_good_backup["path"]).is_file()
            )
            if not last_backup["integrity_ok"] or last_backup.get("error"):
                backup_state = "error"
            elif not backup_path_exists:
                backup_state = "missing"
            elif now_ms() - int(last_good_backup["created_at"]) > 36 * 3_600_000:
                backup_state = "stale"
            else:
                backup_state = "ok"
        degraded = not db_ok or backup_state in {"error", "missing", "stale"} or (
            services.settings.experimental_bili_enabled
            and (circuit["state"] != "closed" or not contract_verified)
        )
        return {
            "status": "degraded" if degraded else "ok",
            "database": {
                "state": "ok" if db_ok else "error",
                "path": str(services.settings.database_path),
                "wal": True,
                "last_backup_at": utc_iso(last_good_backup["created_at"]) if last_good_backup else None,
            },
            "provider": {
                **circuit, "state": provider_state, "enabled": services.settings.experimental_bili_enabled,
                "contract_verified": contract_verified,
                "risk_count_7d": risk_count,
            },
            "cloud": {
                "enabled": services.deepseek.enabled or services.kimi.enabled,
                "deepseek": {"state": "enabled" if services.deepseek.enabled else "disabled", "model": services.settings.deepseek_model},
                "kimi": {"state": "enabled" if services.kimi.enabled else "disabled", "model": services.settings.kimi_model},
                "privacy_notice": "云端处理为显式选择；Cookie、UID 与密钥不会发送给模型。",
            },
            "backup": {
                "path": str(services.settings.backup_dir),
                "last": last_backup,
                "state": backup_state,
                "separate_physical_target": separate_target,
                "warning": None if separate_target else "备份目录与数据库可能位于同一磁盘",
            },
            "pending_attribution": pending,
        }

    @router.get("/system/cloud-settings")
    async def get_cloud_settings(request: Request):
        services = _services(request)
        return {
            "deepseek_enabled": services.deepseek.enabled,
            "kimi_enabled": services.kimi.enabled,
            "deepseek_credential_available": services.deepseek.credential_available(),
            "kimi_credential_available": services.kimi.credential_available(),
        }

    @router.post("/system/cloud-settings")
    async def update_cloud_settings(payload: CloudSettingsRequest, request: Request):
        services = _services(request)
        missing = []
        if payload.deepseek_enabled and not services.deepseek.credential_available():
            missing.append("DeepSeek")
        if payload.kimi_enabled and not services.kimi.credential_available():
            missing.append("Kimi")
        if missing:
            raise HTTPException(
                409,
                f"请先把 {'、'.join(missing)} 密钥存入系统凭据管理器",
            )
        try:
            services.deepseek.set_enabled(payload.deepseek_enabled)
            services.kimi.set_enabled(payload.kimi_enabled)
        except LLMError as exc:
            raise HTTPException(409, str(exc)) from exc
        timestamp = now_ms()
        with services.db.transaction() as connection:
            connection.executemany(
                "INSERT INTO app_settings(key,value_json,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                [
                    ("cloud.deepseek.enabled", "true" if payload.deepseek_enabled else "false", timestamp),
                    ("cloud.kimi.enabled", "true" if payload.kimi_enabled else "false", timestamp),
                ],
            )
        return {
            "ok": True,
            "deepseek_enabled": services.deepseek.enabled,
            "kimi_enabled": services.kimi.enabled,
        }

    @router.post("/system/phase-override")
    async def set_phase_override(payload: PhaseOverrideRequest, request: Request):
        services = _services(request)
        if payload.phase is not None and payload.phase not in {"shadow", "interleaving", "mine"}:
            raise HTTPException(422, "phase must be shadow, interleaving, mine or null to clear")
        timestamp = now_ms()
        with services.db.transaction() as connection:
            if payload.phase is None:
                connection.execute("DELETE FROM app_settings WHERE key='phase_override'")
            else:
                connection.execute(
                    "INSERT INTO app_settings(key,value_json,updated_at) VALUES('phase_override',?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                    (f'"{payload.phase}"', timestamp),
                )
        return {"ok": True, "phase_override": payload.phase, "effective_phase": services.feed.current_phase()}

    @router.post("/candidates/manual")
    async def manual_candidates(payload: ManualImportRequest, request: Request):
        bvids = _services(request).feed.videos.manual_import(payload.items)
        return {"imported": len(bvids), "bvids": bvids}

    @router.post("/system/provider/probe")
    async def provider_probe(request: Request):
        services = _services(request)
        if not services.settings.experimental_bili_enabled:
            raise HTTPException(409, "experimental provider is disabled")
        try:
            candidates = await services.bili.collect(pages=1, page_size=12, manual_probe=True)
            if not candidates:
                raise ValueError("probe returned no ordinary video candidates")
        except Exception as exc:
            services.db.execute(
                "INSERT INTO provider_circuit(provider,state,paused_until,manual_probe_used,last_code,last_error,updated_at) "
                "VALUES('bilibili','paused',?,1,NULL,'contract probe failed',?) "
                "ON CONFLICT(provider) DO UPDATE SET "
                "state=CASE WHEN provider_circuit.state IN ('disabled','schema_disabled','auth_required') "
                "THEN provider_circuit.state ELSE 'paused' END,"
                "paused_until=CASE WHEN provider_circuit.state IN ('disabled','schema_disabled','auth_required') "
                "THEN provider_circuit.paused_until ELSE excluded.paused_until END,"
                "manual_probe_used=1,last_error='contract probe failed',updated_at=excluded.updated_at",
                (now_ms() + 24 * 3_600_000, now_ms()),
            )
            raise HTTPException(503, f"contract probe failed: {type(exc).__name__}") from exc
        services.db.execute(
            "INSERT INTO app_settings(key,value_json,updated_at) VALUES('bili_contract_verified',?,?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
            (f'{{"verified_at":{now_ms()}}}', now_ms()),
        )
        return {"ok": True, "candidate_count": len(candidates), "circuit": services.bili.breaker.state()}

    return router
