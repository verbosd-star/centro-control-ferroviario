"""Funciones puras de la interfaz (sin Streamlit) para poder testearlas por separado."""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from prometheus_client.parser import text_string_to_metric_families

# --------------------------------------------------------------------------- colores de retraso
# Umbrales (min): verde < 5 <= amarillo < 15 <= naranja < 30 <= rojo
DELAY_BANDS: list[tuple[float, str, list[int]]] = [
    (5, "Puntual (< 5 min)", [46, 160, 67]),
    (15, "Leve (5-15 min)", [242, 201, 76]),
    (30, "Moderado (15-30 min)", [242, 133, 0]),
    (math.inf, "Grave (> 30 min)", [214, 39, 40]),
]

SEVERITY_STYLE: dict[str, tuple[str, str]] = {
    # severidad -> (color de Streamlit para :color[...], etiqueta)
    "critica": ("red", "CRÍTICA"),
    "alta": ("orange", "ALTA"),
    "media": ("violet", "MEDIA"),
    "baja": ("blue", "BAJA"),
    "info": ("gray", "INFO"),
}
SEVERITY_ORDER = ["critica", "alta", "media", "baja", "info"]


def delay_band(delay_min: float | None) -> tuple[str, list[int]]:
    """Devuelve (etiqueta, color RGB) de la banda de retraso."""
    d = float(delay_min or 0.0)
    for upper, label, rgb in DELAY_BANDS:
        if d < upper:
            return label, rgb
    return DELAY_BANDS[-1][1], DELAY_BANDS[-1][2]


def severity_badge(severity: str | None) -> str:
    """Etiqueta coloreada en markdown de Streamlit para una severidad."""
    color, label = SEVERITY_STYLE.get((severity or "info").lower(), ("gray", (severity or "?").upper()))
    return f":{color}[**{label}**]"


