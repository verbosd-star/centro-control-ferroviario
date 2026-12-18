"""Dependencias de FastAPI (inyección de repositorio, orquestador, ingesta y seguridad).

Las capas de datos e IA se importan de forma perezosa dentro de cada función: así la API
arranca y se puede testear aunque esos módulos aún no existan, y en los tests se sustituyen
por dobles con ``app.dependency_overrides``.
"""
from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status

from ccf.config import Settings, get_settings

if TYPE_CHECKING:  # solo para el tipado; no se importan en tiempo de ejecución
    from ccf.agents.orchestrator import Orchestrator
    from ccf.data.ingest import IngestService
    from ccf.data.repository import Repository
    from ccf.rag.retriever import KnowledgeBase

log = logging.getLogger("ccf.api")
_lock = threading.Lock()
_orchestrator: Orchestrator | None = None
_ingest: IngestService | None = None


def get_app_settings() -> Settings:
    """Configuración de la aplicación (sustituible en tests)."""
    return get_settings()


def _unavailable(component: str, exc: Exception) -> HTTPException:
    """Fallo al cargar un componente (p. ej. módulo aún no instalado) -> 503 claro, no un 500 opaco."""
    log.exception("componente no disponible", extra={"component": component})
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"{component} no disponible ({type(exc).__name__})",
    )


def get_repo() -> Repository:
    """Repositorio SQLite compartido (singleton de la capa de datos)."""
    try:
        from ccf.data.repository import get_repository

        return get_repository()
    except ImportError as exc:
        raise _unavailable("repositorio", exc) from exc


def get_kb() -> KnowledgeBase:
    """Base de conocimiento (RAG) compartida."""
    try:
        from ccf.rag.retriever import get_knowledge_base

        return get_knowledge_base()
    except ImportError as exc:
        raise _unavailable("base de conocimiento", exc) from exc


def get_orchestrator() -> Orchestrator:
    """Orquestador de agentes, creado una sola vez de forma segura entre hilos."""
    global _orchestrator
    if _orchestrator is None:
        with _lock:
            if _orchestrator is None:
                try:
                    from ccf.agents.orchestrator import Orchestrator
                except ImportError as exc:
                    raise _unavailable("orquestador de agentes", exc) from exc
                _orchestrator = Orchestrator(get_repo(), get_kb(), get_settings())
    return _orchestrator


def get_ingest() -> IngestService:
    """Servicio de ingesta compartido (el mismo que usa el hilo de fondo)."""
    global _ingest
    if _ingest is None:
        with _lock:
            if _ingest is None:
                try:
                    from ccf.data.ingest import IngestService
                except ImportError as exc:
                    raise _unavailable("servicio de ingesta", exc) from exc
                _ingest = IngestService(get_repo(), get_settings())
    return _ingest


# --------------------------------------------------------------------------- seguridad
def require_api_key(
    settings: Annotated[Settings, Depends(get_app_settings)],
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> None:
    """Exige la cabecera ``X-API-Key`` si ``CCF_API_KEY`` está definida; si no, no hace nada."""
    expected = settings.api_key.get_secret_value() if settings.api_key else ""
    if not expected:
        return
    if not x_api_key or not secrets.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Falta la cabecera X-API-Key o no es válida",
        )


# --------------------------------------------------------------------------- rate limit
class RateLimiter:
    """Limitador de ventana deslizante en memoria (por clave, normalmente la IP).

    Suficiente para una única réplica; con varias réplicas habría que usar Redis o similar.
    """

    def __init__(self, max_requests: int, window_s: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, float]:
        """Registra un intento. Devuelve (permitido, segundos hasta poder reintentar)."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window_s:
                hits.popleft()
            if len(hits) >= self.max_requests:
                return False, max(0.0, self.window_s - (now - hits[0]))
            hits.append(now)
            # Limpieza oportunista para que el diccionario no crezca sin límite.
            if len(self._hits) > 10_000:
                for k in [k for k, v in self._hits.items() if not v]:
                    del self._hits[k]
            return True, 0.0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


chat_rate_limiter = RateLimiter(int(os.getenv("CCF_CHAT_RATE_LIMIT_PER_MIN", "20")), 60.0)


def get_chat_rate_limiter() -> RateLimiter:
    return chat_rate_limiter


def enforce_chat_rate_limit(
    request: Request, limiter: Annotated[RateLimiter, Depends(get_chat_rate_limiter)]
) -> None:
    """Aplica el límite de peticiones por minuto e IP a ``/api/chat``."""
    client = request.client.host if request.client else "desconocido"
    allowed, retry_after = limiter.check(client)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Límite de {limiter.max_requests} consultas por minuto superado",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


# --------------------------------------------------------------------------- caché TTL
class TTLCache:
    """Caché de un único valor con caducidad (para el análisis de alertas con LLM)."""

    def __init__(self, ttl_s: float) -> None:
        self.ttl_s = ttl_s
        self._value: Any = None
        self._stored_at: float | None = None
        self._lock = threading.Lock()

    def get(self) -> tuple[Any, float] | None:
        """Devuelve (valor, edad en s) si sigue vigente, o None."""
        with self._lock:
            if self._stored_at is None:
                return None
            age = time.monotonic() - self._stored_at
            if age > self.ttl_s:
                return None
            return self._value, age

    def set(self, value: Any) -> None:
        with self._lock:
            self._value = value
            self._stored_at = time.monotonic()

    def clear(self) -> None:
        with self._lock:
            self._value, self._stored_at = None, None


analysis_cache = TTLCache(float(os.getenv("CCF_ALERTS_ANALYSIS_TTL_S", "60")))
