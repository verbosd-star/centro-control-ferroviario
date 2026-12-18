"""Tests de las funciones puras de la UI (colores, análisis IA y lectura de /metrics)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))

import helpers


@pytest.mark.parametrize(
    ("delay", "rgb"),
    [(0, [46, 160, 67]), (4.9, [46, 160, 67]), (5, [242, 201, 76]), (15, [242, 133, 0]),
     (29.9, [242, 133, 0]), (30, [214, 39, 40]), (120, [214, 39, 40]), (None, [46, 160, 67])],
)
def test_delay_band_colors(delay, rgb) -> None:
    assert helpers.delay_band(delay)[1] == rgb


def test_build_train_rows_skips_missing_coordinates() -> None:
    rows = helpers.build_train_rows([
        {"train_number": "1", "lat": 40.0, "lon": -3.0, "delay_min": 20, "origin": "A", "destination": "B"},
        {"train_number": "2", "lat": None, "lon": -3.0},
    ])
    assert len(rows) == 1
    assert rows[0]["color"] == [242, 133, 0]
    assert "Tren 1" in rows[0]["info"] and "A → B" in rows[0]["info"]


def test_format_age_and_badge() -> None:
    assert helpers.format_age(None) == "—"
    assert helpers.format_age(42) == "42 s"
    assert helpers.format_age(3725) == "1 h 2 min"
    assert helpers.severity_badge("critica") == ":red[**CRÍTICA**]"


def test_normalize_analysis_item_variants() -> None:
    item = helpers.normalize_analysis_item(
        {"alert_id": "a1", "explicacion": "texto", "acciones": [{"accion": "Avisar"}, "Regular"],
         "citations": [{"doc_id": "p1", "title": "Protocolo", "section": "3"}]}
    )
    assert item["explanation"] == "texto"
    assert item["actions"] == ["Avisar", "Regular"]
    assert helpers.citation_label(item["citations"][0]) == "Protocolo (p1) · §3"


def test_parse_metrics_and_latency_table() -> None:
    reg = CollectorRegistry()
    c = Counter("ccf_http_requests_total", "x", ["method", "path", "status"], registry=reg)
    h = Histogram("ccf_http_request_seconds", "x", ["method", "path"], registry=reg)
    c.labels("GET", "/api/trains", "200").inc(8)
    c.labels("GET", "/api/trains", "500").inc(2)
    for v in (0.01, 0.02, 0.03, 0.5):
        h.labels("GET", "/api/trains").observe(v)
    s = helpers.parse_metrics(generate_latest(reg).decode())
    assert helpers.total(s, "ccf_http_requests_total") == 10
    assert helpers.total(s, "ccf_http_requests_total", where={"status": lambda v: v.startswith("5")}) == 2
    rows = helpers.latency_table(s, "ccf_http_request_seconds", "path")
    assert rows[0]["path"] == "/api/trains" and rows[0]["peticiones"] == 4
    assert 0 < rows[0]["p50_ms"] <= rows[0]["p95_ms"]


def test_histogram_quantile() -> None:
    assert helpers.histogram_quantile(0.5, []) is None
    assert helpers.histogram_quantile(0.5, [(1.0, 10), (2.0, 20), (float("inf"), 20)]) == pytest.approx(1.0)