def format_age(seconds: float | None) -> str:
    """Antigüedad legible del dato (p. ej. "45 s", "3 min", "2 h 5 min")."""
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {(s % 3600) // 60} min"


def build_train_rows(trains: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prepara las filas del mapa (solo trenes con coordenadas) con color y tooltip."""
    rows = []
    for t in trains:
        if t.get("lat") is None or t.get("lon") is None:
            continue
        delay = float(t.get("delay_min") or 0.0)
        label, rgb = delay_band(delay)
        route = f"{t.get('origin') or '?'} → {t.get('destination') or '?'}"
        rows.append({
            "lat": t["lat"],
            "lon": t["lon"],
            "color": rgb,
            "radius": 2500 + min(abs(delay), 60) * 120,
            "info": (
                f"<b>Tren {t.get('train_number', '?')}</b> ({t.get('service_type', '')})<br/>"
                f"{route}<br/>Retraso: <b>{delay:.0f} min</b> · {label}"
                + (f"<br/>Próxima: {t['next_station']}" if t.get("next_station") else "")
            ),
        })
    return rows


def build_station_rows(stations: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"lat": s["lat"], "lon": s["lon"], "info": f"<b>Estación</b><br/>{s.get('name', '')} ({s.get('code', '')})"}
        for s in stations
        if s.get("lat") is not None and s.get("lon") is not None
    ]


# --------------------------------------------------------------------------- análisis IA
def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k):
            return d[k]
    return None


def normalize_analysis_item(item: dict[str, Any]) -> dict[str, Any]:
    """Normaliza un elemento de ``/api/alerts/analysis`` a {alert_id, title, explanation, actions, citations}.

    El agente monitor devuelve diccionarios; aceptamos variantes de nombres para ser robustos.
    """
    actions = _first(item, "actions", "recommended_actions", "acciones", "recomendaciones") or []
    if isinstance(actions, str):
        actions = [actions]
    norm_actions = []
    for a in actions:
        if isinstance(a, dict):
            norm_actions.append(str(_first(a, "action", "accion", "text", "descripcion", "description") or a))
        else:
            norm_actions.append(str(a))
    return {
        "alert_id": item.get("alert_id"),
        "title": _first(item, "title", "titulo", "alert_title") or item.get("alert_id") or "Alerta",
        "severity": item.get("severity"),
        "explanation": _first(item, "explanation", "explicacion", "analysis", "summary", "resumen") or "",
        "actions": norm_actions,
        "citations": item.get("citations") or [],
        "mode": item.get("mode"),
    }


def citation_label(c: dict[str, Any]) -> str:
    """Texto corto de una cita: «Título (doc_id) · §sección»."""
    title = c.get("title") or c.get("doc_id") or "documento"
    doc = c.get("doc_id")
    sec = c.get("section")
    out = f"{title}" + (f" ({doc})" if doc and doc != title else "")
    return out + (f" · §{sec}" if sec else "")


# --------------------------------------------------------------------------- métricas Prometheus
Samples = dict[str, list[tuple[dict[str, str], float]]]


def parse_metrics(text: str) -> Samples:
    """Convierte la exposición de Prometheus en {nombre_muestra: [(etiquetas, valor), ...]}."""
    out: Samples = defaultdict(list)
    for family in text_string_to_metric_families(text):
        for s in family.samples:
            out[s.name].append((dict(s.labels), float(s.value)))
    return dict(out)


def sum_by(samples: Samples, name: str, *labels: str, where: dict[str, Any] | None = None) -> dict[tuple, float]:
    """Suma una métrica agrupando por las etiquetas indicadas (``where`` filtra por igualdad o callable)."""
    acc: dict[tuple, float] = defaultdict(float)
    for lbl, value in samples.get(name, []):
        if where and not all(
            (cond(lbl.get(k, "")) if callable(cond) else lbl.get(k) == cond) for k, cond in where.items()
        ):
            continue
        acc[tuple(lbl.get(k, "") for k in labels)] += value
    return dict(acc)


def total(samples: Samples, name: str, where: dict[str, Any] | None = None) -> float:
    return sum(sum_by(samples, name, where=where).values())


def histogram_quantile(q: float, buckets: list[tuple[float, float]]) -> float | None:
    """Cuantil aproximado a partir de buckets acumulados [(le, count)], como en PromQL."""
    buckets = sorted(buckets)
    if not buckets or buckets[-1][1] <= 0:
        return None
    rank = q * buckets[-1][1]
    prev_le, prev_count = 0.0, 0.0
    for le, count in buckets:
        if count >= rank:
            if math.isinf(le):
                return prev_le
            if count == prev_count:
                return le
            return prev_le + (le - prev_le) * (rank - prev_count) / (count - prev_count)
        prev_le, prev_count = le, count
    return prev_le


def latency_table(samples: Samples, base: str, *group: str) -> list[dict[str, Any]]:
    """Tabla de latencias de un histograma: peticiones, media, p50 y p95 (en ms) por grupo."""
    # Se suman los buckets con el mismo "le" de las series agregadas (p. ej. varios métodos).
    by_le: dict[tuple, dict[float, float]] = defaultdict(lambda: defaultdict(float))
    for lbl, value in samples.get(f"{base}_bucket", []):
        key = tuple(lbl.get(k, "") for k in group)
        by_le[key][float(lbl["le"])] += value
    buckets = {key: list(les.items()) for key, les in by_le.items()}
    sums = sum_by(samples, f"{base}_sum", *group)
    counts = sum_by(samples, f"{base}_count", *group)
    rows = []
    for key, count in sorted(counts.items(), key=lambda kv: -kv[1]):
        if count <= 0:
            continue
        p50 = histogram_quantile(0.5, buckets.get(key, []))
        p95 = histogram_quantile(0.95, buckets.get(key, []))
        row: dict[str, Any] = dict(zip(group, key, strict=True))
        row.update({
            "peticiones": int(count),
            "media_ms": round(1000 * sums.get(key, 0.0) / count, 1),
            "p50_ms": round(1000 * p50, 1) if p50 is not None else None,
            "p95_ms": round(1000 * p95, 1) if p95 is not None else None,
        })
        rows.append(row)
    return rows
