"""Servicio de ingesta: fuentes -> limpieza -> repositorio -> analítica -> métricas.

Modos (``settings.data_mode``):
- ``live``: solo fuentes reales (Radar de Trenes, Trenalia, avisos GTFS-RT de Renfe).
- ``sample``: solo el generador sintético determinista.
- ``auto``: intenta las fuentes reales y cae a ``sample`` si todas fallan o no aportan trenes.

Uso por línea de comandos::

    python -m ccf.data.ingest --once            # una ingesta y muestra el resumen JSON
    python -m ccf.data.ingest --mode sample     # bucle continuo (Ctrl+C para salir)
"""
from __future__ import annotations

import argparse
import json
import logging
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from ccf.analytics.anomalies import detect_alerts
from ccf.config import Settings, get_settings
from ccf.data.cleaning import clean_batch
from ccf.data.repository import Repository
from ccf.data.sources.base import SourceBatch
from ccf.data.sources.radardetrenes import RadarDeTrenesClient
from ccf.data.sources.renfe_gtfsrt import RenfeGtfsRtClient
from ccf.data.sources.sample import SampleSource
from ccf.data.sources.trenalia import TrenaliaClient
from ccf.domain.models import DelayRecord, Severity, TrainPosition
from ccf.observability.metrics import (
    INGEST_LATENCY,
    INGEST_RECORDS,
    INGEST_RUNS,
    NET_ALERTS,
    NET_AVG_DELAY,
    NET_DATA_AGE,
    NET_DELAYED,
    NET_INCIDENTS,
    NET_P90_DELAY,
    NET_TRAINS,
)

log = logging.getLogger(__name__)

VALID_MODES = ("live", "sample", "auto")


class Source(Protocol):
    name: str

    def fetch(self) -> SourceBatch: ...


def default_live_sources(settings: Settings) -> list[Source]:
    return [RadarDeTrenesClient(settings), TrenaliaClient(settings), RenfeGtfsRtClient(settings)]


def derive_delay_records(trains: Sequence[TrainPosition]) -> list[DelayRecord]:
    """Convierte cada posición con próxima estación en una observación de retraso.

    Las fuentes en vivo dan posiciones, no siempre pasos por estación; acumular estas
    observaciones ciclo a ciclo construye el histórico que necesita la analítica.
    """
    return [DelayRecord(
        train_id=t.train_id, train_number=t.train_number, service_type=t.service_type,
        station_name=t.next_station, delay_min=t.delay_min, observed_at=t.updated_at, source=t.source,
    ) for t in trains if t.next_station]


