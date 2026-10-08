from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import build_router
from .backup import BackupService
from .config import SHANGHAI, Settings
from .db import Database
from .llm import DeepSeekAdapter, KimiAdapter, LLMError
from .preferences import PreferenceService
from .providers import BiliReadProvider, FixtureProvider
from .services import (
    EventService,
    FeedService,
    FeedbackSettlementService,
    HistorySyncService,
    InstructionService,
    MetricsService,
    QuestionService,
    RetentionService,
)
from .util import json_loads


@dataclass(slots=True)
class AppServices:
    settings: Settings
    db: Database
    preferences: PreferenceService
    bili: BiliReadProvider
    deepseek: DeepSeekAdapter
    kimi: KimiAdapter
    feed: FeedService
    events: EventService
    history: HistorySyncService
    feedback: FeedbackSettlementService
    instructions: InstructionService
    questions: QuestionService
    metrics: MetricsService
    backup: BackupService
    retention: RetentionService


def create_app(settings: Settings | None = None, database: Database | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_runtime_dirs()
    db = database or Database(settings.database_path)
    db.initialize()
    preferences = PreferenceService(db)
    bili = BiliReadProvider(db, enabled=settings.experimental_bili_enabled)
    deepseek_enabled = settings.deepseek_enabled
    kimi_enabled = settings.kimi_enabled
    try:
        saved_ds = db.scalar("SELECT value_json FROM app_settings WHERE key='cloud.deepseek.enabled'")
        if saved_ds is not None:
            deepseek_enabled = saved_ds.strip().lower() in {'"true"', "true", "1"}
        saved_kimi = db.scalar("SELECT value_json FROM app_settings WHERE key='cloud.kimi.enabled'")
        if saved_kimi is not None:
            kimi_enabled = saved_kimi.strip().lower() in {'"true"', "true", "1"}
    except Exception:
        pass

    deepseek = DeepSeekAdapter(
        model=settings.deepseek_model,
        base_url=settings.deepseek_base_url,
        enabled=deepseek_enabled,
    )
    kimi = KimiAdapter(
        model=settings.kimi_model,
        base_url=settings.kimi_base_url,
        enabled=kimi_enabled,
    )
    fixture = FixtureProvider(settings.fixture_path)
    questions = QuestionService(db, preferences, kimi, deepseek)
    events = EventService(
        db,
        preferences,
        questions,
        half_life_ms=settings.posterior_half_life_days * 86_400_000,
    )
    history = HistorySyncService(
        db, bili, events, preferences, questions, enabled=settings.experimental_bili_enabled
    )
    feedback = FeedbackSettlementService(db, events, preferences)
    services = AppServices(
        settings=settings,
        db=db,
        preferences=preferences,
        bili=bili,
        deepseek=deepseek,
        kimi=kimi,
        feed=FeedService(db, settings, preferences, bili, fixture, deepseek),
        events=events,
        history=history,
        feedback=feedback,
        instructions=InstructionService(db, preferences, deepseek),
        questions=questions,
        metrics=MetricsService(db),
        backup=BackupService(db, settings.backup_dir),
        retention=RetentionService(db),
    )
    scheduler = AsyncIOScheduler(timezone=SHANGHAI)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        db.initialize()
        preferences.rebuild()
        services.events.migrate_v7()
        services.questions.rebuild_states()
        for key, adapter in (
            ("cloud.deepseek.enabled", services.deepseek),
            ("cloud.kimi.enabled", services.kimi),
        ):
            saved = db.fetch_one("SELECT value_json FROM app_settings WHERE key=?", (key,))
            if saved is not None:
                try:
                    adapter.set_enabled(bool(json_loads(saved["value_json"], False)))
                except LLMError:
                    adapter.set_enabled(False)
        scheduler.add_job(
            services.backup.create_backup,
            "cron",
            hour=settings.backup_hour,
            minute=settings.backup_minute,
            kwargs={"kind": "daily"},
            id="daily-backup",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            services.backup.ensure_monthly_backup,
            "cron",
            hour=settings.backup_hour,
            minute=min(59, settings.backup_minute + 10),
            id="monthly-backup-check",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            services.history.poll_due,
            "interval",
            minutes=1,
            id="history-attribution",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            services.feedback.settle_due,
            "interval",
            minutes=15,
            id="delayed-feedback-settlement",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            services.retention.run,
            "cron",
            hour=settings.backup_hour,
            minute=min(59, settings.backup_minute + 20),
            id="daily-retention",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.start()
        yield
        scheduler.shutdown(wait=False)
        await bili.close()
        await deepseek.close()
        await kimi.close()
        db.close()

    application = FastAPI(
        title="Cocoon",
        version="0.1.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    application.state.services = services
    application.include_router(build_router())
    if settings.dev_cors_origin:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=[settings.dev_cors_origin],
            allow_credentials=False,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
        )
    if settings.static_dir and settings.static_dir.exists():
        application.mount("/", StaticFiles(directory=settings.static_dir, html=True), name="frontend")
    else:
        @application.get("/", include_in_schema=False)
        async def root() -> JSONResponse:
            return JSONResponse({"name": "Cocoon", "status": "backend-ready"})
    return application


app = create_app()


def run() -> None:
    application = create_app()
    settings = application.state.services.settings
    uvicorn.run(application, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    run()
