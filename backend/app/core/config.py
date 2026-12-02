"""Typed application settings. All values can be overridden with SIMUCORE_* env vars."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_MAP = Path(__file__).resolve().parents[3] / "banking-sim" / "dependency_map.json"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SIMUCORE_", env_file=".env", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"
    log_format: str = "text"  # text | json
    api_prefix: str = "/api/v1"
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:8080"]

    # Persistence (used from Phase 2)
    database_url: str = "postgresql+asyncpg://simucore:simucore@localhost:5432/simucore"

    # Telemetry / synchronisation
    telemetry_adapter: str = "simulated"
    telemetry_interval_s: float = 1.0
    stale_after_intervals: int = 3
    random_seed: int | None = 42
    # Probability per node per tick of a random synthetic incident.
    # 0.0003 x 27 nodes at 1 s ticks ~= one incident every ~2 minutes.
    incident_rate: float = 0.0003

    # Simulated banking microservices (adapter "bank_services"; read-only)
    bank_url_template: str = "http://127.0.0.1:{port}"
    bank_map_path: Path = DEFAULT_MAP

    # Monitoring service (adapter "monitoring"; read-only)
    monitoring_url: str = "http://127.0.0.1:8200"

    # Digital twin core (API v2): fed only by the monitoring service's WebSocket
    twin_enabled: bool = True
    twin_monitoring_ws: str = "ws://127.0.0.1:8200/ws/metrics"
    twin_database_url: str | None = None  # without it there is no history
    twin_stale_after_s: float = 8.0
    twin_retention_days: int = 30
    twin_ai_ws: str | None = "ws://127.0.0.1:8300/ws/insights"  # None: without AI insights
    # seconds between self-calibration cycles of the what-if model (RLS); 0: none in the background
    whatif_selfcal_interval_s: float = 60.0

    # Sign-in and roles (Phase 10). On by default; tests switch it off explicitly.
    auth_enabled: bool = True
    auth_secret: str | None = None  # signs sessions; without it a random one per process
    admin_user: str | None = None  # bootstrap administrator, created if missing
    admin_password: str | None = None
    session_hours: float = 8.0
    secure_cookies: bool = False  # true behind HTTPS
    login_attempts: int = 5  # failed sign-ins per user and client within 5 minutes

    # Prometheus adapter (future production integration; read-only)
    prometheus_url: str = "http://localhost:9090"


@lru_cache
def get_settings() -> Settings:
    return Settings()
