"""Cliente de Radar de Trenes (API REST pública sin clave): https://radardetrenes.com/api/v1

ATENCIÓN: desde el entorno de desarrollo este host estaba bloqueado, así que la forma del JSON
es una SUPOSICIÓN razonable que hay que VERIFICAR contra la documentación real. Todo el
mapeo JSON -> modelo está aislado en las funciones puras ``parse_*`` para ajustarlo sin
tocar el resto. Los parsers aceptan claves alternativas y descartan en silencio lo ilegible.

Endpoints y formas asumidas (ver constantes ``TRAINS_PATH``, ``BOARD_PATH``, ``PUNCTUALITY_PATH``):

1. ``GET /trains`` -> posiciones en tiempo real::

     {"trains": [ {"id": "03063-20261218", "number": "03063", "type": "AVE",
                   "operator": "Renfe", "origin": "Madrid-Puerta de Atocha",
                   "destination": "Barcelona-Sants", "lat": 41.2, "lon": -1.1,
                   "next_station": "Zaragoza-Delicias", "delay": 7,
                   "updated_at": "2026-12-18T10:15:00+01:00"} ]}

   También se acepta lista directa o envoltorio ``data``/``results``; posición en
   ``position``/``location`` ({lat, lon}) o GeoJSON ``coordinates`` [lon, lat]; retraso en
   minutos (``delay``, ``delay_min``, ``retraso``) o segundos (``delay_seconds``).

2. ``GET /stations/{code}/board`` -> tablero de una estación::

     {"station": {"code": "60000", "name": "Madrid-Puerta de Atocha", "lat": 40.4, "lon": -3.69},
      "departures": [ {"number": "03063", "type": "AVE", "destination": "Barcelona-Sants",
                       "scheduled": "10:30", "estimated": "10:37", "delay": 7} ],
      "arrivals": [ ... ]}

   Si falta ``delay`` se calcula como estimada - programada.

3. ``GET /punctuality`` -> puntualidad agregada por tipo de servicio::

     {"punctuality": [ {"service_type": "AVE", "on_time_pct": 91.2, "avg_delay": 3.4,
                        "trains": 120} ]}
   o un dict ``{"AVE": {"on_time_pct": ..., "avg_delay": ...}}``. Se guarda en ``batch.meta``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from ccf.config import Settings
from ccf.data.cleaning import normalize_service_type
from ccf.data.sources._parse import extract_list, parse_dt, pick, to_float, to_str, today_tag
from ccf.data.sources.base import HttpSource, SourceBatch, SourceError
from ccf.domain.models import DelayRecord, Station, TrainPosition

SOURCE = "radardetrenes"
TRAINS_PATH = "/fleet"  # verificado 2026-12-18 contra /openapi.json
BOARD_PATH = "/stations/{code}/board-renfe"
PUNCTUALITY_PATH = "/stats/punctuality"
# Estaciones cuyo tablero se consulta (códigos Adif habituales; VERIFICAR con la API).
BOARD_STATIONS: tuple[str, ...] = ("60000", "17000", "71801", "51003", "03216", "04040")

_ID_KEYS = ("id", "train_id", "trainId", "circulation_id", "codigo")
_NUMBER_KEYS = ("trainCode", "number", "train_number", "trainNumber", "numero", "num", "codComercial", "train")
_TYPE_KEYS = ("productName", "product", "type", "service_type", "serviceType", "service", "product", "producto", "tipo",
              "category", "brand")
_DELAY_MIN_KEYS = ("delay", "delay_min", "delayMinutes", "delay_minutes", "retraso", "ultRetraso")
_DELAY_SEC_KEYS = ("delay_seconds", "delaySeconds", "delay_s")
_TIME_KEYS = ("updated_at", "updatedAt", "timestamp", "last_update", "lastUpdate", "time", "ts")


# --------------------------------------------------------------------------- parsers puros


def parse_delay(item: Mapping[str, Any]) -> float | None:
    """Retraso en minutos desde claves en minutos o en segundos."""
    minutes = to_float(pick(item, *_DELAY_MIN_KEYS))
    if minutes is not None:
        return minutes
    seconds = to_float(pick(item, *_DELAY_SEC_KEYS))
    return None if seconds is None else seconds / 60.0


def parse_latlon(item: Mapping[str, Any]) -> tuple[float | None, float | None]:
    """Latitud/longitud desde claves planas, objeto anidado o GeoJSON [lon, lat]."""
    lat = to_float(pick(item, "lat", "latitude", "latitud", "position.lat", "location.lat",
                        "coords.lat", "position.latitude", "location.latitude"))
    lon = to_float(pick(item, "lon", "lng", "longitude", "longitud", "position.lon", "position.lng",
                        "location.lon", "location.lng", "coords.lon", "position.longitude",
                        "location.longitude"))
    if lat is None or lon is None:
        coords = pick(item, "coordinates", "geometry.coordinates", "position.coordinates")
        if isinstance(coords, list) and len(coords) >= 2:
            lon, lat = to_float(coords[0]), to_float(coords[1])
    return lat, lon


def parse_train(item: Mapping[str, Any], now: datetime | None = None) -> TrainPosition | None:
    """Un elemento de ``/trains`` -> ``TrainPosition`` (None si falta lo imprescindible)."""
    now = now or datetime.now(UTC)
    number = to_str(pick(item, *_NUMBER_KEYS))
    train_id = to_str(pick(item, *_ID_KEYS))
    if not number and not train_id:
        return None
    number = number or train_id or ""
    lat, lon = parse_latlon(item)
    return TrainPosition(
        # Id común entre fuentes (número + fecha) para que el mismo tren no se duplique en el mapa.
        train_id=f"{number}-{today_tag(now)}",
        train_number=number,
        service_type=normalize_service_type(pick(item, *_TYPE_KEYS)),
        operator=to_str(pick(item, "operator", "operador", "company", "agency")) or "Renfe",
        origin=to_str(pick(item, "originName", "origin", "from", "origen", "origin_name")),
        destination=to_str(pick(item, "destinationName", "destination", "to", "destino",
                                    "destination_name")),
        lat=lat,
        lon=lon,
        next_station=to_str(pick(item, "nextStationName", "next_station", "nextStation", "next_stop", "nextStop",
                                 "proxima_estacion")),
        delay_min=parse_delay(item) or 0.0,
        updated_at=parse_dt(pick(item, *_TIME_KEYS), ref=now) or now,
        source=SOURCE,
    )


def parse_trains(payload: Any, now: datetime | None = None) -> list[TrainPosition]:
    items = extract_list(payload, "trains", "trenes", "vehicles", "positions")
    return [t for t in (parse_train(i, now) for i in items) if t is not None]


def parse_station(obj: Any, fallback_code: str | None = None) -> Station | None:
    """Objeto estación (o simple nombre) -> ``Station``."""
    if isinstance(obj, str):
        return Station(code=fallback_code or obj, name=obj)
    if not isinstance(obj, Mapping):
        return None
    code = to_str(pick(obj, "code", "codigo", "id", "station_code", "stop_id")) or fallback_code
    name = to_str(pick(obj, "name", "nombre", "station_name", "stop_name"))
    if not code or not name:
        return None
    lat, lon = parse_latlon(obj)
    return Station(code=code, name=name, lat=lat, lon=lon)


def parse_board_entry(item: Mapping[str, Any], station: Station, now: datetime) -> DelayRecord | None:
    """Fila de tablero -> ``DelayRecord`` en esa estación."""
    number = to_str(pick(item, *_NUMBER_KEYS))
    if not number:
        return None
    scheduled = parse_dt(pick(item, "plannedTime", "scheduled", "scheduled_time", "planned", "hora", "hora_prevista",
                              "departure", "arrival"), ref=now)
    estimated = parse_dt(pick(item, "estimated", "expected", "real", "actual", "hora_estimada"), ref=now)
    delay = parse_delay(item)
    if delay is None and scheduled and estimated:
        delay = (estimated - scheduled).total_seconds() / 60.0
    if delay is None:
        return None
    return DelayRecord(
        train_id=to_str(pick(item, *_ID_KEYS)) or f"{number}-{today_tag(scheduled or now)}",
        train_number=number,
        service_type=normalize_service_type(pick(item, *_TYPE_KEYS)),
        station_code=station.code,
        station_name=station.name,
        scheduled=scheduled,
        delay_min=delay,
        observed_at=min(estimated or now, now),
        source=SOURCE,
    )


def parse_board(payload: Any, station_code: str, now: datetime | None = None
                ) -> tuple[Station | None, list[DelayRecord]]:
    """Respuesta completa de tablero -> (estación, observaciones de retraso)."""
    now = now or datetime.now(UTC)
    if not isinstance(payload, Mapping):
        payload = {"departures": payload}
    station = parse_station(pick(payload, "station", "estacion"), station_code) \
        or Station(code=station_code, name=station_code)
    rows: list[Mapping[str, Any]] = []
    for key in ("departures", "salidas", "arrivals", "llegadas", "board", "trains"):
        rows.extend(extract_list(payload.get(key)))
    records = [parse_board_entry(r, station, now) for r in rows]
    return station, [r for r in records if r is not None]


def parse_punctuality(payload: Any) -> dict[str, dict[str, float]]:
    """Puntualidad agregada -> ``{"AVE": {"on_time_pct": 91.2, "avg_delay": 3.4}}``."""
    out: dict[str, dict[str, float]] = {}
    items = extract_list(payload, "punctuality", "puntualidad", "services")
    if not items and isinstance(payload, Mapping):
        source = payload.get("punctuality", payload)
        if isinstance(source, Mapping):
            items = [{"service_type": k, **v} for k, v in source.items() if isinstance(v, Mapping)]
    for item in items:
        stype = normalize_service_type(pick(item, *_TYPE_KEYS, "service_type"))
        values = {
            "on_time_pct": to_float(pick(item, "on_time_pct", "punctuality", "puntualidad", "pct")),
            "avg_delay": to_float(pick(item, "avg_delay", "average_delay", "retraso_medio")),
            "trains": to_float(pick(item, "trains", "count", "total")),
        }
        clean = {k: v for k, v in values.items() if v is not None}
        if clean:
            out[stype.value] = clean
    return out


# --------------------------------------------------------------------------- cliente


class RadarDeTrenesClient(HttpSource):
    name = SOURCE

    def __init__(self, settings: Settings, client: httpx.Client | None = None,
                 board_stations: tuple[str, ...] = BOARD_STATIONS) -> None:
        super().__init__(settings, client)
        self.base = settings.radardetrenes_base_url.rstrip("/")
        self.board_stations = board_stations

    def fetch(self) -> SourceBatch:
        """Posiciones (obligatorio) + tableros y puntualidad (opcionales, fallos parciales)."""
        now = datetime.now(UTC)
        batch = SourceBatch(source=SOURCE)
        batch.trains = parse_trains(self.get_json(self.base + TRAINS_PATH), now)
        for code in self.board_stations:
            try:
                station, records = parse_board(self.get_json(self.base + BOARD_PATH.format(code=code)),
                                               code, now)
            except SourceError as exc:
                batch.errors.append(str(exc))
                continue
            if station:
                batch.stations.append(station)
            batch.delays.extend(records)
        try:
            batch.meta["punctuality"] = parse_punctuality(self.get_json(self.base + PUNCTUALITY_PATH))
        except SourceError as exc:
            batch.errors.append(str(exc))
        return batch
