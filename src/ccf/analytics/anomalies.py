"""Detección de situaciones relevantes en la red (función pura ``detect_alerts``).

Reglas:
1. **Retraso anómalo** (``retraso_anomalo``): z-score robusto por tipo de servicio
   (mediana y MAD de la población actual + histórico reciente) >= ``settings.anomaly_zscore``
   y retraso >= ``settings.anomaly_min_delay_min``. Con poca población se exige el doble del
   mínimo en minutos.
2. **Propagación de retraso** (``propagacion_retraso``): un tren cuyo retraso no deja de crecer
   en sus últimas 3 estaciones consecutivas, con un aumento total >= 10 min.
3. **Congestión de estación** (``congestion_estacion``): >= 3 trenes distintos retrasados en la
   misma estación en los últimos 30 min y al menos el 40 % de los que pasaron por ella.
4. **Incidencia multiservicio** (``incidencia_multiservicio``): incidencia activa con
   >= ``settings.multi_service_min`` servicios afectados (declarados o trenes retrasados cerca
   de sus estaciones).
5. **Datos desactualizados** (``datos_desactualizados``): el dato más reciente supera
   ``settings.stale_data_s``.

El ``alert_id`` es un hash del tipo y de las entidades implicadas (tren, estación o
incidencia), así que una situación que persiste conserva el mismo id entre ciclos.
"""
from __future__ import annotations

import hashlib
import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from ccf.config import Settings
from ccf.data.cleaning import fold
from ccf.domain.models import Alert, AlertType, DelayRecord, Incident, Severity, Station, TrainPosition

MAD_SCALE = 1.4826            # MAD -> desviación típica equivalente en una normal
MAD_FLOOR_MIN = 1.0           # evita z-scores infinitos cuando casi todos van en hora
MIN_POPULATION = 8
PROPAGATION_STATIONS = 3
PROPAGATION_MIN_GROWTH = 10.0
PROPAGATION_WINDOW_MIN = 60
CONGESTION_WINDOW_MIN = 30
CONGESTION_MIN_TRAINS = 3
CONGESTION_MIN_RATIO = 0.4
INCIDENT_NEAR_KM = 40.0
INCIDENT_WINDOW_MIN = 60

_SEV_ORDER = [Severity.INFO, Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]


# --------------------------------------------------------------------------- utilidades


def alert_id(kind: AlertType, *entities: str) -> str:
    """Id estable: tipo + hash corto de las entidades (ordenadas)."""
    raw = kind.value + "|" + "|".join(sorted(entities))
    return f"{kind.value}-{hashlib.sha1(raw.encode()).hexdigest()[:10]}"


def max_severity(*sevs: Severity) -> Severity:
    return max(sevs, key=_SEV_ORDER.index)


def robust_z(value: float, population: Sequence[float]) -> tuple[float, float, float]:
    """(z, mediana, MAD escalada) de ``value`` respecto a ``population``."""
    med = statistics.median(population)
    mad = statistics.median(abs(x - med) for x in population) * MAD_SCALE
    mad = max(mad, MAD_FLOOR_MIN)
    return (value - med) / mad, med, mad


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def _station_key(rec: DelayRecord) -> str:
    return fold(rec.station_name or "") or (rec.station_code or "")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- regla 1


def _delay_severity(delay: float, z: float) -> Severity:
    """Severidad por minutos de retraso; un z-score extremo (>= 8) la sube un nivel (hasta alta)."""
    if delay >= 90:
        return Severity.CRITICAL
    sev = Severity.HIGH if delay >= 45 else Severity.MEDIUM if delay >= 25 else Severity.LOW
    if z >= 8 and sev != Severity.HIGH:
        sev = _SEV_ORDER[_SEV_ORDER.index(sev) + 1]
    return sev


