"""Repositorio SQLite sobre una base temporal."""
from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ccf.data.repository import Repository, percentile
from ccf.domain.models import (
    Alert,
    AlertType,
    DelayRecord,
    Incident,
    ServiceType,
    Severity,
    Station,
    TrainPosition,
)


def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def train(tid: str, delay: float = 0.0, stype: ServiceType = ServiceType.AVE, source: str = "sample",
          age_min: float = 0.0) -> TrainPosition:
    return TrainPosition(train_id=f"{tid}-20261218", train_number=tid, service_type=stype, lat=40.0, lon=-3.0,
                         delay_min=delay, updated_at=now() - timedelta(minutes=age_min), source=source)


@pytest.fixture
def repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "db" / "ccf.sqlite3")


def test_schema_and_wal(repo: Repository, tmp_path: Path) -> None:
    assert (tmp_path / "db" / "ccf.sqlite3").exists()
    mode = repo._query("PRAGMA journal_mode")[0][0]
    assert mode == "wal"
    assert repo.debug_dump() == {"stations": 0, "trains": 0, "delays": 0, "incidents": 0, "alerts": 0}


def test_trains_upsert_filter_and_lookup(repo: Repository) -> None:
    repo.upsert_trains([train("03063", 12), train("08013", 1, ServiceType.AVANT), train("00521", 30,
                                                                                       ServiceType.ALVIA)])
    repo.upsert_trains([train("03063", 15)])                                   # actualización
    assert len(repo.get_trains()) == 3
    assert [t.train_number for t in repo.get_trains(min_delay=10)] == ["00521", "03063"]
    assert [t.train_number for t in repo.get_trains(service_type="avant")] == ["08013"]
    assert len(repo.get_trains(limit=1)) == 1
    assert repo.get_train("03063").delay_min == 15
    assert repo.get_train("03063-20261218").train_number == "03063"
    assert repo.get_train("521").train_number == "00521"                       # sin ceros a la izquierda
    assert repo.get_train("nope") is None
    assert repo.get_trains()[0].updated_at.tzinfo is not None


def test_old_position_does_not_overwrite_newer(repo: Repository) -> None:
    repo.upsert_trains([train("1", 10)])
    repo.upsert_trains([train("1", 2, age_min=5)])
    assert repo.get_train("1").delay_min == 10


def test_only_recent_trains_are_listed(repo: Repository) -> None:
    repo.upsert_trains([train("1"), train("2", age_min=45)])
    assert [t.train_number for t in repo.get_trains()] == ["1"]


def test_delays_filters(repo: Repository) -> None:
    t = now()
    recs = [DelayRecord(train_id="A-1", train_number="A", station_code="60000",
                        station_name="Madrid-Puerta de Atocha", scheduled=t - timedelta(minutes=m),
                        delay_min=m / 10, observed_at=t - timedelta(minutes=m), source="sample")
            for m in (10, 50, 400)]
    recs.append(DelayRecord(train_id="B-1", train_number="B", station_name="León", delay_min=3, observed_at=t,
                            source="sample"))
    repo.add_delays(recs)
    repo.add_delays(recs[:1])                                                  # idempotente
    assert len(repo.get_delays()) == 3                                         # el de 400 min queda fuera
    assert len(repo.get_delays(since_minutes=500)) == 4
    assert {r.train_id for r in repo.get_delays(train_id="A")} == {"A-1"}
    assert [r.train_number for r in repo.get_delays(station="leon")] == ["B"]
    assert len(repo.get_delays(station="60000")) == 2
    assert len(repo.get_delays(station="Atocha")) == 2


def test_incidents_active_filter(repo: Repository) -> None:
    t = now()
    repo.upsert_incidents([
        Incident(incident_id="a", title="Activa", source="sample"),
        Incident(incident_id="b", title="Inactiva", active=False, source="sample"),
        Incident(incident_id="c", title="Vencida", end=t - timedelta(minutes=1), source="sample"),
    ])
    assert [i.incident_id for i in repo.get_incidents()] == ["a"]
    assert {i.incident_id for i in repo.get_incidents(active_only=False)} == {"a", "b", "c"}


def test_alerts_replace_keeps_created_at(repo: Repository) -> None:
    first = now() - timedelta(minutes=10)
    a = Alert(alert_id="x", type=AlertType.ANOMALOUS_DELAY, severity=Severity.LOW, title="t", detail="d",
              created_at=first)
    b = a.model_copy(update={"alert_id": "y", "severity": Severity.HIGH})
    repo.replace_alerts([a, b])
    repo.replace_alerts([a.model_copy(update={"created_at": now()})])
    alerts = repo.get_alerts()
    assert [x.alert_id for x in alerts] == ["x"]
    assert alerts[0].created_at == first
    repo.replace_alerts([a, b])
    assert [x.alert_id for x in repo.get_alerts()] == ["y", "x"]               # por severidad
    assert repo.alert_counts_by_severity() == {"alta": 1, "baja": 1}


def test_stations(repo: Repository) -> None:
    repo.upsert_stations([Station(code="1", name="León", lat=42.6, lon=-5.58)])
    repo.upsert_stations([Station(code="1", name="León")])                    # no borra coordenadas
    assert repo.stations() == [Station(code="1", name="León", lat=42.6, lon=-5.58)]


def test_snapshot(repo: Repository) -> None:
    repo.upsert_trains([train(str(i), float(i)) for i in range(10)] + [train("x", 40, ServiceType.REGIONAL)])
    repo.upsert_incidents([Incident(incident_id="a", title="A", source="sample")])
    snap = repo.get_snapshot()
    assert snap.trains_running == 11 and snap.trains_delayed == 6               # 5..9 y 40
    assert snap.avg_delay_min == pytest.approx((45 + 40) / 11, abs=0.01)
    assert snap.p90_delay_min == pytest.approx(9.0)
    assert snap.active_incidents == 1 and snap.active_alerts == 0
    assert snap.by_service["REGIONAL"] == {"count": 1.0, "avg_delay": 40.0, "delayed": 1.0}
    assert snap.data_mode == "sample" and snap.data_age_s is not None and snap.data_age_s < 60


def test_snapshot_live_mode_and_empty(repo: Repository) -> None:
    empty = repo.get_snapshot()
    assert empty.trains_running == 0 and empty.data_age_s is None and empty.avg_delay_min == 0
    repo.upsert_trains([train("1", source="sample", age_min=1), train("2", source="radardetrenes")])
    assert repo.get_snapshot().data_mode == "live"


def test_purge_retention(repo: Repository) -> None:
    repo.upsert_trains([train("old", age_min=25 * 60), train("new")])
    repo.add_delays([DelayRecord(train_id="o", train_number="o", station_name="X", delay_min=1,
                                 observed_at=now() - timedelta(hours=30), source="sample")])
    purged = repo.purge()
    assert purged["trains"] == 1 and purged["delays"] == 1
    assert repo.debug_dump()["trains"] == 1


def test_thread_safety(repo: Repository) -> None:
    errors: list[Exception] = []

    def worker(n: int) -> None:
        try:
            for i in range(20):
                repo.upsert_trains([train(f"{n}-{i}", float(i))])
                repo.get_snapshot()
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - solo si falla
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors and repo.debug_dump()["trains"] == 120


def test_percentile() -> None:
    assert percentile([], 90) == 0
    assert percentile([1, 2, 3, 4, 5], 50) == 3
    assert percentile([0, 10], 90) == pytest.approx(9)
