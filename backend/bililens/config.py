from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    database_path: Path
    fixture_path: Path | None
    static_dir: Path | None
    backup_dir: Path
    host: str = "127.0.0.1"
    port: int = 8000
    experimental_bili_enabled: bool = False
    cloud_llm_enabled: bool = False
    deepseek_enabled: bool = False
    kimi_enabled: bool = False
    dev_cors_origin: str = ""
    deepseek_model: str = "deepseek-v4-flash"
    deepseek_base_url: str = "https://api.deepseek.com"
    kimi_model: str = "kimi-k2.6"
    kimi_base_url: str = "https://api.moonshot.cn/v1"
    algorithm_version: str = "bililens-v1"
    backup_hour: int = 3
    backup_minute: int = 30

    @classmethod
    def from_env(cls) -> "Settings":
        project_root = Path(__file__).resolve().parents[2]
        from dotenv import load_dotenv

        load_dotenv(project_root / ".env", override=False)
        data_dir = Path(os.getenv("BILILENS_DATA_DIR", project_root / "data")).resolve()
        db_path = Path(
            os.getenv("BILILENS_DATABASE_PATH")
            or os.getenv("BILILENS_DATABASE")
            or data_dir / "bililens.sqlite3"
        ).resolve()
        fixture_raw = os.getenv("BILILENS_FIXTURE_PATH")
        default_fixture = project_root / "backend" / "fixtures" / "candidates.json"
        fixture = Path(fixture_raw).resolve() if fixture_raw else default_fixture
        static_raw = os.getenv("BILILENS_STATIC_DIR")
        default_static = project_root / "frontend" / "dist"
        static_dir = Path(static_raw).resolve() if static_raw else default_static
        backup_default = Path(r"D:\BiliLensBackups")
        backup_dir = Path(os.getenv("BILILENS_BACKUP_DIR", backup_default)).resolve()
        deepseek_enabled = _as_bool(os.getenv("BILILENS_DEEPSEEK_ENABLED"))
        kimi_enabled = _as_bool(os.getenv("BILILENS_KIMI_ENABLED"))
        cloud_enabled = _as_bool(os.getenv("BILILENS_CLOUD_LLM"))
        host = os.getenv("BILILENS_HOST", "127.0.0.1").strip()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                "BiliLens only binds to loopback; use Tailscale Serve for tailnet access"
            )
        return cls(
            data_dir=data_dir,
            database_path=db_path,
            fixture_path=fixture,
            static_dir=static_dir,
            backup_dir=backup_dir,
            host=host,
            port=int(os.getenv("BILILENS_PORT", "8000")),
            experimental_bili_enabled=_as_bool(
                os.getenv("BILILENS_BILI_PROVIDER_ENABLED")
                or os.getenv("BILILENS_EXPERIMENTAL_BILI")
            ),
            cloud_llm_enabled=cloud_enabled or deepseek_enabled or kimi_enabled,
            deepseek_enabled=cloud_enabled or deepseek_enabled,
            kimi_enabled=cloud_enabled or kimi_enabled,
            dev_cors_origin=os.getenv("BILILENS_DEV_CORS_ORIGIN", "").strip(),
            deepseek_model=os.getenv("BILILENS_DEEPSEEK_MODEL", "deepseek-v4-flash"),
            deepseek_base_url=os.getenv("BILILENS_DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            kimi_model=os.getenv("BILILENS_KIMI_MODEL", "kimi-k2.6"),
            kimi_base_url=os.getenv("BILILENS_KIMI_BASE_URL", "https://api.moonshot.cn/v1"),
            algorithm_version=os.getenv("BILILENS_ALGORITHM_VERSION", "bililens-v1"),
            backup_hour=int(os.getenv("BILILENS_BACKUP_HOUR", "3")),
            backup_minute=int(os.getenv("BILILENS_BACKUP_MINUTE", "30")),
        )

    def ensure_runtime_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
