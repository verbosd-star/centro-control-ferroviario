"""Avisos de Renfe Cercanías en GTFS-Realtime (formato JSON). URL en ``settings.renfe_alerts_url``.

Se usa la estructura ESTÁNDAR de GTFS-RT (``FeedMessage``) serializada a JSON, tal como la
generan los conversores protobuf -> JSON (camelCase) o algunos servidores (snake_case);
ambas variantes se aceptan::

    {"header": {"gtfsRealtimeVersion": "2.0", "timestamp": "1766050000"},
     "entity": [
       {"id": "AVISO_123",
        "alert": {
          "activePeriod": [{"start": "1766040000", "end": "1766090000"}],
          "informedEntity": [{"agencyId": "1071", "routeId": "10T0001C1", "stopId": "18000",
                              "trip": {"tripId": "1234X"}}],
          "cause": "TECHNICAL_PROBLEM", "effect": "SIGNIFICANT_DELAYS",
          "headerText": {"translation": [{"text": "Retrasos en C1", "language": "es"}]},
          "descriptionText": {"translation": [{"text": "Por avería ...", "language": "es"}]},
          "severityLevel": "WARNING"}}]}

VERIFICAR contra el feed real de Renfe: en particular si los ``stopId`` son códigos Adif
(se guardan tal cual en ``Incident.stations``) y si los epoch vienen como texto o número.
El mapeo está en las funciones puras ``parse_alert``/``parse_feed``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from ccf.config import Settings
from ccf.data.cleaning import normalize_category
from ccf.data.sources._parse import parse_dt, pick, stable_id, to_list, to_str
from ccf.data.sources.base import HttpSource, SourceBatch
from ccf.domain.models import Incident, Severity

SOURCE = "renfe"

_CAUSE_CATEGORY: dict[str, str] = {
    "WEATHER": "meteorologia",
    "CONSTRUCTION": "obras",
    "MAINTENANCE": "obras",
    "TECHNICAL_PROBLEM": "infraestructura",
    "ACCIDENT": "infraestructura",
    "POLICE_ACTIVITY": "aviso",
    "MEDICAL_EMERGENCY": "aviso",
    "STRIKE": "aviso",
    "DEMONSTRATION": "aviso",
    "HOLIDAY": "aviso",
}

_EFFECT_SEVERITY: dict[str, Severity] = {
    "NO_SERVICE": Severity.HIGH,
    "SIGNIFICANT_DELAYS": Severity.MEDIUM,
    "REDUCED_SERVICE": Severity.MEDIUM,
    "DETOUR": Severity.MEDIUM,
    "MODIFIED_SERVICE": Severity.LOW,
    "STOP_MOVED": Severity.LOW,
    "ADDITIONAL_SERVICE": Severity.INFO,
    "OTHER_EFFECT": Severity.LOW,
    "UNKNOWN_EFFECT": Severity.LOW,
    "NO_EFFECT": Severity.INFO,
    "ACCESSIBILITY_ISSUE": Severity.LOW,
}

_LEVEL_SEVERITY: dict[str, Severity] = {
    "SEVERE": Severity.HIGH, "WARNING": Severity.MEDIUM, "INFO": Severity.INFO,
}


# --------------------------------------------------------------------------- parsers puros


def translated_text(obj: Any, lang: str = "es") -> str | None:
    """Texto de un ``TranslatedString`` priorizando ``lang``; acepta también texto plano."""
    if isinstance(obj, str):
        return obj.strip() or None
    translations = to_list(pick(obj, "translation", "translations")) if isinstance(obj, Mapping) else []
    texts = [t for t in translations if isinstance(t, Mapping) and to_str(t.get("text"))]
    for tr in texts:
        if (to_str(tr.get("language")) or "").lower().startswith(lang):
            return to_str(tr.get("text"))
    return to_str(texts[0].get("text")) if texts else None


def parse_periods(alert: Mapping[str, Any]) -> list[tuple[datetime | None, datetime | None]]:
    periods = to_list(pick(alert, "activePeriod", "active_period"))
    out = []
    for per in periods:
        if isinstance(per, Mapping):
            out.append((parse_dt(per.get("start")), parse_dt(per.get("end"))))
    return out


def is_active(periods: list[tuple[datetime | None, datetime | None]], now: datetime) -> bool:
    """Sin periodos = activo siempre (estándar GTFS-RT). Si no, ``now`` dentro de alguno."""
    if not periods:
        return True
    return any((s is None or s <= now) and (e is None or now <= e) for s, e in periods)


def _current_period(periods: list[tuple[datetime | None, datetime | None]], now: datetime
                    ) -> tuple[datetime | None, datetime | None]:
    for start, end in periods:
        if (start is None or start <= now) and (end is None or now <= end):
            return start, end
    return periods[0] if periods else (None, None)


def parse_informed(alert: Mapping[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Devuelve (routes, stops, trips) de ``informedEntity``."""
    routes: list[str] = []
    stops: list[str] = []
    trips: list[str] = []
    for ent in to_list(pick(alert, "informedEntity", "informed_entity")):
        if not isinstance(ent, Mapping):
            continue
        for bucket, value in ((routes, pick(ent, "routeId", "route_id", "trip.routeId", "trip.route_id")),
                              (stops, pick(ent, "stopId", "stop_id")),
                              (trips, pick(ent, "trip.tripId", "trip.trip_id"))):
            text = to_str(value)
            if text and text not in bucket:
                bucket.append(text)
    return routes, stops, trips


