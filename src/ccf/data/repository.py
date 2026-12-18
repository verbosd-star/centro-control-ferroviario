"""Repositorio SQLite (stdlib ``sqlite3``) con la API acordada en INTERFACES.md.

- Una sola conexión protegida por ``threading.RLock`` (válida desde cualquier hilo), modo WAL.
- Esquema creado al arrancar (idempotente).
- Las fechas se guardan como epoch UTC (REAL) para comparar y ordenar sin ambigüedad.
- Retención: ``purge()`` elimina datos de más de 24 h (lo llama la ingesta en cada ciclo).
"""
from __future__ import annotations

import math
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ccf.data.cleaning import fold, normalize_service_type
from ccf.domain.models import (
    Alert,
    DelayRecord,
    Incident,
    NetworkSnapshot,
    ServiceType,
    Station,
    TrainPosition,
)

RETENTION_H = 24
RECENT_TRAIN_WINDOW_MIN = 30     # un tren deja de "circular" si no aparece en el feed en 30 min
INCIDENT_SEEN_WINDOW_H = 2       # una incidencia sin fin que no se reporta en 2 h deja de estar activa

_SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT, lat REAL, lon REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS trains (
    train_id TEXT PRIMARY KEY, train_number TEXT NOT NULL, service_type TEXT NOT NULL,
    operator TEXT, origin TEXT, destination TEXT, lat REAL, lon REAL, next_station TEXT,
    delay_min REAL NOT NULL, updated_at REAL NOT NULL, source TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_trains_updated ON trains(updated_at);
CREATE INDEX IF NOT EXISTS ix_trains_number ON trains(train_number);
CREATE TABLE IF NOT EXISTS delays (
    train_id TEXT NOT NULL, train_number TEXT NOT NULL, service_type TEXT NOT NULL,
    station_code TEXT, station_name TEXT, station_key TEXT NOT NULL, name_key TEXT, scheduled REAL,
    delay_min REAL NOT NULL, observed_at REAL NOT NULL, source TEXT NOT NULL,
    slot TEXT NOT NULL,
    PRIMARY KEY (train_id, station_key, slot));
CREATE INDEX IF NOT EXISTS ix_delays_observed ON delays(observed_at);
CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY, payload TEXT NOT NULL, active INTEGER NOT NULL,
    end_ts REAL, seen_at REAL NOT NULL, source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY, payload TEXT NOT NULL, severity TEXT NOT NULL, created_at REAL NOT NULL);