def anomalous_delay_alerts(trains: Sequence[TrainPosition], delays: Sequence[DelayRecord],
                           settings: Settings, now: datetime) -> list[Alert]:
    population: dict[str, list[float]] = defaultdict(list)
    for rec in delays:
        population[rec.service_type.value].append(rec.delay_min)
    for t in trains:
        population[t.service_type.value].append(t.delay_min)
    out = []
    for t in trains:
        if t.delay_min < settings.anomaly_min_delay_min:
            continue
        pop = population[t.service_type.value]
        if len(pop) >= MIN_POPULATION:
            z, med, mad = robust_z(t.delay_min, pop)
            if z < settings.anomaly_zscore:
                continue
        elif t.delay_min >= 2 * settings.anomaly_min_delay_min:
            z, med, mad = float("nan"), float("nan"), float("nan")
        else:
            continue
        metrics = {"delay_min": t.delay_min, "population": float(len(pop))}
        if not math.isnan(z):
            metrics |= {"zscore": round(z, 2), "median_min": round(med, 2), "mad_min": round(mad, 2)}
        out.append(Alert(
            alert_id=alert_id(AlertType.ANOMALOUS_DELAY, t.train_id),
            type=AlertType.ANOMALOUS_DELAY,
            severity=_delay_severity(t.delay_min, 0.0 if math.isnan(z) else z),
            title=f"Retraso anómalo en {t.service_type.value} {t.train_number}",
            detail=(f"El tren {t.train_number} ({t.origin or '?'} → {t.destination or '?'}) acumula "
                    f"{t.delay_min:.0f} min de retraso"
                    + (f", z-score {z:.1f} frente a la mediana de su servicio ({med:.1f} min)."
                       if not math.isnan(z) else ", muy por encima del umbral (población insuficiente).")),
            train_ids=[t.train_id],
            stations=[s for s in (t.next_station,) if s],
            metrics=metrics,
            created_at=now,
        ))
    return out


# --------------------------------------------------------------------------- regla 2


def _per_station_sequence(records: Iterable[DelayRecord]) -> list[DelayRecord]:
    """Última observación de cada estación, en orden de paso."""
    last: dict[str, DelayRecord] = {}
    for rec in sorted(records, key=lambda r: _aware(r.observed_at)):
        key = _station_key(rec)
        last.pop(key, None)
        last[key] = rec
    return list(last.values())


def propagation_alerts(delays: Sequence[DelayRecord], settings: Settings, now: datetime) -> list[Alert]:
    by_train: dict[str, list[DelayRecord]] = defaultdict(list)
    for rec in delays:
        by_train[rec.train_id].append(rec)
    out = []
    window = now - timedelta(minutes=PROPAGATION_WINDOW_MIN)
    for train_id, records in by_train.items():
        seq = _per_station_sequence(records)[-PROPAGATION_STATIONS:]
        if len(seq) < PROPAGATION_STATIONS or _aware(seq[-1].observed_at) < window:
            continue
        values = [r.delay_min for r in seq]
        growth = values[-1] - values[0]
        increasing = all(b >= a for a, b in pairwise(values))
        if not increasing or growth < PROPAGATION_MIN_GROWTH or values[-1] < settings.delay_threshold_min:
            continue
        sev = Severity.HIGH if growth >= 30 or values[-1] >= 60 else \
            Severity.MEDIUM if growth >= 15 or values[-1] >= 30 else Severity.LOW
        names = [r.station_name or r.station_code or "?" for r in seq]
        out.append(Alert(
            alert_id=alert_id(AlertType.DELAY_PROPAGATION, train_id),
            type=AlertType.DELAY_PROPAGATION,
            severity=sev,
            title=f"Retraso en aumento del {seq[-1].service_type.value} {seq[-1].train_number}",
            detail=("El retraso crece en estaciones consecutivas: "
                    + ", ".join(f"{n} ({v:.0f} min)" for n, v in zip(names, values, strict=False))
                    + f". Aumento de {growth:.0f} min."),
            train_ids=[train_id],
            stations=names,
            metrics={"delay_min": values[-1], "growth_min": round(growth, 1), "stations": float(len(seq))},
            created_at=now,
        ))
    return out


# --------------------------------------------------------------------------- regla 3


