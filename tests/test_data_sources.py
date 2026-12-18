"""Parsers y clientes HTTP de las fuentes (HTTP simulado con respx, fixtures en tests/fixtures)."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from ccf.config import Settings
from ccf.data.sources import _parse, radardetrenes, renfe_gtfsrt, trenalia
from ccf.data.sources.base import SourceError
from ccf.domain.models import ServiceType, Severity

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 18, 9, 30, tzinfo=UTC)


def load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(db_path=tmp_path / "t.sqlite3", http_timeout_s=2.0, user_agent="ccf-tests/1.0",
                    radardetrenes_base_url="https://rdt.test/api/v1",
                    trenalia_base_url="https://trenalia.test/api/v1",
                    renfe_alerts_url="https://renfe.test/alerts.json")


# --------------------------------------------------------------------------- utilidades de parseo


def test_parse_helpers_tolerate_mixed_types() -> None:
    assert _parse.to_float("+12 min") == 12.0
    assert _parse.to_float("3,5") == 3.5
    assert _parse.to_float(True) is None
    assert _parse.to_list("a, b;c") == ["a", "b", "c"]
    assert _parse.pick({"a": {"b": 0}}, "x", "a.b") == 0
    assert _parse.extract_list({"data": {"trains": [{"x": 1}, 5]}}, "trains") == [{"x": 1}]


def test_parse_dt_variants() -> None:
    assert _parse.parse_dt("2026-12-18T10:00:00Z") == datetime(2026, 12, 18, 10, tzinfo=UTC)
    assert _parse.parse_dt(1766050000) == _parse.parse_dt(1766050000000)
    naive = _parse.parse_dt("2026-07-01T10:00:00")          # verano: Madrid = UTC+2
    assert naive == datetime(2026, 7, 1, 8, tzinfo=UTC)
    hhmm = _parse.parse_dt("10:45", ref=NOW)                  # invierno: UTC+1
    assert hhmm == datetime(2026, 12, 18, 9, 45, tzinfo=UTC)
    assert _parse.parse_dt("no es una fecha") is None


# --------------------------------------------------------------------------- Radar de Trenes


def test_radardetrenes_parse_trains_alternative_keys() -> None:
    trains = radardetrenes.parse_trains(load("radardetrenes_trains.json"), NOW)
    assert len(trains) == 5                                   # el último no tiene número ni id
    by_num = {t.train_number: t for t in trains}
    ave = by_num["03063"]
    assert ave.service_type == ServiceType.AVE and ave.delay_min == 7
    assert ave.updated_at == datetime(2026, 12, 18, 9, 15, tzinfo=UTC)
    nested = by_num["02140"]
    assert (nested.lat, nested.lon) == (38.9, -3.95)
    assert nested.delay_min == 21 and nested.next_station == "CIUDAD REAL"
    assert nested.train_id == "02140-20261218"
    geo = by_num["18305"]
    assert geo.service_type == ServiceType.MEDIA_DISTANCIA and (geo.lat, geo.lon) == (41.8, -0.95)
    assert geo.delay_min == 12
    assert all(t.source == "radardetrenes" for t in trains)


def test_radardetrenes_parse_board_computes_delay() -> None:
    station, records = radardetrenes.parse_board(load("radardetrenes_board.json"), "60000", NOW)
    assert station is not None and station.code == "60000"
    by_num = {r.train_number: r for r in records}
    assert set(by_num) == {"02140", "08013", "03072"}
    assert by_num["02140"].delay_min == pytest.approx(21.0)
    assert by_num["08013"].delay_min == 2
    assert by_num["03072"].station_code == "60000"


def test_radardetrenes_parse_punctuality() -> None:
    out = radardetrenes.parse_punctuality(load("radardetrenes_punctuality.json"))
    assert out["AVE"]["on_time_pct"] == 91.2
    assert out["MEDIA_DISTANCIA"]["on_time_pct"] == 85.5
    dict_form = radardetrenes.parse_punctuality({"AVE": {"punctuality": 90}})
    assert dict_form == {"AVE": {"on_time_pct": 90.0}}


@respx.mock
def test_radardetrenes_client_fetch_with_partial_failures(settings: Settings) -> None:
    base = "https://rdt.test/api/v1"
    route = respx.get(f"{base}/fleet").mock(
        return_value=httpx.Response(200, json=load("radardetrenes_trains.json")))
    respx.get(f"{base}/stations/60000/board-renfe").mock(
        return_value=httpx.Response(200, json=load("radardetrenes_board.json")))
    respx.get(f"{base}/stations/71801/board-renfe").mock(return_value=httpx.Response(500))
    respx.get(f"{base}/stats/punctuality").mock(
        return_value=httpx.Response(200, json=load("radardetrenes_punctuality.json")))
    client = radardetrenes.RadarDeTrenesClient(settings, board_stations=("60000", "71801"))
    batch = client.fetch()
    assert len(batch.trains) == 5 and len(batch.delays) == 3
    assert batch.meta["punctuality"]["AVE"]["avg_delay"] == 3.4
    assert len(batch.errors) == 1 and "HTTP 500" in batch.errors[0]
    request = route.calls.last.request
    assert request.headers["User-Agent"] == "ccf-tests/1.0"


@respx.mock
def test_radardetrenes_client_raises_when_trains_endpoint_fails(settings: Settings) -> None:
    respx.get("https://rdt.test/api/v1/fleet").mock(side_effect=httpx.ConnectTimeout("timeout"))
    with pytest.raises(SourceError):
        radardetrenes.RadarDeTrenesClient(settings, board_stations=()).fetch()


@respx.mock
def test_non_json_response_is_source_error(settings: Settings) -> None:
    respx.get("https://rdt.test/api/v1/fleet").mock(return_value=httpx.Response(200, text="<html>"))
    with pytest.raises(SourceError, match="no JSON"):
        radardetrenes.RadarDeTrenesClient(settings, board_stations=()).fetch()


# --------------------------------------------------------------------------- Trenalia


def test_trenalia_parse_trains_renfe_keys() -> None:
    trains = trenalia.parse_trains(load("trenalia_trains.json"), NOW)
    by_num = {t.train_number: t for t in trains}
    alvia = by_num["04321"]
    assert alvia.service_type == ServiceType.ALVIA and alvia.delay_min == 12
    assert alvia.next_station == "LEÓN" and alvia.origin == "MADRID CHAMARTIN"
    assert alvia.updated_at == datetime.fromtimestamp(1766050000, UTC)
    assert by_num["01141"].service_type == ServiceType.EUROMED
    assert by_num["17055"].service_type == ServiceType.REGIONAL


def test_trenalia_parse_incidents() -> None:
    incidents = trenalia.parse_incidents(load("trenalia_incidents.json"), NOW)
    assert len(incidents) == 2
    cat, snow = incidents
    assert cat.category == "infraestructura" and cat.severity == Severity.HIGH and cat.active
    assert cat.stations == ["Córdoba", "Puertollano"] and len(cat.affected_services) == 3
    assert snow.category == "meteorologia" and snow.severity == Severity.MEDIUM
    assert snow.active is False                               # fin en el pasado


def test_trenalia_discover_paths_from_openapi() -> None:
    paths = trenalia.discover_paths(load("trenalia_openapi.json"), "https://trenalia.test/api/v1")
    assert paths == {"trains": "/trains/realtime", "incidents": "/avisos", "stations": "/stations"}
    assert trenalia.discover_paths({"nope": 1}, "https://x/api/v1") == trenalia.DEFAULT_PATHS


@respx.mock
def test_trenalia_client_uses_discovered_paths(settings: Settings) -> None:
    base = "https://trenalia.test/api/v1"
    respx.get(f"{base}/openapi.json").mock(
        return_value=httpx.Response(200, json=load("trenalia_openapi.json")))
    respx.get(f"{base}/trains/realtime").mock(
        return_value=httpx.Response(200, json=load("trenalia_trains.json")))
    respx.get(f"{base}/avisos").mock(
        return_value=httpx.Response(200, json=load("trenalia_incidents.json")))
    respx.get(f"{base}/stations").mock(return_value=httpx.Response(404))
    batch = trenalia.TrenaliaClient(settings).fetch()
    assert len(batch.trains) == 3 and len(batch.incidents) == 2
    assert batch.errors and "404" in batch.errors[0]


# --------------------------------------------------------------------------- Renfe GTFS-RT


def test_gtfsrt_parse_feed_standard_structure() -> None:
    incidents = renfe_gtfsrt.parse_feed(load("renfe_alerts.json"), NOW)
    assert [i.incident_id for i in incidents] == ["AVISO_C1_001", "AVISO_OLD"]
    c1, old = incidents
    assert c1.title == "Retrasos en la línea C1"                # prioriza la traducción "es"
    assert c1.category == "infraestructura" and c1.severity == Severity.MEDIUM
    assert c1.stations == ["18000"] and c1.affected_services == ["10T0001C1", "1234X"]
    assert c1.active and c1.start == datetime.fromtimestamp(1766040000, UTC)
    assert old.category == "meteorologia" and old.severity == Severity.HIGH
    assert old.active is False and old.line == "10T0003C3"


def test_gtfsrt_without_active_period_is_active() -> None:
    feed = {"entity": [{"id": "X", "alert": {"headerText": "Aviso general", "effect": "NO_EFFECT"}}]}
    (inc,) = renfe_gtfsrt.parse_feed(feed, NOW)
    assert inc.active and inc.severity == Severity.INFO and inc.category == "aviso"


@respx.mock
def test_gtfsrt_client_fetch(settings: Settings) -> None:
    respx.get("https://renfe.test/alerts.json").mock(
        return_value=httpx.Response(200, json=load("renfe_alerts.json")))
    batch = renfe_gtfsrt.RenfeGtfsRtClient(settings).fetch()
    assert batch.source == "renfe" and len(batch.incidents) == 2 and not batch.trains
