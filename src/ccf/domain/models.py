"""Modelos de dominio compartidos por todas las capas (datos, agentes, API, UI).

Son el contrato común: las fuentes de datos producen estos objetos ya limpios,
el repositorio los guarda, la analítica y los agentes los leen.
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field


class ServiceType(str, Enum):
    AVE = "AVE"
    AVLO = "AVLO"
    AVANT = "AVANT"
    ALVIA = "ALVIA"
    EUROMED = "EUROMED"
    INTERCITY = "INTERCITY"
    MEDIA_DISTANCIA = "MEDIA_DISTANCIA"
    REGIONAL = "REGIONAL"
    CERCANIAS = "CERCANIAS"
    OTRO = "OTRO"


class Severity(str, Enum):
    INFO = "info"
    LOW = "baja"
    MEDIUM = "media"
    HIGH = "alta"
    CRITICAL = "critica"


class Station(BaseModel):
    code: str
    name: str
    lat: float | None = None
    lon: float | None = None


class TrainPosition(BaseModel):
    """Una circulación en curso con su última posición conocida."""
    train_id: str                      # identificador único de la circulación (p. ej. número de tren + fecha)
    train_number: str
    service_type: ServiceType = ServiceType.OTRO
    operator: str = "Renfe"
    origin: str | None = None
    destination: str | None = None
    lat: float | None = None
    lon: float | None = None
    next_station: str | None = None
    delay_min: float = 0.0             # retraso actual en minutos (negativo = adelanto)
    updated_at: datetime
    source: str                        # "radardetrenes" | "trenalia" | "renfe" | "sample"


class DelayRecord(BaseModel):
    """Observación de retraso de un tren en una estación (llegada/salida)."""
    train_id: str
    train_number: str
    service_type: ServiceType = ServiceType.OTRO
    station_code: str | None = None
    station_name: str | None = None
    scheduled: datetime | None = None
    delay_min: float
    observed_at: datetime
    source: str


class Incident(BaseModel):
    """Incidencia de infraestructura o aviso de operador."""
    incident_id: str
    title: str
    description: str = ""
    category: str = "otra"             # p. ej. "infraestructura", "meteorologia", "material", "obras", "aviso"
    severity: Severity = Severity.MEDIUM
    line: str | None = None
    stations: list[str] = Field(default_factory=list)
    affected_services: list[str] = Field(default_factory=list)  # números de tren o líneas afectadas
    start: datetime | None = None
    end: datetime | None = None
    active: bool = True
    source: str


class AlertType(str, Enum):
    ANOMALOUS_DELAY = "retraso_anomalo"
    DELAY_PROPAGATION = "propagacion_retraso"
    MULTI_SERVICE_INCIDENT = "incidencia_multiservicio"
    STATION_CONGESTION = "congestion_estacion"
    DATA_STALE = "datos_desactualizados"


class Alert(BaseModel):
    """Situación relevante detectada por la capa de analítica."""
    alert_id: str
    type: AlertType
    severity: Severity
    title: str
    detail: str
    train_ids: list[str] = Field(default_factory=list)
    stations: list[str] = Field(default_factory=list)
    incident_id: str | None = None
    metrics: dict[str, float] = Field(default_factory=dict)  # z-score, retraso medio, nº servicios...
    created_at: datetime


class NetworkSnapshot(BaseModel):
    """Resumen del estado de la red en un instante."""
    generated_at: datetime
    trains_running: int
    trains_delayed: int                 # retraso >= umbral configurable (por defecto 5 min)
    avg_delay_min: float
    p90_delay_min: float
    active_incidents: int
    active_alerts: int
    by_service: dict[str, dict[str, float]] = Field(default_factory=dict)  # {"AVE": {"count": 10, "avg_delay": 3.2}}
    data_age_s: float | None = None     # antigüedad del dato más reciente
    data_mode: str = "sample"           # "live" | "sample"


class Citation(BaseModel):
    doc_id: str
    title: str
    section: str | None = None
    snippet: str
    score: float = 0.0


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None


class ChatResponse(BaseModel):
    answer: str
    citations: list[Citation] = Field(default_factory=list)
    tools_used: list[str] = Field(default_factory=list)
    blocked: bool = False               # True si un guardrail rechazó la petición
    guardrail_reason: str | None = None
    agent: str = "consulta"
    latency_ms: float = 0.0
    mode: str = "llm"                   # "llm" | "offline"