def congestion_alerts(delays: Sequence[DelayRecord], settings: Settings, now: datetime) -> list[Alert]:
    since = now - timedelta(minutes=CONGESTION_WINDOW_MIN)
    seen: dict[str, dict[str, DelayRecord]] = defaultdict(dict)
    for rec in delays:
        if _aware(rec.observed_at) >= since:
            seen[_station_key(rec)][rec.train_id] = rec
    out = []
    for key, by_train in seen.items():
        delayed = [r for r in by_train.values() if r.delay_min >= settings.delay_threshold_min]
        ratio = len(delayed) / len(by_train)
        if len(delayed) < CONGESTION_MIN_TRAINS or ratio < CONGESTION_MIN_RATIO:
            continue
        avg = sum(r.delay_min for r in delayed) / len(delayed)
        sev = Severity.HIGH if len(delayed) >= 8 or avg >= 30 else \
            Severity.MEDIUM if len(delayed) >= 5 or avg >= 15 else Severity.LOW
        name = delayed[0].station_name or delayed[0].station_code or key
        out.append(Alert(
            alert_id=alert_id(AlertType.STATION_CONGESTION, key),
            type=AlertType.STATION_CONGESTION,
            severity=sev,
            title=f"Varios trenes retrasados en {name}",
            detail=(f"{len(delayed)} de {len(by_train)} trenes han pasado por {name} con retraso en los "
                    f"últimos {CONGESTION_WINDOW_MIN} min (media {avg:.0f} min)."),
            train_ids=sorted(r.train_id for r in delayed),
            stations=[name],
            metrics={"delayed_trains": float(len(delayed)), "ratio": round(ratio, 2),
                     "avg_delay_min": round(avg, 1)},
            created_at=now,
        ))
    return out


# --------------------------------------------------------------------------- regla 4


def _incident_coords(incident: Incident, stations: Sequence[Station]) -> list[tuple[float, float]]:
    wanted = {fold(s) for s in incident.stations}
    return [(s.lat, s.lon) for s in stations
            if s.lat is not None and s.lon is not None
            and (fold(s.name) in wanted or s.code in incident.stations)]


def _trains_near_incident(incident: Incident, trains: Sequence[TrainPosition],
                          delays: Sequence[DelayRecord], stations: Sequence[Station],
                          settings: Settings, now: datetime) -> dict[str, float]:
    """Trenes retrasados en el entorno de la incidencia -> retraso (por número de tren)."""
    names = {fold(s) for s in incident.stations}
    coords = _incident_coords(incident, stations)
    near: dict[str, float] = {}
    for t in trains:
        if t.delay_min < settings.delay_threshold_min:
            continue
        by_name = t.next_station is not None and fold(t.next_station) in names
        by_dist = t.lat is not None and t.lon is not None and any(
            haversine_km((t.lat, t.lon), c) <= INCIDENT_NEAR_KM for c in coords)
        if by_name or by_dist:
            near[t.train_number] = t.delay_min
    since = now - timedelta(minutes=INCIDENT_WINDOW_MIN)
    for rec in delays:
        if (rec.delay_min >= settings.delay_threshold_min and _aware(rec.observed_at) >= since
                and (_station_key(rec) in names or rec.station_code in incident.stations)):
            near[rec.train_number] = max(near.get(rec.train_number, 0.0), rec.delay_min)
    return near