def severity_for(alert: Mapping[str, Any]) -> Severity:
    level = to_str(pick(alert, "severityLevel", "severity_level"))
    if level and level.upper() in _LEVEL_SEVERITY:
        return _LEVEL_SEVERITY[level.upper()]
    effect = (to_str(pick(alert, "effect")) or "UNKNOWN_EFFECT").upper()
    return _EFFECT_SEVERITY.get(effect, Severity.LOW)


def parse_alert(entity: Mapping[str, Any], now: datetime | None = None) -> Incident | None:
    """Una ``FeedEntity`` con ``alert`` -> ``Incident`` (None si no es alerta o no tiene texto)."""
    now = now or datetime.now(UTC)
    alert = entity.get("alert")
    if not isinstance(alert, Mapping) or entity.get("isDeleted") or entity.get("is_deleted"):
        return None
    header = translated_text(pick(alert, "headerText", "header_text"))
    description = translated_text(pick(alert, "descriptionText", "description_text")) or ""
    title = header or description[:120]
    if not title:
        return None
    routes, stops, trips = parse_informed(alert)
    periods = parse_periods(alert)
    start, end = _current_period(periods, now)
    cause = (to_str(alert.get("cause")) or "").upper()
    category = _CAUSE_CATEGORY.get(cause) or normalize_category(cause, title, description)
    return Incident(
        incident_id=to_str(entity.get("id")) or f"{SOURCE}-{stable_id(title, start)}",
        title=title,
        description=description,
        category="aviso" if category == "otra" else category,
        severity=severity_for(alert),
        line=", ".join(routes) or None,
        stations=stops,
        affected_services=routes + trips,
        start=start,
        end=end,
        active=is_active(periods, now),
        source=SOURCE,
    )


def parse_feed(payload: Any, now: datetime | None = None) -> list[Incident]:
    """``FeedMessage`` completo -> incidencias (ignora entidades que no son alertas)."""
    entities = to_list(pick(payload, "entity", "entities")) if isinstance(payload, Mapping) else \
        to_list(payload)
    out = [parse_alert(e, now) for e in entities if isinstance(e, Mapping)]
    return [i for i in out if i is not None]


# --------------------------------------------------------------------------- cliente


class RenfeGtfsRtClient(HttpSource):
    name = SOURCE

    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        super().__init__(settings, client)
        self.url = settings.renfe_alerts_url

    def fetch(self) -> SourceBatch:
        return SourceBatch(source=SOURCE, incidents=parse_feed(self.get_json(self.url)))
