"""Servicio de ingesta: modo sample, caída auto -> sample, modo live con HTTP simulado y CLI."""
from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from ccf.config import Settings
from ccf.data.ingest import IngestService, main
from ccf.data.repository import Repository
from ccf.data.sources.base import SourceBatch, SourceError
from ccf.domain.models import ServiceType, TrainPosition
from ccf.observability.metrics import INGEST_RUNS, NET_ALERTS, NET_TRAINS

FIXTURES = Path(__file__).parent / "fixtures"


def make_settings(tmp_path: Path, mode: str) -> Settings:
    return Settings(data_mode=mode, db_path=tmp_path / "ccf.sqlite3", ingest_interval_s=1, http_timeout_s=1,
                    radardetrenes_base_url="https://rdt.test/api/v1",
                    trenalia_base_url="https://trenalia.test/api/v1",
                    renfe_alerts_url="https://renfe.test/alerts.json")


class FailingSource:
    def __init__(self, name: str) -> None:
        self.name = name

    def fetch(self) -> SourceBatch:
        raise SourceError(f"{self.name}: caída simulada")


class EmptySource:
    name = "vacia"

    def fetch(self) -> SourceBatch:
        return SourceBatch(source=self.name)


class LiveSource:
    name = "radardetrenes"

    def fetch(self) -> SourceBatch:
        now = datetime.now(UTC)
        trains = [TrainPosition(train_id=f"{i}", train_number=f"{i}", service_type=ServiceType.AVE, lat=40.4,
                                lon=-3.7, next_station="León", delay_min=float(i), updated_at=now,
                                source=self.name) for i in range(5)]
        return SourceBatch(source=self.name, trains=trains)


def runs(source: str, outcome: str) -> float:
    return INGEST_RUNS.labels(source=source, outcome=outcome)._value.get()


def test_sample_mode(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "sample")
    repo = Repository(settings.db_path)
    before = runs("sample", "ok")
    service = IngestService(repo, settings, live_sources=[FailingSource("nunca")])
    summary = service.run_once()
    assert summary["data_mode"] == "sample" and "nunca" not in summary["sources"]
    assert summary["stored"]["trains"] > 20 and summary["alerts"] > 0
    assert summary["snapshot"]["data_mode"] == "sample"
    assert runs("sample", "ok") - before == 1
    assert NET_TRAINS._value.get() == summary["snapshot"]["trains_running"]
    total_alerts = sum(NET_ALERTS.labels(severity=s)._value.get() for s in ("info", "baja", "media", "alta",
                                                                             "critica"))
    assert total_alerts == summary["alerts"] == len(repo.get_alerts())
    json.dumps(summary)                                                      # serializable
    again = service.run_once()                                               # idempotente
    assert again["snapshot"]["trains_running"] == summary["snapshot"]["trains_running"]


def test_auto_falls_back_to_sample_when_all_sources_fail(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "auto")
    before = runs("rdt-falla", "error")
    service = IngestService(Repository(settings.db_path), settings,
                            live_sources=[FailingSource("rdt-falla"), EmptySource()])
    summary = service.run_once()
    assert summary["data_mode"] == "sample"
    assert summary["sources"]["rdt-falla"]["ok"] is False
    assert summary["sources"]["vacia"] == {"ok": True, "trains": 0, "delays": 0, "incidents": 0,
                                           "stations": 0, "warnings": []}
    assert summary["sources"]["sample"]["ok"] is True
    assert runs("rdt-falla", "error") - before == 1


def test_auto_uses_live_when_available(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "auto")
    repo = Repository(settings.db_path)
    summary = IngestService(repo, settings, live_sources=[LiveSource()]).run_once()
    assert summary["data_mode"] == "live" and "sample" not in summary["sources"]
    assert summary["snapshot"]["data_mode"] == "live" and summary["stored"]["trains"] == 5
    assert len(repo.get_delays(station="León")) == 5                         # observaciones derivadas


def test_live_mode_never_uses_sample(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "live")
    summary = IngestService(Repository(settings.db_path), settings,
                            live_sources=[FailingSource("x")]).run_once()
    assert summary["data_mode"] == "live" and summary["stored"]["trains"] == 0
    assert summary["alerts_by_type"] == {"datos_desactualizados": 1}


@respx.mock
def test_auto_with_real_clients_and_http_errors(tmp_path: Path) -> None:
    """Clientes reales con HTTP simulado: todos caen -> sample."""
    respx.route(host="rdt.test").mock(return_value=httpx.Response(503))
    respx.route(host="trenalia.test").mock(side_effect=httpx.ConnectError("bloqueado"))
    respx.route(host="renfe.test").mock(return_value=httpx.Response(200, json=json.loads(
        (FIXTURES / "renfe_alerts.json").read_text(encoding="utf-8"))))
    settings = make_settings(tmp_path, "auto")
    summary = IngestService(Repository(settings.db_path), settings).run_once()
    assert summary["data_mode"] == "sample"
    assert summary["sources"]["radardetrenes"]["ok"] is False
    assert summary["sources"]["trenalia"]["ok"] is False
    assert summary["sources"]["renfe"]["incidents"] == 2                      # respondió, pero sin trenes


@respx.mock
def test_live_mode_with_real_clients(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Reloj fijo poco después de los datos del fixture: si no, la purga de >24 h los borraría
    # al ejecutar el test días después y el resultado dependería de la fecha.
    import ccf.data.repository as repository_module
    monkeypatch.setattr(repository_module, "_now", lambda: datetime(2026, 12, 18, 10, 30, tzinfo=UTC))

    def load(name: str) -> object:
        return json.loads((FIXTURES / name).read_text(encoding="utf-8"))

    respx.get("https://rdt.test/api/v1/fleet").mock(return_value=httpx.Response(200, json=load(
        "radardetrenes_trains.json")))
    respx.route(host="rdt.test").mock(return_value=httpx.Response(404))
    respx.route(host="trenalia.test").mock(return_value=httpx.Response(500))
    respx.get("https://renfe.test/alerts.json").mock(return_value=httpx.Response(200, json=load(
        "renfe_alerts.json")))
    settings = make_settings(tmp_path, "live")
    repo = Repository(settings.db_path)
    summary = IngestService(repo, settings).run_once()
    assert summary["data_mode"] == "live"
    # Los 5 trenes válidos del fixture (2026-12-18 ~09:00-10:15) se guardan.
    assert summary["stored"]["trains"] == 5 and summary["stored"]["incidents"] == 2
    assert repo.get_train("03063") is not None


def test_invalid_mode(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "sample")
    with pytest.raises(ValueError):
        IngestService(Repository(settings.db_path), settings).run_once(mode="otro")


def test_run_forever_stops(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, "sample")
    repo = Repository(settings.db_path)
    stop = threading.Event()
    thread = threading.Thread(target=IngestService(repo, settings).run_forever, args=(stop,))
    thread.start()
    stop.set()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert repo.debug_dump()["trains"] > 0


def test_cli_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--once", "--mode", "sample", "--db", str(tmp_path / "cli.sqlite3")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data_mode"] == "sample" and out["stored"]["trains"] > 0
