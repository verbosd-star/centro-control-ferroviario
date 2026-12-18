"""Tests unitarios de piezas de la API: limitador, caché, logging JSON y ciclo de vida."""
from __future__ import annotations

import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from ccf.api import deps
from ccf.api.logging_setup import JsonFormatter


def test_rate_limiter_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(deps.time, "monotonic", lambda: now[0])
    rl = deps.RateLimiter(2, window_s=60)
    assert rl.check("a")[0] and rl.check("a")[0]
    allowed, retry = rl.check("a")
    assert not allowed and 0 < retry <= 60
    assert rl.check("b")[0]  # otra IP no se ve afectada
    now[0] += 61
    assert rl.check("a")[0]
    rl.reset()
    assert rl.check("a")[0] and rl.check("a")[0]


def test_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(deps.time, "monotonic", lambda: now[0])
    cache = deps.TTLCache(60)
    assert cache.get() is None
    cache.set({"x": 1})
    now[0] = 30
    assert cache.get() == ({"x": 1}, 30)
    now[0] = 61
    assert cache.get() is None


def test_json_formatter_includes_extra_fields() -> None:
    record = logging.makeLogRecord({"name": "ccf.api", "levelname": "INFO", "msg": "petición",
                                    "path": "/api/trains", "status": 200})
    data = json.loads(JsonFormatter().format(record))
    assert data["msg"] == "petición" and data["path"] == "/api/trains" and data["status"] == 200


def test_lifespan_starts_and_stops_background_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Con la ingesta activada, el arranque hace run_once y lanza run_forever en un hilo que para limpio."""
    from ccf.api.main import app

    started = threading.Event()
    stopped = threading.Event()

    class Ingest:
        runs = 0

        def run_once(self):
            Ingest.runs += 1
            return {}

        def run_forever(self, stop_event: threading.Event) -> None:
            started.set()
            stop_event.wait()
            stopped.set()

    ingest = Ingest()
    monkeypatch.setenv("CCF_DISABLE_BACKGROUND_INGEST", "0")
    monkeypatch.setattr(deps, "get_repo", lambda: object())
    monkeypatch.setattr(deps, "get_ingest", lambda: ingest)
    with TestClient(app) as c:
        assert started.wait(2)
        assert c.get("/health").json()["background_ingest"] is True
    assert stopped.wait(2)
    assert Ingest.runs == 1


def test_lifespan_survives_missing_data_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    from ccf.api.main import app

    def fail():
        raise RuntimeError("sin capa de datos")

    monkeypatch.setenv("CCF_DISABLE_BACKGROUND_INGEST", "0")
    monkeypatch.setattr(deps, "get_repo", fail)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
