"""Reglas de limpieza y normalización."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ccf.data import cleaning
from ccf.data.sources.base import SourceBatch
from ccf.domain.models import DelayRecord, Incident, ServiceType, Station, TrainPosition
from ccf.observability.metrics import INGEST_DROPPED

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def train(**kw: object) -> TrainPosition:
    base: dict[str, object] = {"train_id": "1-x", "train_number": "1", "lat": 40.4, "lon": -3.7,
                               "delay_min": 3.0, "updated_at": NOW, "source": "test"}
    base.update(kw)
    return TrainPosition(**base)  # type: ignore[arg-type]


def dropped(reason: str, source: str = "test") -> float:
    return INGEST_DROPPED.labels(source=source, reason=reason)._value.get()


@pytest.mark.parametrize(("raw", "expected"), [
    ("AVE", ServiceType.AVE), ("ave-tgv", ServiceType.AVE), ("Alta Velocidad", ServiceType.AVE),
    ("Avlo", ServiceType.AVLO), ("AV City", ServiceType.AVANT), ("ALVIA", ServiceType.ALVIA),
    ("Euromed", ServiceType.EUROMED), ("IC", ServiceType.INTERCITY), ("MD", ServiceType.MEDIA_DISTANCIA),
    ("Media Distancia", ServiceType.MEDIA_DISTANCIA), ("Regional Exprés", ServiceType.REGIONAL),
    ("Cercanías", ServiceType.CERCANIAS), ("C-3a", ServiceType.CERCANIAS), ("R2N", ServiceType.CERCANIAS),
    ("Rodalies", ServiceType.CERCANIAS), ("ouigo", ServiceType.AVE), ("Trenhotel", ServiceType.OTRO),
    (None, ServiceType.OTRO), ("", ServiceType.OTRO),
])
def test_normalize_service_type(raw: object, expected: ServiceType) -> None:
    assert cleaning.normalize_service_type(raw) == expected


def test_normalize_station_name() -> None:
    assert cleaning.normalize_station_name("MADRID PTA. ATOCHA") == "Madrid-Puerta de Atocha"
    assert cleaning.normalize_station_name("  madrid -  chamartin ") == "Madrid-Chamartín"
    assert cleaning.normalize_station_name("SANTIAGO DE COMPOSTELA") == "Santiago de Compostela"
    assert cleaning.normalize_station_name("Zaragoza-Delicias") == "Zaragoza-Delicias"
    assert cleaning.normalize_station_name("   ") is None


def test_category_and_severity() -> None:
    assert cleaning.normalize_category("Avería de catenaria") == "infraestructura"
    assert cleaning.normalize_category(None, "Aviso a los viajeros") == "aviso"
    assert cleaning.normalize_category("WEATHER") == "meteorologia"
    assert cleaning.normalize_category("Obras programadas") == "obras"
    assert cleaning.normalize_category("xyz") == "otra"
    assert cleaning.normalize_severity("Alta").value == "alta"
    assert cleaning.normalize_severity(5).value == "critica"


def test_coords_validation_and_swap() -> None:
    assert cleaning.fix_coords(40.4, -3.7) == (40.4, -3.7, True)
    assert cleaning.fix_coords(-3.7, 40.4) == (40.4, -3.7, True)          # intercambiadas
    assert cleaning.fix_coords(28.1, -15.4) == (28.1, -15.4, True)        # Canarias
    assert cleaning.fix_coords(39.6, 2.65) == (39.6, 2.65, True)          # Baleares
    assert cleaning.fix_coords(48.85, 2.35) == (None, None, False)        # París
    assert cleaning.fix_coords(None, None) == (None, None, True)


def test_clean_trains_drops_and_normalizes() -> None:
    before_range = dropped("delay_out_of_range")
    before_dup = dropped("duplicate")
    before_coords = dropped("coords_out_of_range")
    naive = datetime(2026, 12, 18, 10, 30)  # noqa: DTZ001 - ingenua a propósito: Madrid -> 09:30 UTC
    trains = [
        train(train_id="A", train_number="A", updated_at=naive, origin="MADRID CHAMARTIN"),
        train(train_id="B", train_number="B", delay_min=700),
        train(train_id="C", train_number="C", delay_min=-45),
        train(train_id="D", train_number="D", lat=48.85, lon=2.35),
        train(train_id="E", train_number="E", updated_at=NOW - timedelta(minutes=5)),
        train(train_id="E", train_number="E", updated_at=NOW, delay_min=9),
        train(train_id="F", train_number="F", updated_at=NOW + timedelta(hours=3)),
    ]
    out = {t.train_id: t for t in cleaning.clean_trains(trains, "test", NOW)}
    assert set(out) == {"A", "D", "E"}
    assert out["A"].updated_at == datetime(2026, 12, 18, 9, 30, tzinfo=UTC)
    assert out["A"].updated_at.tzinfo is not None
    assert out["A"].origin == "Madrid-Chamartín"
    assert out["D"].lat is None and out["D"].lon is None                  # posición anulada, tren conservado
    assert out["E"].delay_min == 9                                        # gana el más reciente
    assert dropped("delay_out_of_range") - before_range == 2
    assert dropped("duplicate") - before_dup == 1
    assert dropped("coords_out_of_range") - before_coords == 1


def test_clean_delays_and_dedupe() -> None:
    rec = DelayRecord(train_id="T", train_number="T", station_name="LEON", scheduled=NOW, delay_min=4,
                      observed_at=NOW, source="test")
    later = rec.model_copy(update={"delay_min": 6, "observed_at": NOW + timedelta(minutes=1)})
    bad = rec.model_copy(update={"delay_min": 601})
    nostation = rec.model_copy(update={"station_name": None})
    out = cleaning.clean_delays([rec, later, bad, nostation], "test", NOW + timedelta(minutes=5))
    assert len(out) == 1 and out[0].delay_min == 6 and out[0].station_name == "León"


def test_clean_batch_incidents_and_stations() -> None:
    inc = Incident(incident_id=" X ", title="  Avería   en vía ", stations=["CORDOBA"],
                   affected_services=["2", "2", " "], source="test")
    batch = SourceBatch(source="test", incidents=[inc, inc.model_copy(update={"title": ""})],
                        stations=[Station(code="1", name="LEON", lat=-5.57, lon=42.6),
                                  Station(code="", name="x")])
    out = cleaning.clean_batch(batch, NOW)
    assert len(out.incidents) == 1
    assert out.incidents[0].incident_id == "X" and out.incidents[0].title == "Avería en vía"
    assert out.incidents[0].stations == ["Córdoba"] and out.incidents[0].affected_services == ["2"]
    assert out.stations == [Station(code="1", name="León", lat=42.6, lon=-5.57)]
