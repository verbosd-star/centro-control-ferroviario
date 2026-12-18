"""API REST del centro de control ferroviario (FastAPI).

Arranque local: ``uvicorn ccf.api.main:app --reload``.
Documentación interactiva en ``/docs``. Métricas Prometheus en ``/metrics``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.exceptions import HTTPException as StarletteHTTPException

from ccf.api import deps
from ccf.api.logging_setup import setup_logging
from ccf.config import Settings, get_settings
from ccf.domain.models import (
    Alert,
    ChatRequest,
    ChatResponse,
    Citation,
    DelayRecord,
    Incident,
    NetworkSnapshot,
    Station,
    TrainPosition,
)
from ccf.observability.metrics import HTTP_LATENCY, HTTP_REQUESTS

setup_logging()
log = logging.getLogger("ccf.api")

APP_VERSION = "0.1.0"

# Alias de dependencias inyectables (estilo Annotated recomendado por FastAPI).
RepoDep = Annotated[Any, Depends(deps.get_repo)]
KBDep = Annotated[Any, Depends(deps.get_kb)]
OrchestratorDep = Annotated[Any, Depends(deps.get_orchestrator)]
IngestDep = Annotated[Any, Depends(deps.get_ingest)]
SettingsDep = Annotated[Settings, Depends(deps.get_app_settings)]
_analysis_lock = threading.Lock()


# --------------------------------------------------------------------------- ciclo de vida
def _background_ingest_disabled() -> bool:
    return os.getenv("CCF_DISABLE_BACKGROUND_INGEST", "").strip().lower() in {"1", "true", "yes", "si", "sí"}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Crea el repositorio, hace una ingesta inicial y lanza la ingesta periódica en un hilo daemon."""
    stop_event = threading.Event()
    app.state.stop_event = stop_event
    app.state.ingest_thread = None
    if _background_ingest_disabled():
        log.info("ingesta en segundo plano desactivada (CCF_DISABLE_BACKGROUND_INGEST)")
    else:
        try:
            deps.get_repo()
            ingest = deps.get_ingest()
            # Ingesta inicial fuera del bucle de eventos para no bloquearlo.
            summary = await asyncio.to_thread(ingest.run_once)
            log.info("ingesta inicial completada", extra={"summary": summary})
            thread = threading.Thread(
                target=ingest.run_forever, args=(stop_event,), name="ccf-ingest", daemon=True
            )
            thread.start()
            app.state.ingest_thread = thread
        except Exception:  # la API debe arrancar aunque la ingesta falle
            log.exception("no se pudo iniciar la ingesta en segundo plano")
    try:
        yield
    finally:
        stop_event.set()
        thread = app.state.ingest_thread
        if thread is not None:
            thread.join(timeout=5)
        log.info("API detenida")


app = FastAPI(
    title="Centro de control ferroviario asistido por IA",
    version=APP_VERSION,
    description=(
        "Estado de la red ferroviaria española, analítica de retrasos, alertas y agentes de IA "
        "(consulta y monitor). Las recomendaciones de la IA requieren validación humana."
    ),
    lifespan=lifespan,
)

