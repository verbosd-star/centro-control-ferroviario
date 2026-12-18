"""Limpieza y normalización de los modelos que producen las fuentes.

Reglas:
- Tipo de servicio: alias heterogéneos ("AV City", "MD", "Rodalies", "IC"...) -> ``ServiceType``.
- Nombres de estación: espacios, guiones y mayúsculas homogéneos; alias conocidos -> nombre canónico.
- Coordenadas: deben caer en la península + Baleares (+ Ceuta/Melilla) o en Canarias. Si vienen
  intercambiadas (lon, lat) se corrigen; si no son válidas se anulan (el tren se conserva).
- Retrasos fuera de [-30, 600] min: el registro se descarta.
- Marcas de tiempo: siempre con zona y en UTC; las ingenuas se interpretan como hora de Madrid.
  Se descartan las que están más de 1 h en el futuro.
- Deduplicación: trenes por ``train_id`` (gana el más reciente), retrasos por tren+estación+hora,
  incidencias por ``incident_id``.
Cada descarte incrementa ``INGEST_DROPPED{source, reason}``.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from ccf.data.sources._parse import MADRID
from ccf.data.sources.base import SourceBatch
from ccf.domain.models import DelayRecord, Incident, ServiceType, Severity, Station, TrainPosition
from ccf.observability.metrics import INGEST_DROPPED

MIN_DELAY_MIN = -30.0
MAX_DELAY_MIN = 600.0
MAX_FUTURE = timedelta(hours=1)

# (lat_min, lat_max, lon_min, lon_max)
BOUNDING_BOXES: tuple[tuple[float, float, float, float], ...] = (
    (35.1, 43.9, -9.6, 4.4),     # península, Baleares, Ceuta y Melilla
    (27.5, 29.5, -18.3, -13.3),  # Canarias
)

_SERVICE_ALIASES: dict[str, ServiceType] = {
    "AVE": ServiceType.AVE, "AV": ServiceType.AVE, "ALTA VELOCIDAD": ServiceType.AVE,
    "AVE INT": ServiceType.AVE, "AVE TGV": ServiceType.AVE, "OUIGO": ServiceType.AVE,
    "IRYO": ServiceType.AVE, "FRECCIAROSSA": ServiceType.AVE,
    "AVLO": ServiceType.AVLO, "AV LOW COST": ServiceType.AVLO,
    "AVANT": ServiceType.AVANT, "AVANT EXP": ServiceType.AVANT, "AV CITY": ServiceType.AVANT,
    "AVCITY": ServiceType.AVANT,
    "ALVIA": ServiceType.ALVIA,
    "EUROMED": ServiceType.EUROMED, "EMED": ServiceType.EUROMED,
    "INTERCITY": ServiceType.INTERCITY, "IC": ServiceType.INTERCITY, "INTERCITIES": ServiceType.INTERCITY,
    "MD": ServiceType.MEDIA_DISTANCIA, "MEDIA DISTANCIA": ServiceType.MEDIA_DISTANCIA,
    "MEDIA_DISTANCIA": ServiceType.MEDIA_DISTANCIA, "MEDIADISTANCIA": ServiceType.MEDIA_DISTANCIA,
    "TRD": ServiceType.MEDIA_DISTANCIA, "MD LD": ServiceType.MEDIA_DISTANCIA,
    "REGIONAL": ServiceType.REGIONAL, "REG": ServiceType.REGIONAL, "R": ServiceType.REGIONAL,
    "REGIONAL EXPRES": ServiceType.REGIONAL, "REX": ServiceType.REGIONAL, "REG EXP": ServiceType.REGIONAL,
    "RODALIES": ServiceType.CERCANIAS, "CERCANIAS": ServiceType.CERCANIAS, "C": ServiceType.CERCANIAS,
    "CER": ServiceType.CERCANIAS, "CERCANIAS RENFE": ServiceType.CERCANIAS,
}

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("meteorologia", ("METEO", "WEATHER", "NIEVE", "LLUVIA", "VIENTO", "TEMPORAL", "NIEBLA",
                      "INUNDA", "DANA", "HIELO", "CALOR", "INCENDIO")),
    ("obras", ("OBRA", "CONSTRUCTION", "MAINTENANCE", "MANTENIMIENTO", "TRABAJOS", "CORTE PROGRAMADO")),
    ("material", ("MATERIAL", "ROLLING", "AVERIA DE TREN", "AVERIA EN TREN", "TECHNICAL_PROBLEM",
                  "TREN AVERIADO")),
    ("infraestructura", ("INFRAEST", "CATENARIA", "SENAL", r"VIA\b", "ACCIDENT", "DESVIO", "ENCLAVAMIENTO",
                         "ARROLLAMIENTO", "SUMINISTRO", "POWER", "INFRASTRUCTURE")),
    ("aviso", ("AVISO", "NOTICE", "INFORMA", "HUELGA", "STRIKE", "OTHER_CAUSE")),
)

_SEVERITY_ALIASES: dict[str, Severity] = {
    "INFO": Severity.INFO, "INFORMATIVA": Severity.INFO, "UNKNOWN_SEVERITY": Severity.INFO,
    "BAJA": Severity.LOW, "LOW": Severity.LOW, "MINOR": Severity.LOW, "LEVE": Severity.LOW,
    "MEDIA": Severity.MEDIUM, "MEDIUM": Severity.MEDIUM, "MODERATE": Severity.MEDIUM,
    "WARNING": Severity.MEDIUM, "MODERADA": Severity.MEDIUM,
    "ALTA": Severity.HIGH, "HIGH": Severity.HIGH, "MAJOR": Severity.HIGH, "SEVERE": Severity.HIGH,
    "GRAVE": Severity.HIGH,
    "CRITICA": Severity.CRITICAL, "CRITICAL": Severity.CRITICAL, "MUY ALTA": Severity.CRITICAL,
}

# Variantes frecuentes de nombres de estación -> nombre canónico.
_STATION_ALIASES: dict[str, str] = {
    "MADRID PTA ATOCHA": "Madrid-Puerta de Atocha",
    "MADRID PUERTA DE ATOCHA": "Madrid-Puerta de Atocha",
    "MADRID ATOCHA": "Madrid-Puerta de Atocha",
    "MADRID PUERTA DE ATOCHA ALMUDENA GRANDES": "Madrid-Puerta de Atocha",
    "MADRID CHAMARTIN": "Madrid-Chamartín",
    "MADRID CHAMARTIN CLARA CAMPOAMOR": "Madrid-Chamartín",
    "BARCELONA SANTS": "Barcelona-Sants",
    "SEVILLA SANTA JUSTA": "Sevilla-Santa Justa",
    "VALENCIA JOAQUIN SOROLLA": "Valencia-Joaquín Sorolla",
    "ZARAGOZA DELICIAS": "Zaragoza-Delicias",
    "MALAGA MARIA ZAMBRANO": "Málaga-María Zambrano",
    "CORDOBA": "Córdoba",
    "LEON": "León",
    "A CORUNA": "A Coruña",
    "LA CORUNA": "A Coruña",
    "CACERES": "Cáceres",
}

_LOWER_WORDS = {"de", "del", "la", "las", "los", "el", "y", "i", "d"}

T = TypeVar("T")


# --------------------------------------------------------------------------- normalizadores


def fold(text: str) -> str:
    """Mayúsculas sin tildes ni puntuación, espacios simples (clave de comparación)."""
    norm = unicodedata.normalize("NFKD", text)
    norm = "".join(c for c in norm if not unicodedata.combining(c)).upper()
    norm = re.sub(r"[^A-Z0-9]+", " ", norm)
    return norm.strip()


def normalize_service_type(raw: object) -> ServiceType:
    """Mapea un texto de producto/servicio a ``ServiceType`` (OTRO si no se reconoce)."""
    if isinstance(raw, ServiceType):
        return raw
    if raw is None:
        return ServiceType.OTRO
    key = fold(str(raw))
    if not key:
        return ServiceType.OTRO
    if key in _SERVICE_ALIASES:
        return _SERVICE_ALIASES[key]
    if key.replace(" ", "_") in ServiceType.__members__:
        return ServiceType[key.replace(" ", "_")]
    # Códigos de línea de Cercanías/Rodalies: C1, C-3a, R2N, S1...
    if re.fullmatch(r"(C|R|S|RG|RT)\d+[A-Z]?( [A-Z])?", key.replace(" ", "")):
        return ServiceType.CERCANIAS if key.startswith(("C", "R", "S")) else ServiceType.REGIONAL
    for alias, stype in sorted(_SERVICE_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if len(alias) >= 3 and alias in key:
            return stype
    return ServiceType.OTRO


def normalize_category(*raw: object) -> str:
    """Categoría de incidencia a partir de textos sueltos (categoría, causa, título...)."""
    text = fold(" ".join(str(r) for r in raw if r))
    if not text:
        return "otra"
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(re.search(r"\b" + kw.replace("_", " "), text) for kw in keywords):
            return category
    return "otra"


def normalize_severity(raw: object, default: Severity = Severity.MEDIUM) -> Severity:
    """Severidad desde texto ("alta", "SEVERE"...) o número 1-5."""
    if isinstance(raw, Severity):
        return raw
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        order = list(Severity)
        return order[max(0, min(len(order) - 1, int(raw) - 1))]
    if raw is None:
        return default
    key = fold(str(raw))
    return _SEVERITY_ALIASES.get(key, _SEVERITY_ALIASES.get(key.replace(" LEVEL", ""), default))


def normalize_station_name(raw: str | None) -> str | None:
    """Nombre de estación legible y estable: alias canónicos, guiones y capitalización."""
    if raw is None:
        return None
    text = re.sub(r"\s+", " ", str(raw)).strip()
    if not text:
        return None
    canonical = _STATION_ALIASES.get(fold(text))
    if canonical:
        return canonical
    text = re.sub(r"\s*-\s*", "-", text)
    if text.isupper() or text.islower():
        text = _title_es(text)
    return text


def _title_es(text: str) -> str:
    words = re.split(r"(\s+|-)", text.lower())
    out = []
    for idx, word in enumerate(words):
        out.append(word if (idx > 0 and word in _LOWER_WORDS) else word[:1].upper() + word[1:])
    return "".join(out)


def valid_coords(lat: float | None, lon: float | None) -> bool:
    """True si (lat, lon) cae dentro de alguna caja de España."""
    if lat is None or lon is None:
        return False
    return any(a <= lat <= b and c <= lon <= d for a, b, c, d in BOUNDING_BOXES)


def fix_coords(lat: float | None, lon: float | None) -> tuple[float | None, float | None, bool]:
    """Devuelve (lat, lon, ok). Corrige pares intercambiados; anula los imposibles."""
    if lat is None or lon is None:
        return None, None, True          # ausencia de posición no es un error
    if valid_coords(lat, lon):
        return lat, lon, True
    if valid_coords(lon, lat):
        return lon, lat, True
    return None, None, False


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Datetime con zona en UTC (las ingenuas se interpretan como hora de Madrid)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MADRID)
    return dt.astimezone(UTC)


def delay_in_range(delay: float | None) -> bool:
    return delay is not None and MIN_DELAY_MIN <= delay <= MAX_DELAY_MIN


# --------------------------------------------------------------------------- limpieza por lotes


def _drop(source: str, reason: str) -> None:
    INGEST_DROPPED.labels(source=source, reason=reason).inc()


def _dedupe(items: Iterable[T], key: Callable[[T], object], newest: Callable[[T], datetime],
            source: str) -> list[T]:
    best: dict[object, T] = {}
    for item in items:
        k = key(item)
        if k in best:
            _drop(source, "duplicate")
            if newest(item) <= newest(best[k]):
                continue
        best[k] = item
    return list(best.values())


def clean_train(train: TrainPosition, now: datetime) -> tuple[TrainPosition | None, str | None]:
    """Limpia un tren. Devuelve (tren, None) o (None, motivo_descarte)."""
    if not train.train_id.strip() or not train.train_number.strip():
        return None, "missing_id"
    if not delay_in_range(train.delay_min):
        return None, "delay_out_of_range"
    updated = ensure_utc(train.updated_at)
    if updated is None or updated - now > MAX_FUTURE:
        return None, "future_timestamp"
    lat, lon, ok = fix_coords(train.lat, train.lon)
    return train.model_copy(update={
        "train_id": train.train_id.strip(),
        "train_number": train.train_number.strip(),
        "service_type": normalize_service_type(train.service_type),
        "origin": normalize_station_name(train.origin),
        "destination": normalize_station_name(train.destination),
        "next_station": normalize_station_name(train.next_station),
        "lat": lat, "lon": lon,
        "delay_min": round(float(train.delay_min), 2),
        "updated_at": updated,
    }), (None if ok else "coords_out_of_range")


def clean_trains(trains: Iterable[TrainPosition], source: str, now: datetime | None = None
                 ) -> list[TrainPosition]:
    now = now or datetime.now(UTC)
    kept: list[TrainPosition] = []
    for train in trains:
        cleaned, reason = clean_train(train, now)
        if reason:
            _drop(source, reason)       # "coords_out_of_range" anula la posición pero conserva el tren
        if cleaned is not None:
            kept.append(cleaned)
    return _dedupe(kept, lambda t: t.train_id, lambda t: t.updated_at, source)


def clean_delay(rec: DelayRecord, now: datetime) -> tuple[DelayRecord | None, str | None]:
    if not rec.train_id.strip():
        return None, "missing_id"
    if not delay_in_range(rec.delay_min):
        return None, "delay_out_of_range"
    observed = ensure_utc(rec.observed_at)
    if observed is None or observed - now > MAX_FUTURE:
        return None, "future_timestamp"
    if not (rec.station_code or rec.station_name):
        return None, "missing_station"
    return rec.model_copy(update={
        "train_id": rec.train_id.strip(),
        "service_type": normalize_service_type(rec.service_type),
        "station_name": normalize_station_name(rec.station_name),
        "station_code": (rec.station_code or "").strip() or None,
        "scheduled": ensure_utc(rec.scheduled),
        "observed_at": observed,
        "delay_min": round(float(rec.delay_min), 2),
    }), None


def delay_key(rec: DelayRecord) -> tuple[str, str, str]:
    """Clave natural de una observación: tren, estación y hora programada (u observada)."""
    station = rec.station_code or fold(rec.station_name or "")
    when = rec.scheduled or rec.observed_at
    return rec.train_id, station, when.strftime("%Y%m%d%H%M")


def clean_delays(delays: Iterable[DelayRecord], source: str, now: datetime | None = None
                 ) -> list[DelayRecord]:
    now = now or datetime.now(UTC)
    kept: list[DelayRecord] = []
    for rec in delays:
        cleaned, reason = clean_delay(rec, now)
        if cleaned is None:
            _drop(source, reason or "invalid")
        else:
            kept.append(cleaned)
    return _dedupe(kept, delay_key, lambda r: r.observed_at, source)


def clean_incidents(incidents: Iterable[Incident], source: str) -> list[Incident]:
    kept: list[Incident] = []
    for inc in incidents:
        if not inc.incident_id.strip() or not inc.title.strip():
            _drop(source, "missing_id")
            continue
        kept.append(inc.model_copy(update={
            "incident_id": inc.incident_id.strip(),
            "title": re.sub(r"\s+", " ", inc.title).strip(),
            "stations": [s for s in (normalize_station_name(x) for x in inc.stations) if s],
            "affected_services": sorted({s.strip() for s in inc.affected_services if s and s.strip()}),
            "start": ensure_utc(inc.start),
            "end": ensure_utc(inc.end),
        }))
    epoch = datetime.min.replace(tzinfo=UTC)
    return _dedupe(kept, lambda i: i.incident_id, lambda i: i.start or epoch, source)


def clean_stations(stations: Iterable[Station], source: str) -> list[Station]:
    kept: list[Station] = []
    for st in stations:
        name = normalize_station_name(st.name)
        if not st.code.strip() or not name:
            _drop(source, "missing_id")
            continue
        lat, lon, ok = fix_coords(st.lat, st.lon)
        if not ok:
            _drop(source, "coords_out_of_range")
        kept.append(Station(code=st.code.strip(), name=name, lat=lat, lon=lon))
    epoch = datetime.min.replace(tzinfo=UTC)
    return _dedupe(kept, lambda s: s.code, lambda s: epoch, source)


def clean_batch(batch: SourceBatch, now: datetime | None = None) -> SourceBatch:
    """Aplica todas las reglas a un lote completo de una fuente."""
    now = now or datetime.now(UTC)
    return SourceBatch(
        source=batch.source,
        trains=clean_trains(batch.trains, batch.source, now),
        delays=clean_delays(batch.delays, batch.source, now),
        incidents=clean_incidents(batch.incidents, batch.source),
        stations=clean_stations(batch.stations, batch.source),
        meta=dict(batch.meta),
        errors=list(batch.errors),
    )