"""


def _ts(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _dt(ts: float | None) -> datetime | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def percentile(values: list[float], pct: float) -> float:
    """Percentil con interpolación lineal (0 si no hay datos)."""
    if not values:
        return 0.0
    data = sorted(values)
    k = (len(data) - 1) * pct / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return data[lo] + (data[hi] - data[lo]) * (k - lo)


class Repository:
    """Almacén de trenes, retrasos, incidencias, alertas y estaciones."""

    def __init__(self, db_path: str | Path, delay_threshold_min: float = 5.0) -> None:
        self.db_path = str(db_path)
        self.delay_threshold_min = delay_threshold_min
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------------ infraestructura
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ escritura
    def upsert_trains(self, trains: list[TrainPosition]) -> int:
        rows = [(t.train_id, t.train_number, t.service_type.value, t.operator, t.origin, t.destination,
                 t.lat, t.lon, t.next_station, t.delay_min, _ts(t.updated_at), t.source) for t in trains]
        with self._tx() as conn:
            conn.executemany(
                """INSERT INTO trains VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(train_id) DO UPDATE SET train_number=excluded.train_number,
                   service_type=excluded.service_type, operator=excluded.operator, origin=excluded.origin,
                   destination=excluded.destination, lat=excluded.lat, lon=excluded.lon,
                   next_station=excluded.next_station, delay_min=excluded.delay_min,
                   updated_at=excluded.updated_at, source=excluded.source
                   WHERE excluded.updated_at >= trains.updated_at""", rows)
        return len(rows)

    def add_delays(self, delays: list[DelayRecord]) -> int:
        rows = []
        for d in delays:
            key = d.station_code or fold(d.station_name or "")
            slot = (d.scheduled or d.observed_at).astimezone(UTC).strftime("%Y%m%d%H%M")
            rows.append((d.train_id, d.train_number, d.service_type.value, d.station_code, d.station_name,
                         key, fold(d.station_name or ""), _ts(d.scheduled), d.delay_min, _ts(d.observed_at),
                         d.source, slot))
        with self._tx() as conn:
            conn.executemany("INSERT OR REPLACE INTO delays VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    def upsert_incidents(self, incidents: list[Incident]) -> int:
        seen = _ts(_now())
        rows = [(i.incident_id, i.model_dump_json(), int(i.active), _ts(i.end), seen, i.source)
                for i in incidents]
        with self._tx() as conn:
            conn.executemany("INSERT OR REPLACE INTO incidents VALUES (?,?,?,?,?,?)", rows)
        return len(rows)

    def replace_alerts(self, alerts: list[Alert]) -> int:
        """Sustituye el conjunto de alertas, conservando ``created_at`` de las que siguen vivas."""
        with self._tx() as conn:
            previous = {r["alert_id"]: r["created_at"] for r in
                        conn.execute("SELECT alert_id, created_at FROM alerts").fetchall()}
            conn.execute("DELETE FROM alerts")
            rows = []
            for alert in alerts:
                created = previous.get(alert.alert_id, _ts(alert.created_at))
                kept = alert.model_copy(update={"created_at": _dt(created)})
                rows.append((alert.alert_id, kept.model_dump_json(), alert.severity.value, created))
            conn.executemany("INSERT OR REPLACE INTO alerts VALUES (?,?,?,?)", rows)
        return len(alerts)

    def upsert_stations(self, stations: list[Station]) -> int:
        now = _ts(_now())
        rows = [(s.code, s.name, fold(s.name), s.lat, s.lon, now) for s in stations]
        with self._tx() as conn:
            conn.executemany(
                """INSERT INTO stations VALUES (?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                   name=excluded.name, name_key=excluded.name_key,
                   lat=COALESCE(excluded.lat, stations.lat), lon=COALESCE(excluded.lon, stations.lon),
                   updated_at=excluded.updated_at""", rows)
        return len(rows)

    def purge(self, older_than_h: int = RETENTION_H) -> dict[str, int]:
        """Elimina trenes, retrasos, incidencias inactivas y alertas de más de ``older_than_h`` horas."""
        cutoff = _ts(_now() - timedelta(hours=older_than_h))
        with self._tx() as conn:
            return {
                "trains": conn.execute("DELETE FROM trains WHERE updated_at < ?", (cutoff,)).rowcount,
                "delays": conn.execute("DELETE FROM delays WHERE observed_at < ?", (cutoff,)).rowcount,
                "incidents": conn.execute("DELETE FROM incidents WHERE seen_at < ?", (cutoff,)).rowcount,
                "alerts": conn.execute("DELETE FROM alerts WHERE created_at < ?", (cutoff,)).rowcount,
            }

    # ------------------------------------------------------------------ lectura
    @staticmethod
    def _row_to_train(r: sqlite3.Row) -> TrainPosition:
        return TrainPosition(
            train_id=r["train_id"], train_number=r["train_number"],
            service_type=ServiceType(r["service_type"]),
            operator=r["operator"] or "Renfe", origin=r["origin"], destination=r["destination"], lat=r["lat"],
            lon=r["lon"], next_station=r["next_station"], delay_min=r["delay_min"],
            updated_at=_dt(r["updated_at"]), source=r["source"],
        )

    def _recent_cutoff(self) -> float:
        latest = self._query("SELECT MAX(updated_at) AS m FROM trains")[0]["m"]
        return (latest or 0.0) - RECENT_TRAIN_WINDOW_MIN * 60

    def get_trains(self, service_type: str | None = None, min_delay: float | None = None,
                   limit: int = 500) -> list[TrainPosition]:
        """Circulaciones recientes (vistas en los últimos 30 min del feed), más retrasadas primero."""
        sql = "SELECT * FROM trains WHERE updated_at >= ?"
        params: list[Any] = [self._recent_cutoff()]
        if service_type:
            sql += " AND service_type = ?"
            params.append(normalize_service_type(service_type).value)
        if min_delay is not None:
            sql += " AND delay_min >= ?"
            params.append(min_delay)
        sql += " ORDER BY delay_min DESC, train_number LIMIT ?"
        params.append(max(0, int(limit)))
        return [self._row_to_train(r) for r in self._query(sql, params)]

    def get_train(self, train_id_or_number: str) -> TrainPosition | None:
        key = train_id_or_number.strip()
        rows = self._query(
            "SELECT * FROM trains WHERE train_id = ? OR train_number = ? OR ltrim(train_number, '0') = ? "
            "ORDER BY (train_id = ?) DESC, updated_at DESC LIMIT 1", (key, key, key.lstrip("0"), key))
        return self._row_to_train(rows[0]) if rows else None

    def get_delays(self, train_id: str | None = None, station: str | None = None,
                   since_minutes: int = 180) -> list[DelayRecord]:
        """Observaciones de retraso recientes, por tren (id o número) y/o estación (código o nombre)."""
        sql = "SELECT * FROM delays WHERE observed_at >= ?"
        params: list[Any] = [_ts(_now() - timedelta(minutes=since_minutes))]
        if train_id:
            sql += " AND (train_id = ? OR train_number = ?)"
            params += [train_id, train_id]
        if station:
            sql += " AND (station_code = ? OR name_key = ? OR name_key LIKE ?)"
            params += [station, fold(station), f"%{fold(station)}%"]
        sql += " ORDER BY observed_at"
        return [DelayRecord(
            train_id=r["train_id"], train_number=r["train_number"],
            service_type=ServiceType(r["service_type"]),
            station_code=r["station_code"], station_name=r["station_name"], scheduled=_dt(r["scheduled"]),
            delay_min=r["delay_min"], observed_at=_dt(r["observed_at"]), source=r["source"],
        ) for r in self._query(sql, params)]

    def get_incidents(self, active_only: bool = True) -> list[Incident]:
        """Incidencias; activas = marcadas activas, sin fin vencido y reportadas en las últimas 2 h."""
        now = _ts(_now())
        if active_only:
            rows = self._query(
                "SELECT payload FROM incidents WHERE active = 1 AND (end_ts IS NULL OR end_ts > ?) "
                "AND seen_at >= ? ORDER BY seen_at DESC", (now, now - INCIDENT_SEEN_WINDOW_H * 3600))
        else:
            rows = self._query("SELECT payload FROM incidents ORDER BY seen_at DESC")
        return [Incident.model_validate_json(r["payload"]) for r in rows]

    def get_alerts(self) -> list[Alert]:
        order = {"critica": 0, "alta": 1, "media": 2, "baja": 3, "info": 4}
        alerts = [Alert.model_validate_json(r["payload"]) for r in self._query("SELECT payload FROM alerts")]
        return sorted(alerts, key=lambda a: (order.get(a.severity.value, 9), a.alert_id))

    def stations(self) -> list[Station]:
        return [Station(code=r["code"], name=r["name"], lat=r["lat"], lon=r["lon"])
                for r in self._query("SELECT * FROM stations ORDER BY name")]

    # ------------------------------------------------------------------ resumen
    def get_snapshot(self) -> NetworkSnapshot:
        """Estado agregado de la red a partir de las circulaciones recientes."""
        now = _now()
        trains = self.get_trains(limit=100_000)
        delays = [t.delay_min for t in trains]
        latest = max(trains, key=lambda t: t.updated_at) if trains else None
        by_service: dict[str, dict[str, float]] = {}
        for stype in sorted({t.service_type.value for t in trains}):
            values = [t.delay_min for t in trains if t.service_type.value == stype]
            by_service[stype] = {
                "count": float(len(values)),
                "avg_delay": round(sum(values) / len(values), 2),
                "delayed": float(sum(v >= self.delay_threshold_min for v in values)),
            }
        alerts = self._query("SELECT COUNT(*) AS n FROM alerts")[0]["n"]
        return NetworkSnapshot(
            generated_at=now,
            trains_running=len(trains),
            trains_delayed=sum(d >= self.delay_threshold_min for d in delays),
            avg_delay_min=round(sum(delays) / len(delays), 2) if delays else 0.0,
            p90_delay_min=round(percentile(delays, 90), 2),
            active_incidents=len(self.get_incidents(active_only=True)),
            active_alerts=int(alerts),
            by_service=by_service,
            data_age_s=round((now - latest.updated_at).total_seconds(), 1) if latest else None,
            data_mode="sample" if latest is None or latest.source == "sample" else "live",
        )

    # ------------------------------------------------------------------ utilidades extra
    def alert_counts_by_severity(self) -> dict[str, int]:
        rows = self._query("SELECT severity, COUNT(*) AS n FROM alerts GROUP BY severity")
        return {r["severity"]: int(r["n"]) for r in rows}

    def debug_dump(self) -> dict[str, int]:
        """Número de filas por tabla (útil en tests y en el CLI)."""
        tables = ("stations", "trains", "delays", "incidents", "alerts")
        return {t: int(self._query(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]) for t in tables}


_repo: Repository | None = None
_repo_lock = threading.Lock()


def get_repository() -> Repository:
    """Singleton con la ruta y el umbral de retraso de ``get_settings()``."""
    global _repo
    if _repo is None:
        with _repo_lock:
            if _repo is None:
                from ccf.config import get_settings
                settings = get_settings()
                _repo = Repository(settings.db_path, delay_threshold_min=settings.delay_threshold_min)
    return _repo