_settings = get_settings()
_origins = [o.strip() for o in _settings.cors_origins.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials="*" not in _origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------- middleware de métricas
@app.middleware("http")
async def metrics_and_logging(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Registra latencia y contador por plantilla de ruta (``/api/trains/{train_id}``), no por URL.

    Usar la plantilla evita que cada identificador cree una serie nueva en Prometheus.
    """
    start = time.perf_counter()
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
    try:
        response = await call_next(request)
    except Exception:
        log.exception("error no controlado", extra={"path": request.url.path, "request_id": request_id})
        response = JSONResponse(
            status_code=500,
            content={"error": "error_interno", "detail": "Error interno del servidor", "request_id": request_id},
        )
    elapsed = time.perf_counter() - start
    route = request.scope.get("route")
    path = getattr(route, "path", None) or "sin_ruta"
    HTTP_REQUESTS.labels(request.method, path, str(response.status_code)).inc()
    HTTP_LATENCY.labels(request.method, path).observe(elapsed)
    response.headers["X-Request-ID"] = request_id
    if path not in ("/metrics", "/health"):
        log.info(
            "petición",
            extra={
                "method": request.method,
                "path": path,
                "url": request.url.path,
                "status": response.status_code,
                "duration_ms": round(elapsed * 1000, 1),
                "client": request.client.host if request.client else None,
                "request_id": request_id,
            },
        )
    return response


# --------------------------------------------------------------------------- errores
@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": _error_code(exc.status_code), "detail": exc.detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [
        {"loc": list(e.get("loc", [])), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={"error": "validacion", "detail": "Parámetros no válidos", "errors": errors},
    )


def _error_code(status_code: int) -> str:
    return {
        400: "peticion_incorrecta",
        401: "no_autorizado",
        403: "prohibido",
        404: "no_encontrado",
        405: "metodo_no_permitido",
        429: "demasiadas_peticiones",
        503: "no_disponible",
    }.get(status_code, "error")


# --------------------------------------------------------------------------- sistema
@app.get("/health", tags=["sistema"])
def health(request: Request, settings: SettingsDep) -> dict[str, Any]:
    """Comprobación de vida (usada por Docker/compose). No toca la base de datos."""
    thread = getattr(request.app.state, "ingest_thread", None)
    return {
        "status": "ok",
        "version": APP_VERSION,
        "time": datetime.now(UTC).isoformat(),
        "data_mode": settings.data_mode,
        "llm_model": settings.llm_model,
        "llm_key_configured": bool(os.getenv("ANTHROPIC_API_KEY")),
        "background_ingest": bool(thread and thread.is_alive()),
    }


@app.get("/metrics", tags=["sistema"], include_in_schema=False)
def metrics() -> Response:
    """Métricas en formato de exposición de Prometheus."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# --------------------------------------------------------------------------- datos de red
@app.get("/api/snapshot", response_model=NetworkSnapshot, tags=["red"])
def snapshot(repo: RepoDep) -> NetworkSnapshot:
    """Resumen del estado de la red (KPIs)."""
    return repo.get_snapshot()


@app.get("/api/trains", response_model=list[TrainPosition], tags=["red"])
def trains(
    repo: RepoDep,
    service_type: str | None = Query(None, description="AVE, ALVIA, CERCANIAS..."),
    min_delay: float | None = Query(None, ge=-120, le=1440, description="Retraso mínimo en minutos"),
    limit: int = Query(500, ge=1, le=5000),
) -> list[TrainPosition]:
    """Circulaciones recientes con su posición y retraso."""
    return repo.get_trains(
        service_type=service_type.strip().upper() if service_type else None, min_delay=min_delay, limit=limit
    )


@app.get("/api/trains/{train_id}", response_model=TrainPosition, tags=["red"])
def train(train_id: str, repo: RepoDep) -> TrainPosition:
    """Una circulación por identificador o número de tren."""
    found = repo.get_train(train_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Tren '{train_id}' no encontrado")
    return found


@app.get("/api/stations", response_model=list[Station], tags=["red"])
def stations(repo: RepoDep) -> list[Station]:
    """Estaciones conocidas con coordenadas (para el mapa)."""
    return repo.stations()


@app.get("/api/delays", response_model=list[DelayRecord], tags=["red"])
def delays(
    repo: RepoDep,
    train_id: str | None = None,
    station: str | None = None,
    since_minutes: int = Query(180, ge=1, le=10080),
) -> list[DelayRecord]:
    """Observaciones de retraso por estación."""
    return repo.get_delays(train_id=train_id, station=station, since_minutes=since_minutes)


@app.get("/api/incidents", response_model=list[Incident], tags=["red"])
def incidents(repo: RepoDep, active_only: bool = True) -> list[Incident]:
    """Incidencias de infraestructura y avisos de operador."""
    return repo.get_incidents(active_only=active_only)


@app.get("/api/alerts", response_model=list[Alert], tags=["alertas"])
def alerts(repo: RepoDep) -> list[Alert]:
    """Alertas activas detectadas por la analítica de anomalías."""
    return repo.get_alerts()


@app.get("/api/alerts/analysis", tags=["alertas"], dependencies=[Depends(deps.require_api_key)])
def alerts_analysis(
    orchestrator: OrchestratorDep,
    refresh: bool = Query(False, description="Ignora la caché y vuelve a llamar al agente monitor"),
) -> dict[str, Any]:
    """Explicación de cada alerta y acciones recomendadas (agente monitor). Cacheado 60 s."""
    cache = deps.analysis_cache
    if not refresh and (hit := cache.get()) is not None:
        value, age = hit
        return {**value, "cached": True, "cache_age_s": round(age, 1)}
    # Un único cálculo a la vez: si llegan varias peticiones, las siguientes reutilizan el resultado.
    with _analysis_lock:
        if not refresh and (hit := cache.get()) is not None:
            value, age = hit
            return {**value, "cached": True, "cache_age_s": round(age, 1)}
        start = time.perf_counter()
        items = orchestrator.analyze_alerts()
        value = {
            "generated_at": datetime.now(UTC).isoformat(),
            "latency_ms": round((time.perf_counter() - start) * 1000, 1),
            "items": items,
        }
        cache.set(value)
    return {**value, "cached": False, "cache_age_s": 0.0}


# --------------------------------------------------------------------------- IA
@app.post(
    "/api/chat",
    response_model=ChatResponse,
    tags=["ia"],
    dependencies=[Depends(deps.require_api_key), Depends(deps.enforce_chat_rate_limit)],
)
def chat(req: ChatRequest, orchestrator: OrchestratorDep) -> ChatResponse:
    """Consulta en lenguaje natural al agente de consulta (con herramientas, RAG y guardrails)."""
    start = time.perf_counter()
    resp: ChatResponse = orchestrator.chat(req)
    if not resp.latency_ms:
        resp.latency_ms = round((time.perf_counter() - start) * 1000, 1)
    log.info(
        "chat",
        extra={
            "session_id": req.session_id,
            "blocked": resp.blocked,
            "guardrail_reason": resp.guardrail_reason,
            "tools_used": resp.tools_used,
            "mode": resp.mode,
            "latency_ms": resp.latency_ms,
        },
    )
    return resp


@app.get("/api/kb/search", response_model=list[Citation], tags=["ia"])
def kb_search(
    kb: KBDep,
    q: str = Query(..., min_length=2, max_length=500),
    k: int = Query(4, ge=1, le=20),
) -> list[Citation]:
    """Búsqueda directa en la base de conocimiento (protocolos y normativa ilustrativos)."""
    return kb.search(q, k)


# --------------------------------------------------------------------------- ingesta
@app.post("/api/ingest/run", tags=["ingesta"], dependencies=[Depends(deps.require_api_key)])
def ingest_run(ingest: IngestDep) -> dict[str, Any]:
    """Lanza una ingesta inmediata de todas las fuentes y devuelve su resumen."""
    summary = ingest.run_once()
    deps.analysis_cache.clear()  # las alertas pueden haber cambiado
    return {"status": "ok", "summary": summary}
