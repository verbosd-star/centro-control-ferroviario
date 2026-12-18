"""Reglas de detección de alertas: casos que deben y que no deben disparar."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ccf.analytics import anomalies
from ccf.analytics.anomalies import detect_alerts
from ccf.config import Settings
from ccf.domain.models import AlertType, DelayRecord, Incident, ServiceType, Severity, Station, TrainPosition

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


@pytest.fixture
def settings() -> Settings:
    return Settings(delay_threshold_min=5, anomaly_zscore=2.5, anomaly_min_delay_min=15, multi_service_min=3,
                    stale_data_s=600)


def train(num: str, delay: float, stype: ServiceType = ServiceType.AVE, **kw: object) -> TrainPosition:
    base: dict[str, object] = {"train_id": f"{num}-d", "train_number": num, "service_type": stype,
                               "delay_min": delay, "lat": 40.0, "lon": -3.0, "updated_at": NOW,
                               "source": "sample"}
    base.update(kw)
    return TrainPosition(**base)  # type: ignore[arg-type]


def rec(num: str, station: str, delay: float, minutes_ago: float,
        stype: ServiceType = ServiceType.AVE) -> DelayRecord:
    return DelayRecord(train_id=f"{num}-d", train_number=num, service_type=stype, station_name=station,
                       delay_min=delay, observed_at=NOW - timedelta(minutes=minutes_ago), source="sample")


def fleet(n: int = 20) -> list[TrainPosition]:
    """Flota normal: retrasos pequeños y variados."""
    return [train(f"N{i}", float(i % 5)) for i in range(n)]


def types(alerts: list) -> list[AlertType]:
    return [a.type for a in alerts]


# --------------------------------------------------------------------------- retraso anómalo


def test_anomalous_delay_fires_for_outlier(settings: Settings) -> None:
    alerts = detect_alerts(fleet() + [train("X", 48)], [], [], settings, now=NOW)
    (alert,) = [a for a in alerts if a.type == AlertType.ANOMALOUS_DELAY]
    assert alert.train_ids == ["X-d"] and alert.severity == Severity.HIGH
    assert alert.metrics["zscore"] > 2.5 and alert.metrics["median_min"] == pytest.approx(2.0)


def test_anomalous_delay_not_fired_below_min_minutes(settings: Settings) -> None:
    alerts = detect_alerts(fleet() + [train("X", 12)], [], [], settings, now=NOW)
    assert AlertType.ANOMALOUS_DELAY not in types(alerts)


def test_anomalous_delay_not_fired_when_whole_service_is_late(settings: Settings) -> None:
    late = [train(f"L{i}", 30 + i) for i in range(12)]
    alerts = detect_alerts(late, [], [], settings, now=NOW)
    assert AlertType.ANOMALOUS_DELAY not in types(alerts)


def test_anomalous_delay_uses_per_service_population(settings: Settings) -> None:
    # 20 min es normal para los regionales de este escenario, pero no para el AVE.
    regionals = [train(f"R{i}", 18 + i % 4, ServiceType.REGIONAL) for i in range(12)]
    alerts = detect_alerts(fleet() + regionals + [train("A", 20)], [], [], settings, now=NOW)
    ids = [a.train_ids[0] for a in alerts if a.type == AlertType.ANOMALOUS_DELAY]
    assert ids == ["A-d"]


def test_anomalous_delay_small_population_needs_double_threshold(settings: Settings) -> None:
    assert AlertType.ANOMALOUS_DELAY not in types(detect_alerts([train("A", 20)], [], [], settings, now=NOW))
    alerts = detect_alerts([train("A", 35)], [], [], settings, now=NOW)
    assert AlertType.ANOMALOUS_DELAY in types(alerts)


def test_severity_graduated() -> None:
    assert anomalies._delay_severity(16, 3) == Severity.LOW
    assert anomalies._delay_severity(30, 3) == Severity.MEDIUM
    assert anomalies._delay_severity(30, 9) == Severity.HIGH
    assert anomalies._delay_severity(120, 3) == Severity.CRITICAL


# --------------------------------------------------------------------------- propagación


def test_propagation_fires_for_growing_delay(settings: Settings) -> None:
    delays = [rec("P", "Madrid", 2, 70), rec("P", "Ciudad Real", 8, 40), rec("P", "Córdoba", 19, 10)]
    alerts = [a for a in detect_alerts(fleet(), delays, [], settings, now=NOW)
              if a.type == AlertType.DELAY_PROPAGATION]
    assert len(alerts) == 1
    assert alerts[0].stations == ["Madrid", "Ciudad Real", "Córdoba"]
    assert alerts[0].metrics["growth_min"] == 17 and alerts[0].severity == Severity.MEDIUM


@pytest.mark.parametrize("values", [(2, 15, 9), (2, 5, 8), (20, 20, 20)])
def test_propagation_not_fired(settings: Settings, values: tuple[float, float, float]) -> None:
    delays = [rec("P", s, v, m) for s, v, m in zip(("A", "B", "C"), values, (70, 40, 10), strict=True)]
    assert AlertType.DELAY_PROPAGATION not in types(detect_alerts(fleet(), delays, [], settings, now=NOW))


def test_propagation_ignores_old_journeys(settings: Settings) -> None:
    delays = [rec("P", "A", 2, 200), rec("P", "B", 10, 170), rec("P", "C", 25, 130)]
    assert AlertType.DELAY_PROPAGATION not in types(detect_alerts(fleet(), delays, [], settings, now=NOW))


# --------------------------------------------------------------------------- congestión de estación


def test_station_congestion(settings: Settings) -> None:
    delays = [rec(f"T{i}", "Zaragoza-Delicias", 12 + i, 5 + i) for i in range(4)]
    delays.append(rec("OK", "Zaragoza-Delicias", 0, 3))
    alerts = [a for a in detect_alerts(fleet(), delays, [], settings, now=NOW)
              if a.type == AlertType.STATION_CONGESTION]
    assert len(alerts) == 1 and alerts[0].stations == ["Zaragoza-Delicias"]
    assert alerts[0].metrics["delayed_trains"] == 4


def test_station_congestion_not_fired_outside_window_or_low_ratio(settings: Settings) -> None:
    old = [rec(f"T{i}", "León", 20, 45) for i in range(4)]
    busy = [rec(f"D{i}", "Atocha", 10, 5) for i in range(3)]
    busy += [rec(f"O{i}", "Atocha", 0, 5) for i in range(7)]
    alerts = detect_alerts(fleet(), old + busy, [], settings, now=NOW)
    assert AlertType.STATION_CONGESTION not in types(alerts)


# --------------------------------------------------------------------------- incidencia multiservicio


def incident(**kw: object) -> Incident:
    base: dict[str, object] = {"incident_id": "INC1", "title": "Avería de catenaria",
                               "category": "infraestructura", "severity": Severity.MEDIUM,
                               "stations": ["Ciudad Real"], "source": "sample"}
    base.update(kw)
    return Incident(**base)  # type: ignore[arg-type]


def test_multi_service_by_declared_services(settings: Settings) -> None:
    inc = incident(affected_services=["1", "2", "3"])
    alerts = [a for a in detect_alerts(fleet(), [], [inc], settings, now=NOW)
              if a.type == AlertType.MULTI_SERVICE_INCIDENT]
    assert len(alerts) == 1 and alerts[0].incident_id == "INC1"
    assert alerts[0].severity == Severity.MEDIUM


def test_multi_service_by_nearby_delayed_trains(settings: Settings) -> None:
    near = [train(f"C{i}", 20 + i, lat=38.98 + i * 0.01, lon=-3.92) for i in range(3)]
    far = [train("F", 25, lat=41.6, lon=-0.9)]
    stations = [Station(code="37200", name="Ciudad Real", lat=38.9861, lon=-3.9180)]
    alerts = detect_alerts(fleet() + near + far, [], [incident()], settings, now=NOW, stations=stations)
    multi = [a for a in alerts if a.type == AlertType.MULTI_SERVICE_INCIDENT]
    assert len(multi) == 1
    assert set(multi[0].train_ids) == {"C0-d", "C1-d", "C2-d"}
    # Los retrasos de la zona quedan explicados por la incidencia: no se duplican como anómalos.
    anomalous = {a.train_ids[0] for a in alerts if a.type == AlertType.ANOMALOUS_DELAY}
    assert anomalous == {"F-d"}


def test_multi_service_by_delay_records_at_station(settings: Settings) -> None:
    delays = [rec(f"R{i}", "Ciudad Real", 9, 20) for i in range(3)]
    alerts = detect_alerts(fleet(), delays, [incident()], settings, now=NOW)
    assert AlertType.MULTI_SERVICE_INCIDENT in types(alerts)


def test_multi_service_not_fired(settings: Settings) -> None:
    few = incident(affected_services=["1", "2"])
    inactive = incident(incident_id="I2", affected_services=["1", "2", "3"], active=False)
    ended = incident(incident_id="I3", affected_services=["1", "2", "3"], end=NOW - timedelta(minutes=5))
    alerts = detect_alerts(fleet(), [], [few, inactive, ended], settings, now=NOW)
    assert AlertType.MULTI_SERVICE_INCIDENT not in types(alerts)


def test_multi_service_severity_escalates(settings: Settings) -> None:
    inc = incident(severity=Severity.HIGH, affected_services=[str(i) for i in range(16)])
    (alert,) = [a for a in detect_alerts(fleet(), [], [inc], settings, now=NOW)
                if a.type == AlertType.MULTI_SERVICE_INCIDENT]
    assert alert.severity == Severity.CRITICAL


# --------------------------------------------------------------------------- datos desactualizados


def test_stale_data(settings: Settings) -> None:
    old = [train("A", 1, updated_at=NOW - timedelta(minutes=15))]
    (alert,) = [a for a in detect_alerts(old, [], [], settings, now=NOW) if a.type == AlertType.DATA_STALE]
    assert alert.severity == Severity.MEDIUM and alert.metrics["data_age_s"] == 900
    very_old = [train("A", 1, updated_at=NOW - timedelta(hours=1))]
    (alert2,) = detect_alerts(very_old, [], [], settings, now=NOW)
    assert alert2.severity == Severity.HIGH and alert2.alert_id == alert.alert_id


def test_fresh_data_no_stale_alert_and_empty_network(settings: Settings) -> None:
    assert detect_alerts(fleet(), [], [], settings, now=NOW) == []
    (empty,) = detect_alerts([], [], [], settings, now=NOW)
    assert empty.type == AlertType.DATA_STALE


# --------------------------------------------------------------------------- propiedades generales


def test_alert_ids_are_stable_between_runs(settings: Settings) -> None:
    trains = fleet() + [train("X", 48)]
    delays = [rec("P", "A", 2, 70), rec("P", "B", 8, 40), rec("P", "C", 19, 10)]
    first = detect_alerts(trains, delays, [], settings, now=NOW)
    later = detect_alerts([t.model_copy(update={"delay_min": t.delay_min + 1}) for t in trains], delays, [],
                          settings, now=NOW + timedelta(minutes=1))
    assert [a.alert_id for a in first] == [a.alert_id for a in later]
    stale = AlertType.DATA_STALE
    assert anomalies.alert_id(stale, "a", "b") == anomalies.alert_id(stale, "b", "a")


def test_alerts_sorted_by_severity(settings: Settings) -> None:
    alerts = detect_alerts(fleet() + [train("X", 120), train("Y", 18)], [], [], settings, now=NOW)
    order = [anomalies._SEV_ORDER.index(a.severity) for a in alerts]
    assert order == sorted(order, reverse=True)
