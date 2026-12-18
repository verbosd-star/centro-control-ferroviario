"""Regresión con muestras REALES de las APIs (capturadas el 2026-12-18).

Si una API cambia de formato, estos tests lo detectan al refrescar los fixtures.
"""
import json
from pathlib import Path

from ccf.data.sources import radardetrenes, renfe_gtfsrt, trenalia
from ccf.domain.models import ServiceType, Severity

FIX = Path(__file__).parent / "fixtures"


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_radardetrenes_fleet_real():
    trains = radardetrenes.parse_trains(load("real_radardetrenes_fleet.json"))
    assert len(trains) == 3
    t = trains[0]
    assert t.train_number.isdigit() and t.train_id.startswith(t.train_number + "-")
    assert t.service_type != ServiceType.OTRO
    assert t.origin and t.destination and t.lat and t.lon


def test_trenalia_trains_real_merge_ids_with_radardetrenes():
    tr = trenalia.parse_trains(load("real_trenalia_trains.json"))
    assert len(tr) == 3 and all(t.destination and t.next_station for t in tr)
    rdt_ids = {t.train_id for t in radardetrenes.parse_trains(load("real_radardetrenes_fleet.json"))}
    # mismo esquema de id (número-fecha) en ambas fuentes
    assert all("-" in t.train_id for t in tr) and all("-" in i for i in rdt_ids)


def test_trenalia_incidents_real_use_svc_block():
    incs = trenalia.parse_incidents(load("real_trenalia_incidents.json"))
    assert incs and all(i.severity == Severity.HIGH for i in incs)
    assert all(i.affected_services for i in incs)


def test_renfe_gtfsrt_real():
    incs = renfe_gtfsrt.parse_feed(load("real_renfe_alerts.json"))
    assert len(incs) == 3 and all(i.description for i in incs)
