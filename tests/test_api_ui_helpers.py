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


# --------------------------------------------------------------------------- listas largas (alertas e incidencias)
ALERTS = [
    {"alert_id": "a", "severity": "media", "type": "congestion_estacion", "title": "Congestión en Atocha",
     "detail": "9 de 13 trenes", "stations": ["Madrid-Puerta de Atocha"], "created_at": "2026-12-18T10:00:00Z"},
    {"alert_id": "b", "severity": "critica", "type": "retraso_anomalo", "title": "Retraso anómalo en AVE 03140",
     "detail": "158 min", "created_at": "2026-12-18T09:00:00Z"},
    {"alert_id": "c", "severity": "alta", "type": "retraso_anomalo", "title": "Retraso anómalo en ALVIA 04143",
     "detail": "98 min", "created_at": "2026-12-18T09:30:00Z"},
    {"alert_id": "d", "severity": "alta", "type": "congestion_estacion", "title": "Congestión en Sants",
     "detail": "4 de 5", "created_at": "2026-12-18T11:00:00Z"},
]


def test_sort_by_severity_then_most_recent() -> None:
    assert [a["alert_id"] for a in helpers.sort_by_severity(ALERTS)] == ["b", "d", "c", "a"]


def test_count_by_severity_includes_zeros_in_order() -> None:
    counts = helpers.count_by_severity(ALERTS)
    assert list(counts) == helpers.SEVERITY_ORDER
    assert counts == {"critica": 1, "alta": 2, "media": 1, "baja": 0, "info": 0}


def test_filter_items_by_severity_type_and_text() -> None:
    ids = lambda items: {i["alert_id"] for i in items}
    assert ids(helpers.filter_items(ALERTS)) == {"a", "b", "c", "d"}
    assert ids(helpers.filter_items(ALERTS, severities=["critica", "alta"])) == {"b", "c", "d"}
    assert ids(helpers.filter_items(ALERTS, field="type", values=["congestion_estacion"])) == {"a", "d"}
    assert ids(helpers.filter_items(ALERTS, query="atocha")) == {"a"}  # busca también en estaciones
    assert ids(helpers.filter_items(ALERTS, severities=["alta"], query="ALVIA")) == {"c"}
    assert helpers.filter_items(ALERTS, severities=["baja"]) == []


def test_labels_are_readable() -> None:
    assert helpers.alert_type_label("retraso_anomalo") == "Retraso anómalo"
    assert helpers.alert_type_label("nuevo_tipo") == "Nuevo tipo"
    assert helpers.severity_text("critica").endswith("Crítica")
    assert helpers.service_label("MEDIA_DISTANCIA") == "Media Distancia"
    assert helpers.service_label("AVE") == "AVE"


def test_format_metrics_hides_internal_and_formats_units() -> None:
    out = dict(helpers.format_metrics({"delay_min": 158.0, "zscore": 105.94, "mad_min": 1.48, "ratio": 0.69}))
    assert out == {"Retraso": "158 min", "Desviación (z)": "105.9", "Proporción retrasada": "69 %"}
    assert helpers.format_metrics(None) == []


def test_incident_description_does_not_repeat_title() -> None:
    title = "ASCENSOR 3 fuera de servicio"
    assert helpers.incident_description({"title": title, "description": title}) == ""
    assert helpers.incident_description({"title": title, "description": title + ". Acceso por la vía 2"}) == \
        "Acceso por la vía 2"
    assert helpers.incident_description({"title": "Obras", "description": "Corte entre A y B"}) == "Corte entre A y B"


def test_short_truncates_with_ellipsis() -> None:
    assert helpers.short("abc", 10) == "abc"
    assert helpers.short("a" * 20, 10) == "a" * 9 + "…"
    assert helpers.short(None) == ""
