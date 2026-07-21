from __future__ import annotations

import os
import sys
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
    deepseek_enabled: bool = False
    kimi_enabled: bool = False
    dev_cors_origin: str = ""
    deepseek_model: str = "deepseek-v4-flash"
    deepseek_base_url: str = "https://api.deepseek.com"
    kimi_model: str = "kimi-k2.6"
    kimi_base_url: str = "https://api.moonshot.cn/v1"
    algorithm_version: str = "cocoon-v2-explicit-homepage"
    candidate_pool_size: int = 48
    posterior_half_life_days: float = 45.0
    backup_hour: int = 3
    backup_minute: int = 30

    @classmethod
    def from_env(cls) -> "Settings":
        project_root = Path(__file__).resolve().parents[2]
        from dotenv import load_dotenv

        load_dotenv(project_root / ".env", override=False)
        data_dir = Path(os.getenv("COCOON_DATA_DIR", project_root / "data")).resolve()
        db_path = Path(
            os.getenv("COCOON_DATABASE_PATH")
            or os.getenv("COCOON_DATABASE")
            or data_dir / "cocoon.sqlite3"
        ).resolve()
        fixture_raw = os.getenv("COCOON_FIXTURE_PATH")
        default_fixture = project_root / "backend" / "fixtures" / "candidates.json"
        fixture = Path(fixture_raw).resolve() if fixture_raw else default_fixture
        static_raw = os.getenv("COCOON_STATIC_DIR")
        default_static = project_root / "frontend" / "dist"
        static_dir = Path(static_raw).resolve() if static_raw else default_static
        backup_default = Path(r"D:\CocoonBackups") if sys.platform == "win32" else data_dir / "backups"
        backup_dir = Path(os.getenv("COCOON_BACKUP_DIR", backup_default)).resolve()
        deepseek_enabled = _as_bool(os.getenv("COCOON_DEEPSEEK_ENABLED"))
        kimi_enabled = _as_bool(os.getenv("COCOON_KIMI_ENABLED"))
        cloud_enabled = _as_bool(os.getenv("COCOON_CLOUD_LLM"))
        host = os.getenv("COCOON_HOST", "127.0.0.1").strip()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                "Cocoon only binds to loopback; use Tailscale Serve for tailnet access"
            )
        return cls(
            data_dir=data_dir,
            database_path=db_path,
            fixture_path=fixture,
            static_dir=static_dir,
            backup_dir=backup_dir,
            host=host,
            port=int(os.getenv("COCOON_PORT", "8000")),
            experimental_bili_enabled=_as_bool(
                os.getenv("COCOON_BILI_PROVIDER_ENABLED")
                or os.getenv("COCOON_EXPERIMENTAL_BILI")
            ),
            deepseek_enabled=cloud_enabled or deepseek_enabled,
            kimi_enabled=cloud_enabled or kimi_enabled,
            dev_cors_origin=os.getenv("COCOON_DEV_CORS_ORIGIN", "").strip(),
            deepseek_model=os.getenv("COCOON_DEEPSEEK_MODEL", "deepseek-v4-flash"),
            deepseek_base_url=os.getenv("COCOON_DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            kimi_model=os.getenv("COCOON_KIMI_MODEL", "kimi-k2.6"),
            kimi_base_url=os.getenv("COCOON_KIMI_BASE_URL", "https://api.moonshot.cn/v1"),
            algorithm_version=os.getenv(
                "COCOON_ALGORITHM_VERSION", "cocoon-v2-explicit-homepage"
            ),
            candidate_pool_size=max(
                12, min(48, int(os.getenv("COCOON_CANDIDATE_POOL_SIZE", "48")))
            ),
            posterior_half_life_days=float(
                os.getenv("COCOON_POSTERIOR_HALF_LIFE_DAYS", "45")
            ),
            backup_hour=int(os.getenv("COCOON_BACKUP_HOUR", "3")),
            backup_minute=int(os.getenv("COCOON_BACKUP_MINUTE", "30")),
        )

    def ensure_runtime_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
