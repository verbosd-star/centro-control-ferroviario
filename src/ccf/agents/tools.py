"""Herramientas de SOLO LECTURA que los agentes pueden invocar.

* Las definiciones siguen el formato de la Messages API con ``"strict": true``: todos los campos
  están en ``required`` y los opcionales son nulables (``"type": ["string", "null"]``, o ``anyOf``
  con ``{"type": "null"}`` si llevan ``enum``), con
  ``additionalProperties: false``. Así el modelo siempre envía argumentos que validan el esquema.
* No hay ninguna herramienta que modifique la red: es la garantía estructural (más fuerte que el
  prompt) de que el sistema solo recomienda.
* Los resultados son JSON compacto y se recortan a ``MAX_RESULT_CHARS`` para no inflar el contexto.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ccf.domain.models import (
    Alert,
    Citation,
    DelayRecord,
    Incident,
    NetworkSnapshot,
    ServiceType,
    TrainPosition,
)
from ccf.observability.metrics import AGENT_TOOL_CALLS

MAX_RESULT_CHARS = 6000
MAX_LIST_ITEMS = 50


class RepositoryLike(Protocol):
    """Subconjunto del ``Repository`` (ver INTERFACES.md) que usan los agentes."""

    def get_trains(self, service_type: str | None = None, min_delay: float | None = None,
                   limit: int = 500) -> list[TrainPosition]: ...
    def get_train(self, train_id_or_number: str) -> TrainPosition | None: ...
    def get_delays(self, train_id: str | None = None, station: str | None = None,
                   since_minutes: int = 180) -> list[DelayRecord]: ...
    def get_incidents(self, active_only: bool = True) -> list[Incident]: ...
    def get_alerts(self) -> list[Alert]: ...
    def get_snapshot(self) -> NetworkSnapshot: ...


class KnowledgeBaseLike(Protocol):
    def search(self, query: str, k: int = 4) -> list[Citation]: ...


def _obj(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_SERVICE_TYPES = [s.value for s in ServiceType]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_network_snapshot",
        "description": "Resumen del estado actual de la red: trenes en circulación, retrasados, retraso medio y "
                       "p90, incidencias y alertas activas, desglose por tipo de servicio y antigüedad del dato.",
        "strict": True,
        "input_schema": _obj({}),
    },
    {
        "name": "list_trains",
        "description": "Lista circulaciones recientes ordenadas por retraso descendente. Filtros opcionales por tipo "
                       "de servicio y retraso mínimo en minutos. Usa null para no filtrar.",
        "strict": True,
        "input_schema": _obj({
            # anyOf y no "type": [..., "null"] + enum: el API rechaza un enum junto a un tipo lista
            # ("Enum value 'AVE' does not match declared type ['string', 'null']").
            "service_type": {"anyOf": [{"type": "string", "enum": list(_SERVICE_TYPES)}, {"type": "null"}],
                             "description": "Tipo de servicio (AVE, ALVIA, CERCANIAS...) o null."},
            "min_delay": {"type": ["number", "null"], "description": "Retraso mínimo en minutos o null."},
            "limit": {"type": ["integer", "null"], "description": "Máximo de resultados (1-50). null = 20."},
        }),
    },
    {
        "name": "get_train",
        "description": "Detalle de una circulación por identificador o número de tren (p. ej. '3150').",
        "strict": True,
        "input_schema": _obj({"train": {"type": "string", "description": "Número o identificador del tren."}}),
    },
    {
        "name": "get_delays",
        "description": "Observaciones de retraso por estación en los últimos minutos, opcionalmente filtradas por tren "
                       "o estación. Incluye un resumen agregado.",
        "strict": True,
        "input_schema": _obj({
            "train_id": {"type": ["string", "null"], "description": "Identificador o número de tren, o null."},
            "station": {"type": ["string", "null"], "description": "Código o nombre de estación, o null."},
            "since_minutes": {"type": ["integer", "null"], "description": "Ventana en minutos (1-1440). null = 180."},
        }),
    },
    {
        "name": "list_incidents",
        "description": "Incidencias de infraestructura y avisos de operador. active_only=true solo devuelve activas.",
        "strict": True,
        "input_schema": _obj({"active_only": {"type": ["boolean", "null"], "description": "null = true."}}),
    },
    {
        "name": "list_alerts",
        "description": "Alertas activas detectadas por la analítica (retrasos anómalos, propagación, incidencias "
                       "multiservicio, congestión, datos desactualizados), ordenadas por severidad.",
        "strict": True,
        "input_schema": _obj({}),
    },
    {
        "name": "search_procedures",
        "description": "Busca en la base de conocimiento de protocolos del centro de control (documentos "
                       "ilustrativos). Devuelve fragmentos con doc_id y sección para citarlos como [doc_id §sección].",
        "strict": True,
        "input_schema": _obj({
            "query": {"type": "string", "description": "Consulta en español."},
            "k": {"type": ["integer", "null"], "description": "Número de fragmentos (1-8). null = 4."},
        }),
    },
]

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)

SEVERITY_ORDER = {"critica": 0, "alta": 1, "media": 2, "baja": 3, "info": 4}


# ---------------------------------------------------------------------------
# Serialización compacta
# ---------------------------------------------------------------------------

def _ts(d: datetime | None) -> str | None:
    return d.isoformat(timespec="minutes") if d else None


def train_view(t: TrainPosition) -> dict[str, Any]:
    return {"train_id": t.train_id, "number": t.train_number, "service": t.service_type.value,
            "operator": t.operator, "origin": t.origin, "destination": t.destination,
            "next_station": t.next_station, "delay_min": round(t.delay_min, 1),
            "lat": t.lat, "lon": t.lon, "updated_at": _ts(t.updated_at), "source": t.source}


def delay_view(d: DelayRecord) -> dict[str, Any]:
    return {"train": d.train_number, "service": d.service_type.value,
            "station": d.station_name or d.station_code, "delay_min": round(d.delay_min, 1),
            "observed_at": _ts(d.observed_at)}


def incident_view(i: Incident) -> dict[str, Any]:
    return {"incident_id": i.incident_id, "title": i.title, "description": i.description[:300],
            "category": i.category, "severity": i.severity.value, "line": i.line,
            "stations": i.stations[:10], "affected_services": i.affected_services[:15],
            "start": _ts(i.start), "end": _ts(i.end), "active": i.active, "source": i.source}


def alert_view(a: Alert) -> dict[str, Any]:
    return {"alert_id": a.alert_id, "type": a.type.value, "severity": a.severity.value, "title": a.title,
            "detail": a.detail[:300], "train_ids": a.train_ids[:10], "stations": a.stations[:10],
            "incident_id": a.incident_id, "metrics": {k: round(v, 2) for k, v in a.metrics.items()},
            "created_at": _ts(a.created_at)}


def citation_view(c: Citation) -> dict[str, Any]:
    return {"doc_id": c.doc_id, "title": c.title, "section": c.section, "snippet": c.snippet,
            "score": c.score, "cite_as": f"[{c.doc_id} §{c.section}]"}


def _dumps(payload: Any) -> str:
    """JSON compacto; si excede el límite, recorta la lista principal y marca ``truncated``."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) <= MAX_RESULT_CHARS:
        return text
    if isinstance(payload, dict):
        for key, val in payload.items():
            if isinstance(val, list) and val:
                trimmed = dict(payload)
                items = list(val)
                while items and len(text) > MAX_RESULT_CHARS:
                    items = items[: max(0, len(items) * 3 // 4)]
                    trimmed[key] = items
                    trimmed["truncated"] = True
                    text = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"), default=str)
                if len(text) <= MAX_RESULT_CHARS:
                    return text
    return text[: MAX_RESULT_CHARS - 20] + '..."[truncado]"'


def _clamp(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return default if value is None else max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Ejecución
# ---------------------------------------------------------------------------

@dataclass
class ToolOutcome:
    content: str
    is_error: bool = False
    citations: list[Citation] = field(default_factory=list)


class ToolInputError(ValueError):
    """Argumentos inválidos: se devuelven al modelo como ``is_error`` para que se corrija."""


def run_tool(name: str, tool_input: dict[str, Any] | None, repo: RepositoryLike,
             kb: KnowledgeBaseLike) -> ToolOutcome:
    """Ejecuta una herramienta y devuelve el resultado con las citas recuperadas (si las hay)."""
    args = dict(tool_input or {})
    try:
        if name not in TOOL_NAMES:
            raise ToolInputError(f"Herramienta desconocida: {name}")
        outcome = _dispatch(name, args, repo, kb)
        AGENT_TOOL_CALLS.labels(tool=name, outcome="ok").inc()
        return outcome
    except ToolInputError as exc:
        AGENT_TOOL_CALLS.labels(tool=name if name in TOOL_NAMES else "desconocida", outcome="error").inc()
        return ToolOutcome(_dumps({"error": str(exc)}), True)
    except Exception as exc:  # noqa: BLE001 - un fallo del repositorio no debe tumbar el agente
        AGENT_TOOL_CALLS.labels(tool=name, outcome="error").inc()
        return ToolOutcome(_dumps({"error": f"Fallo al ejecutar {name}: {type(exc).__name__}"}), True)


def execute_tool(name: str, tool_input: dict[str, Any] | None, repo: RepositoryLike,
                 kb: KnowledgeBaseLike) -> tuple[str, bool]:
    """Contrato de INTERFACES.md: devuelve ``(json_str, is_error)``."""
    outcome = run_tool(name, tool_input, repo, kb)
    return outcome.content, outcome.is_error


def _dispatch(name: str, a: dict[str, Any], repo: RepositoryLike, kb: KnowledgeBaseLike) -> ToolOutcome:
    if name == "get_network_snapshot":
        return ToolOutcome(_dumps(repo.get_snapshot().model_dump(mode="json")))

    if name == "list_trains":
        service = a.get("service_type")
        if service is not None and service not in _SERVICE_TYPES:
            raise ToolInputError(f"service_type inválido: {service}. Valores: {_SERVICE_TYPES}")
        limit = _clamp(a.get("limit"), 20, 1, MAX_LIST_ITEMS)
        min_delay = a.get("min_delay")
        trains = repo.get_trains(service_type=service, min_delay=min_delay, limit=500)
        trains = sorted(trains, key=lambda t: t.delay_min, reverse=True)
        return ToolOutcome(_dumps({"count": len(trains), "returned": min(limit, len(trains)),
                                   "trains": [train_view(t) for t in trains[:limit]]}))

    if name == "get_train":
        ident = str(a.get("train") or "").strip()
        if not ident:
            raise ToolInputError("El parámetro 'train' es obligatorio.")
        train = repo.get_train(ident)
        if train is None:
            return ToolOutcome(_dumps({"found": False, "train": ident,
                                       "message": "No hay ninguna circulación reciente con ese número."}))
        delays = repo.get_delays(train_id=train.train_id, since_minutes=360)
        return ToolOutcome(_dumps({"found": True, "train": train_view(train),
                                   "recent_delays": [delay_view(d) for d in delays[-10:]]}))

    if name == "get_delays":
        since = _clamp(a.get("since_minutes"), 180, 1, 1440)
        delays = repo.get_delays(train_id=a.get("train_id"), station=a.get("station"), since_minutes=since)
        values = [d.delay_min for d in delays]
        summary = {"observations": len(values),
                   "avg_delay_min": round(sum(values) / len(values), 1) if values else 0.0,
                   "max_delay_min": round(max(values), 1) if values else 0.0}
        worst = sorted(delays, key=lambda d: d.delay_min, reverse=True)[:30]
        return ToolOutcome(_dumps({"since_minutes": since, "summary": summary,
                                   "delays": [delay_view(d) for d in worst]}))

    if name == "list_incidents":
        active = a.get("active_only")
        incidents = repo.get_incidents(active_only=True if active is None else bool(active))
        incidents = sorted(incidents, key=lambda i: SEVERITY_ORDER.get(i.severity.value, 9))
        return ToolOutcome(_dumps({"count": len(incidents),
                                   "incidents": [incident_view(i) for i in incidents[:30]]}))

    if name == "list_alerts":
        alerts = sorted(repo.get_alerts(), key=lambda x: SEVERITY_ORDER.get(x.severity.value, 9))
        return ToolOutcome(_dumps({"count": len(alerts), "alerts": [alert_view(x) for x in alerts[:30]]}))

    if name == "search_procedures":
        query = str(a.get("query") or "").strip()
        if not query:
            raise ToolInputError("El parámetro 'query' es obligatorio.")
        cits = kb.search(query, _clamp(a.get("k"), 4, 1, 8))
        payload: dict[str, Any] = {"results": [citation_view(c) for c in cits]}
        if not cits:
            payload["message"] = "Sin resultados relevantes en la base de conocimiento."
        payload["note"] = "Documentos ilustrativos de la práctica; no son normativa oficial (ver RCF)."
        return ToolOutcome(_dumps(payload), citations=cits)

    raise ToolInputError(f"Herramienta desconocida: {name}")  # pragma: no cover