def multi_service_alerts(trains: Sequence[TrainPosition], delays: Sequence[DelayRecord],
                         incidents: Sequence[Incident], stations: Sequence[Station],
                         settings: Settings, now: datetime) -> list[Alert]:
    out = []
    by_number = {t.train_number: t for t in trains}
    for inc in incidents:
        if not inc.active or (inc.end is not None and _aware(inc.end) < now):
            continue
        near = _trains_near_incident(inc, trains, delays, stations, settings, now)
        services = set(inc.affected_services) | set(near)
        if len(services) < settings.multi_service_min:
            continue
        by_count = Severity.HIGH if len(services) >= 10 else \
            Severity.MEDIUM if len(services) >= 6 else Severity.LOW
        sev = max_severity(inc.severity, by_count)
        if inc.severity == Severity.HIGH and len(services) >= 15:
            sev = Severity.CRITICAL
        avg = sum(near.values()) / len(near) if near else 0.0
        out.append(Alert(
            alert_id=alert_id(AlertType.MULTI_SERVICE_INCIDENT, inc.incident_id),
            type=AlertType.MULTI_SERVICE_INCIDENT,
            severity=sev,
            title=f"Incidencia con {len(services)} servicios afectados: {inc.title}",
            detail=(f"{inc.title} ({inc.category}). Servicios afectados: {', '.join(sorted(services)[:12])}"
                    + ("…" if len(services) > 12 else "")
                    + (f". Retraso medio de los trenes en la zona: {avg:.0f} min." if near else ".")),
            train_ids=sorted(by_number[n].train_id for n in services if n in by_number),
            stations=list(inc.stations),
            incident_id=inc.incident_id,
            metrics={"services": float(len(services)), "delayed_nearby": float(len(near)),
                     "avg_delay_min": round(avg, 1)},
            created_at=now,
        ))
    return out


# --------------------------------------------------------------------------- regla 5


def stale_data_alerts(trains: Sequence[TrainPosition], settings: Settings, now: datetime) -> list[Alert]:
    if not trains:
        return [Alert(
            alert_id=alert_id(AlertType.DATA_STALE, "network"), type=AlertType.DATA_STALE,
            severity=Severity.MEDIUM, title="Sin datos de circulación",
            detail="No hay ninguna circulación reciente en el repositorio. Revise la ingesta y las fuentes.",
            metrics={"trains": 0.0}, created_at=now,
        )]
    newest = max(_aware(t.updated_at) for t in trains)
    age = (now - newest).total_seconds()
    if age <= settings.stale_data_s:
        return []
    sev = Severity.HIGH if age > 3 * settings.stale_data_s else Severity.MEDIUM
    return [Alert(
        alert_id=alert_id(AlertType.DATA_STALE, "network"), type=AlertType.DATA_STALE, severity=sev,
        title="Datos de red desactualizados",
        detail=(f"El dato más reciente tiene {age / 60:.0f} min "
                f"(límite {settings.stale_data_s / 60:.0f} min)."),
        metrics={"data_age_s": round(age, 1), "limit_s": float(settings.stale_data_s)}, created_at=now,
    )]


# --------------------------------------------------------------------------- orquestación


def _unexplained(alerts: list[Alert], explained: set[str]) -> list[Alert]:
    """Quita los retrasos anómalos ya explicados por una incidencia multiservicio (salvo críticos)."""
    return [a for a in alerts if a.severity == Severity.CRITICAL or not set(a.train_ids) & explained]


def detect_alerts(trains: Sequence[TrainPosition], delays: Sequence[DelayRecord],
                  incidents: Sequence[Incident], settings: Settings, now: datetime | None = None,
                  stations: Sequence[Station] | None = None) -> list[Alert]:
    """Aplica todas las reglas y devuelve las alertas ordenadas por severidad (sin duplicados).

    Los retrasos anómalos de trenes ya incluidos en una alerta de incidencia multiservicio se
    omiten (salvo los críticos): el retraso está explicado y la alerta de incidencia los agrupa.
    """
    now = now or datetime.now(UTC)
    incident_alerts = multi_service_alerts(trains, delays, incidents, stations or [], settings, now)
    explained = {tid for a in incident_alerts for tid in a.train_ids}
    alerts = [
        *_unexplained(anomalous_delay_alerts(trains, delays, settings, now), explained),
        *propagation_alerts(delays, settings, now),
        *congestion_alerts(delays, settings, now),
        *incident_alerts,
        *stale_data_alerts(trains, settings, now),
    ]
    unique = {a.alert_id: a for a in alerts}
    return sorted(unique.values(), key=lambda a: (-_SEV_ORDER.index(a.severity), a.type.value, a.alert_id))
