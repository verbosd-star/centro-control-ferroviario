"""Cliente de Trenalia (datos Renfe/Adif en JSON): https://trenalia.org/api/v1

ATENCIÓN: el host estaba bloqueado desde el entorno de desarrollo; la forma del JSON es una
SUPOSICIÓN que hay que VERIFICAR contra su OpenAPI (``/openapi.json``). El cliente intenta
leer ese OpenAPI para descubrir las rutas (función pura ``discover_paths``) y, si no puede,
usa las rutas por defecto de ``DEFAULT_PATHS``. El mapeo JSON -> modelo vive en ``parse_*``.

Formas asumidas:

1. Trenes en circulación (``/trains/live`` por defecto). Se aceptan claves "en inglés" y las
   del visor de flota de Renfe::

     {"data": [ {"id": "...", "train_number": "00521", "product": "ALVIA",
                 "origin": "Madrid-Chamartín", "destination": "Gijón",
                 "latitude": 42.1, "longitude": -5.3, "next_station": "León",
                 "delay_minutes": 12, "timestamp": 1766050000} ]}
     # alternativa Renfe: {"codComercial": "00521", "desProducto": "ALVIA", "latitud": 42.1,
     #   "longitud": -5.3, "ultRetraso": "12", "desOrigen": ..., "desDestino": ...,
     #   "desEstSig": "León", "horaPaso": "10:42"}

2. Incidencias/avisos Adif (``/incidents``)::

     {"incidents": [ {"id": "ADIF-123", "title": "Avería de catenaria", "description": "...",
                      "category": "infraestructura", "severity": "alta", "line": "LAV Madrid-Sevilla",
                      "stations": ["Córdoba", "Puertollano"], "affected_services": ["02140"],
                      "start": "2026-12-18T08:00:00Z", "end": null, "active": true} ]}
   (alias en español: titulo, descripcion, tipo, gravedad, linea, estaciones, trenes_afectados,
   inicio, fin, activa).

3. Estaciones (``/stations``): ``[{"code": "60000", "name": "...", "lat": .., "lon": ..}]``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from ccf.config import Settings
from ccf.data.cleaning import normalize_category, normalize_service_type, normalize_severity
from ccf.data.sources._parse import (
    extract_list,
    parse_dt,
    pick,
    stable_id,
    to_bool,
    to_float,
    to_list,
    to_str,
    today_tag,
)
from ccf.data.sources.base import HttpSource, SourceBatch, SourceError
from ccf.data.sources.radardetrenes import parse_latlon, parse_station
from ccf.domain.models import Incident, Severity, Station, TrainPosition

SOURCE = "trenalia"
DEFAULT_PATHS: dict[str, str] = {"trains": "/trains/live", "incidents": "/incidents", "stations": "/stations"}

_PATH_KEYWORDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # recurso: (palabras obligatorias, palabras preferidas)
    "trains": (("train", "tren", "circulac", "fleet", "flota"), ("live", "realtime", "position", "posicion")),
    "incidents": (("incid", "aviso", "alert", "notice"), ()),
    "stations": (("station", "estacion"), ()),
}


# --------------------------------------------------------------------------- parsers puros


def discover_paths(openapi: Any, base_url: str) -> dict[str, str]:
    """Elige rutas de trenes/incidencias/estaciones a partir de un documento OpenAPI.

    Solo considera rutas GET sin parámetros de ruta (``{...}``). Las rutas se devuelven
    relativas a ``base_url`` (se quita el prefijo ``/api/v1`` si el OpenAPI lo incluye).
    """
    paths = dict(DEFAULT_PATHS)
    spec_paths = openapi.get("paths") if isinstance(openapi, Mapping) else None
    if not isinstance(spec_paths, Mapping):
        return paths
    prefix = urlsplit(base_url).path.rstrip("/")
    candidates = [p for p, ops in spec_paths.items()
                  if "{" not in p and isinstance(ops, Mapping) and "get" in ops]
    for resource, (required, preferred) in _PATH_KEYWORDS.items():
        matching = [p for p in candidates if any(k in p.lower() for k in required)]
        if not matching:
            continue
        matching.sort(key=lambda p: (not any(k in p.lower() for k in preferred), len(p)))
        chosen = matching[0]
        if prefix and chosen.startswith(prefix):
            chosen = chosen[len(prefix):] or "/"
        paths[resource] = chosen
    return paths


def parse_train(item: Mapping[str, Any], now: datetime | None = None) -> TrainPosition | None:
    now = now or datetime.now(UTC)
    number = to_str(pick(item, "train_number", "trainNumber", "number", "numero", "codComercial",
                         "cod_comercial", "codTren", "num_tren"))
    train_id = to_str(pick(item, "id", "train_id", "trainId", "idCirculacion", "codigo"))
    if not number and not train_id:
        return None
    number = number or train_id or ""
    lat, lon = parse_latlon(item)
    delay = to_float(pick(item, "delay_minutes", "delay_min", "delay", "retraso", "ultRetraso"))
    if delay is None:
        secs = to_float(pick(item, "delay_seconds", "delaySeconds"))
        delay = secs / 60.0 if secs is not None else 0.0
    return TrainPosition(
        # Id común entre fuentes (número + fecha) para que el mismo tren no se duplique en el mapa.
        train_id=f"{number}-{today_tag(now)}",
        train_number=number,
        service_type=normalize_service_type(pick(item, "product", "service_type", "type", "producto",
                                                 "desProducto", "des_producto", "codProducto", "tipo")),
        operator=to_str(pick(item, "company", "operator", "operador", "empresa")) or "Renfe",
        origin=to_str(pick(item, "origin", "origen", "desOrigen", "from")),
        destination=to_str(pick(item, "dest", "destination", "destino", "desDestino", "to")),
        lat=lat,
        lon=lon,
        next_station=to_str(pick(item, "next", "next_station", "nextStation", "desEstSig", "proxima_estacion",
                                 "codEstSig")),
        delay_min=delay,
        updated_at=parse_dt(pick(item, "timestamp", "updated_at", "updatedAt", "horaPaso", "time",
                                 "last_update"), ref=now) or now,
        source=SOURCE,
    )


def parse_trains(payload: Any, now: datetime | None = None) -> list[TrainPosition]:
    items = extract_list(payload, "trains", "trenes", "circulaciones", "trenesFlota", "flota")
    return [t for t in (parse_train(i, now) for i in items) if t is not None]


def parse_incident(item: Mapping[str, Any], now: datetime | None = None) -> Incident | None:
    now = now or datetime.now(UTC)
    title = to_str(pick(item, "title", "titulo", "header", "summary", "asunto"))
    description = to_str(pick(item, "description", "descripcion", "texto", "text", "body")) or ""
    incident_id = to_str(pick(item, "id", "incident_id", "codigo", "uuid"))
    if not title and description:
        title = description[:120]
    if not title:
        return None
    # La API real (verificada 2026-12-18) trae un bloque "svc" con la interpretación del aviso:
    # kind (delay/access/bus/info...), severity numérica 0-3, lines, stations[{name,lat,lon}], trains.
    svc = item.get("svc") if isinstance(item.get("svc"), Mapping) else {}
    category_raw = pick(item, "category", "categoria", "tipo", "type", "cause", "causa") or svc.get("kind")
    start = parse_dt(pick(item, "start", "inicio", "fecha_inicio", "start_date", "from", "firstSeen"),
                     ref=now)
    end = parse_dt(pick(item, "end", "fin", "fecha_fin", "end_date", "until"), ref=now)
    active = to_bool(pick(item, "active", "activa", "activo", "status", "estado"))
    if active is None:
        active = end is None or end > now
    return Incident(
        incident_id=incident_id or f"{SOURCE}-{stable_id(title, start)}",
        title=title,
        description=description,
        category=normalize_category(category_raw, title, description),
        severity=_svc_severity(svc) or normalize_severity(pick(item, "severity", "gravedad", "nivel",
                                                                "level", "priority")),
        line=to_str(pick(item, "line", "linea", "corridor", "corredor")) or (", ".join(
            str(x) for x in svc.get("lines") or []) or None),
        stations=[s for s in (to_str(x) for x in to_list(pick(item, "stations", "estaciones",
                                                              "affected_stations")) + to_list(svc.get("stations"))) if s],
        affected_services=[s for s in (to_str(x) for x in to_list(pick(
            item, "affected_services", "trenes_afectados", "trains", "services", "lineas_afectadas"))
            + to_list(svc.get("trains")) + to_list(svc.get("lines"))) if s],
        start=start,
        end=end,
        active=active,
        source=SOURCE,
    )


def _svc_severity(svc: Mapping[str, Any]) -> Severity | None:
    """Severidad 0-3 del bloque ``svc`` de Trenalia -> ``Severity``."""
    level = to_float(svc.get("severity"))
    if level is None:
        return None
    return [Severity.INFO, Severity.LOW, Severity.MEDIUM, Severity.HIGH][max(0, min(3, int(level)))]


def parse_incidents(payload: Any, now: datetime | None = None) -> list[Incident]:
    items = extract_list(payload, "incidents", "incidencias", "avisos", "alerts", "notices")
    return [i for i in (parse_incident(x, now) for x in items) if i is not None]


def parse_stations(payload: Any) -> list[Station]:
    items = extract_list(payload, "stations", "estaciones")
    return [s for s in (parse_station(i) for i in items) if s is not None]


# --------------------------------------------------------------------------- cliente


class TrenaliaClient(HttpSource):
    name = SOURCE

    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        super().__init__(settings, client)
        self.base = settings.trenalia_base_url.rstrip("/")
        self._paths: dict[str, str] | None = None

    def _openapi_urls(self) -> list[str]:
        parts = urlsplit(self.base)
        return [f"{self.base}/openapi.json", f"{parts.scheme}://{parts.netloc}/openapi.json"]

    def paths(self) -> dict[str, str]:
        """Rutas descubiertas en el OpenAPI (cacheadas) o las de por defecto."""
        if self._paths is None:
            self._paths = dict(DEFAULT_PATHS)
            for url in self._openapi_urls():
                try:
                    self._paths = discover_paths(self.get_json(url), self.base)
                    break
                except SourceError:
                    continue
        return self._paths

    def fetch(self) -> SourceBatch:
        """Trenes (obligatorio) + incidencias y estaciones (opcionales)."""
        now = datetime.now(UTC)
        paths = self.paths()
        batch = SourceBatch(source=SOURCE)
        batch.trains = parse_trains(self.get_json(self.base + paths["trains"]), now)
        try:
            batch.incidents = parse_incidents(self.get_json(self.base + paths["incidents"]), now)
        except SourceError as exc:
            batch.errors.append(str(exc))
        try:
            batch.stations = parse_stations(self.get_json(self.base + paths["stations"]))
        except SourceError as exc:
            batch.errors.append(str(exc))
        return batch
