"""Configuración centralizada. Todo sale de variables de entorno o .env (nunca del código)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="CCF_", extra="ignore")

    # --- Datos ---
    data_mode: str = "auto"               # "live" | "sample" | "auto" (live con caída a sample)
    db_path: Path = ROOT / "data" / "ccf.sqlite3"
    ingest_interval_s: int = 60
    http_timeout_s: float = 10.0
    radardetrenes_base_url: str = "https://radardetrenes.com/api/v1"
    trenalia_base_url: str = "https://trenalia.org/api/v1"
    renfe_alerts_url: str = "https://gtfsrt.renfe.com/alerts.json"
    user_agent: str = "centro-control-ferroviario/0.1 (practica academica)"
    sample_seed: int = 42                 # semilla del generador sintético (modo sample/auto)

    # --- Analítica ---
    delay_threshold_min: float = 5.0      # a partir de aquí un tren cuenta como retrasado
    anomaly_zscore: float = 2.5
    anomaly_min_delay_min: float = 15.0
    multi_service_min: int = 3
    stale_data_s: int = 600

    # --- IA ---
    # La clave se lee de ANTHROPIC_API_KEY (variable estándar del SDK), no lleva prefijo CCF_.
    llm_model: str = "claude-opus-5-5"
    llm_effort: str = "low"
    llm_max_tokens: int = 4000
    agent_max_steps: int = 6
    rag_top_k: int = 4
    knowledge_base_dir: Path = ROOT / "src" / "ccf" / "rag" / "knowledge_base"

    # --- API / UI ---
    api_url: str = "http://localhost:8000"
    api_key: SecretStr | None = None      # opcional: protege /api/chat con cabecera X-API-Key
    cors_origins: str = "*"


@lru_cache
def get_settings() -> Settings:
    return Settings()