class IngestService:
    def __init__(self, repo: Repository, settings: Settings | None = None,
                 live_sources: Sequence[Source] | None = None, sample_source: Source | None = None) -> None:
        self.repo = repo
        self.settings = settings or get_settings()
        self.live_sources = list(live_sources) if live_sources is not None else \
            default_live_sources(self.settings)
        self.sample_source = sample_source or SampleSource(seed=self.settings.sample_seed)
        self._run_lock = threading.Lock()

    # ------------------------------------------------------------------ fuentes
    def _fetch(self, source: Source) -> tuple[SourceBatch | None, dict[str, Any]]:
        """Consulta una fuente midiendo latencia/resultado; nunca lanza excepciones."""
        start = time.perf_counter()
        try:
            batch = source.fetch()
        except Exception as exc:  # noqa: BLE001 - una fuente caída no debe tumbar la ingesta
            INGEST_RUNS.labels(source=source.name, outcome="error").inc()
            log.warning("Fuente %s no disponible: %s", source.name, exc)
            return None, {"ok": False, "error": str(exc)[:300]}
        finally:
            INGEST_LATENCY.labels(source=source.name).observe(time.perf_counter() - start)
        INGEST_RUNS.labels(source=source.name, outcome="ok").inc()
        return batch, {"ok": True, **batch.counts(), "warnings": batch.errors[:5]}

    def _collect(self, mode: str) -> tuple[list[SourceBatch], dict[str, Any], str]:
        batches: list[SourceBatch] = []
        report: dict[str, Any] = {}
        if mode in ("live", "auto"):
            for source in self.live_sources:
                batch, info = self._fetch(source)
                report[source.name] = info
                if batch is not None:
                    batches.append(batch)
        live_trains = sum(len(b.trains) for b in batches)
        if mode == "sample" or (mode == "auto" and live_trains == 0):
            if mode == "auto":
                log.info("Modo auto: sin trenes de fuentes reales, se usa el generador sintético")
            batch, info = self._fetch(self.sample_source)
            report[self.sample_source.name] = info
            return ([batch] if batch else []), report, "sample"
        return batches, report, "live"

    # ------------------------------------------------------------------ persistencia
    def _store(self, batch: SourceBatch, now: datetime) -> dict[str, int]:
        clean = clean_batch(batch, now)
        if batch.source != "sample":
            clean.delays.extend(derive_delay_records(clean.trains))
        self.repo.upsert_stations(clean.stations)
        counts = {
            "trains": self.repo.upsert_trains(clean.trains),
            "delays": self.repo.add_delays(clean.delays),
            "incidents": self.repo.upsert_incidents(clean.incidents),
        }
        for kind, n in counts.items():
            INGEST_RECORDS.labels(source=batch.source, kind=kind).inc(n)
        return counts

    def _analyze(self, now: datetime) -> list:
        alerts = detect_alerts(
            self.repo.get_trains(limit=100_000), self.repo.get_delays(since_minutes=180),
            self.repo.get_incidents(active_only=True), self.settings, now=now, stations=self.repo.stations(),
        )
        self.repo.replace_alerts(alerts)
        return alerts

    def _update_gauges(self) -> dict[str, Any]:
        snap = self.repo.get_snapshot()
        NET_TRAINS.set(snap.trains_running)
        NET_DELAYED.set(snap.trains_delayed)
        NET_AVG_DELAY.set(snap.avg_delay_min)
        NET_P90_DELAY.set(snap.p90_delay_min)
        NET_INCIDENTS.set(snap.active_incidents)
        NET_DATA_AGE.set(snap.data_age_s or 0.0)
        by_sev = self.repo.alert_counts_by_severity()
        for sev in Severity:
            NET_ALERTS.labels(severity=sev.value).set(by_sev.get(sev.value, 0))
        return snap.model_dump(mode="json")

    # ------------------------------------------------------------------ API pública
    def run_once(self, mode: str | None = None) -> dict[str, Any]:
        """Una ingesta completa. Devuelve un resumen serializable a JSON."""
        mode = (mode or self.settings.data_mode or "auto").lower()
        if mode not in VALID_MODES:
            raise ValueError(f"data_mode inválido: {mode!r} (use {', '.join(VALID_MODES)})")
        with self._run_lock:
            start = time.perf_counter()
            now = datetime.now(UTC)
            batches, report, used = self._collect(mode)
            totals = {"trains": 0, "delays": 0, "incidents": 0}
            for batch in batches:
                for kind, n in self._store(batch, now).items():
                    totals[kind] += n
            purged = self.repo.purge()
            alerts = self._analyze(now)
            snapshot = self._update_gauges()
            return {
                "requested_mode": mode,
                "data_mode": used,
                "sources": report,
                "stored": totals,
                "purged": purged,
                "alerts": len(alerts),
                "alerts_by_type": _count_by(a.type.value for a in alerts),
                "snapshot": snapshot,
                "duration_s": round(time.perf_counter() - start, 3),
                "finished_at": datetime.now(UTC).isoformat(),
            }

    def run_forever(self, stop_event: threading.Event) -> None:
        """Bucle de ingesta cada ``settings.ingest_interval_s`` hasta que se active ``stop_event``."""
        interval = max(1, int(self.settings.ingest_interval_s))
        while not stop_event.is_set():
            try:
                summary = self.run_once()
                log.info("Ingesta %s: %s trenes, %s alertas", summary["data_mode"],
                         summary["stored"]["trains"], summary["alerts"])
            except Exception:  # el hilo de fondo no debe morir
                log.exception("Error en el ciclo de ingesta")
            stop_event.wait(interval)


def _count_by(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


# --------------------------------------------------------------------------- CLI


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ccf.data.ingest", description="Ingesta de datos de red")
    parser.add_argument("--once", action="store_true", help="ejecuta una sola ingesta y muestra el resumen")
    parser.add_argument("--mode", choices=VALID_MODES, help="sobrescribe CCF_DATA_MODE")
    parser.add_argument("--db", help="ruta de la base de datos SQLite (por defecto CCF_DB_PATH)")
    parser.add_argument("--full", action="store_true", help="incluye el snapshot completo en la salida")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    settings = get_settings()
    updates: dict[str, Any] = {}
    if args.mode:
        updates["data_mode"] = args.mode
    if args.db:
        updates["db_path"] = args.db
    settings = settings.model_copy(update=updates) if updates else settings
    service = IngestService(Repository(settings.db_path, settings.delay_threshold_min), settings)

    if args.once:
        summary = service.run_once()
        if not args.full:
            summary["snapshot"].pop("by_service", None)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    stop = threading.Event()
    try:
        service.run_forever(stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
