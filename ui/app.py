"""Interfaz Streamlit del centro de control ferroviario.

Consume EXCLUSIVAMENTE la API HTTP (``CCF_API_URL``); no importa nada de ``ccf``.
Ejecución: ``streamlit run ui/app.py``.

Organización pensada para el operador:
- Cabecera fija: estado del dato (en vivo / sintético, antigüedad) y 5 indicadores clave.
- Pestañas: Panorama (mapa + lo urgente), Alertas, Incidencias, Retrasos, Consulta IA y Monitorización.
- Las listas largas (≈100 alertas con datos reales) se muestran filtradas y en tabla, con el detalle
  del elemento seleccionado debajo.
"""
from __future__ import annotations

import os
import uuid
from datetime import timedelta
from typing import Any

import pandas as pd
import pydeck as pdk
import requests
import streamlit as st
from helpers import (
    DELAY_BANDS,
    SEVERITY_ICON,
    SEVERITY_LABEL,
    SEVERITY_ORDER,
    alert_type_label,
    build_station_rows,
    build_train_rows,
    citation_label,
    count_by_severity,
    delay_band,
    filter_items,
    format_age,
    format_metrics,
    incident_description,
    latency_table,
    normalize_analysis_item,
    parse_metrics,
    service_label,
    severity_badge,
    severity_text,
    short,
    sort_by_severity,
    sum_by,
    total,
)

API_URL = os.getenv("CCF_API_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.getenv("CCF_API_KEY", "")
GRAFANA_URL = os.getenv("CCF_GRAFANA_URL", "http://localhost:3000")
PROMETHEUS_URL = os.getenv("CCF_PROMETHEUS_URL", "http://localhost:9090")
TIMEOUT_S = float(os.getenv("CCF_UI_TIMEOUT_S", "15"))
CHAT_TIMEOUT_S = float(os.getenv("CCF_UI_CHAT_TIMEOUT_S", "120"))
CACHE_TTL_S = 10  # las pestañas comparten las lecturas de la API durante unos segundos
STALE_AFTER_S = 600

DISCLAIMER = "Las recomendaciones de la IA requieren validación humana; los protocolos son ilustrativos."
EXAMPLE_QUESTIONS = [
    "¿Cuántos trenes circulan ahora y cuál es el retraso medio?",
    "¿Qué trenes AVE llevan más de 15 minutos de retraso?",
    "¿Hay incidencias activas que afecten a varias líneas?",
    "¿Qué dice el protocolo ante un retraso que se propaga a otros servicios?",
    "¿Qué estaciones están más congestionadas?",
]
SERVICES = ["AVE", "AVLO", "AVANT", "ALVIA", "EUROMED", "INTERCITY", "MEDIA_DISTANCIA", "REGIONAL",
            "CERCANIAS", "OTRO"]
DEFAULT_ALERT_SEVERITIES = ["critica", "alta"]

CSS = """
<style>
/* Menos aire arriba: la cabecera de estado queda a la vista sin desplazarse. */
.block-container {padding-top: 2.2rem; padding-bottom: 2rem;}
h1 {font-size: 2.1rem !important; padding-bottom: 0.2rem !important;}
/* Los valores de los KPIs no se cortan con "…" en pantallas de portátil. */
[data-testid="stMetricValue"] {font-size: 1.75rem;}
[data-testid="stMetricLabel"] p {font-size: 0.85rem;}
.ccf-legend span.dot {display:inline-block;width:11px;height:11px;border-radius:6px;margin:0 5px 0 12px;
  vertical-align:middle;border:1px solid rgba(0,0,0,.35);}
.ccf-legend {font-size: 0.85rem; color: rgba(49,51,63,.8);}
</style>
"""


# --------------------------------------------------------------------------- cliente HTTP
def _headers() -> dict[str, str]:
    return {"X-API-Key": API_KEY} if API_KEY else {}


@st.cache_data(ttl=CACHE_TTL_S, show_spinner=False)
def _cached_get(path: str, params: tuple[tuple[str, Any], ...]) -> Any:
    # Las excepciones no se cachean: si la API falla, el siguiente intento vuelve a consultar.
    r = requests.get(f"{API_URL}{path}", params=dict(params), headers=_headers(), timeout=TIMEOUT_S)
    r.raise_for_status()
    return r.json()


def api_get(path: str, params: dict[str, Any] | None = None, timeout: float = TIMEOUT_S,
            cache: bool = True) -> Any:
    """GET a la API. Devuelve el JSON o None (y muestra el error en la página)."""
    try:
        if cache:
            return _cached_get(path, tuple(sorted((params or {}).items())))
        r = requests.get(f"{API_URL}{path}", params=params, headers=_headers(), timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as exc:
        st.error(f"No se pudo consultar `{path}`: {_describe_error(exc)}", icon=":material/error:")
        return None


def api_post(path: str, payload: dict[str, Any] | None = None, timeout: float = TIMEOUT_S) -> Any:
    try:
        r = requests.post(f"{API_URL}{path}", json=payload, headers=_headers(), timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as exc:
        st.error(f"Error en `{path}`: {_describe_error(exc)}", icon=":material/error:")
        return None


def _describe_error(exc: requests.RequestException) -> str:
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            body = resp.json()
            return f"HTTP {resp.status_code} — {body.get('detail', body)}"
        except ValueError:
            return f"HTTP {resp.status_code}"
    if isinstance(exc, requests.ConnectionError):
        return f"la API no responde en {API_URL}"
    return type(exc).__name__


@st.cache_data(ttl=3600, show_spinner=False)
def cached_stations() -> list[dict[str, Any]]:
    try:
        r = requests.get(f"{API_URL}/api/stations", headers=_headers(), timeout=TIMEOUT_S)
        return r.json() if r.ok else []
    except requests.RequestException:
        return []


def api_is_up() -> bool:
    try:
        return requests.get(f"{API_URL}/health", timeout=5).ok
    except requests.RequestException:
        return False


# --------------------------------------------------------------------------- barra lateral
def sidebar() -> tuple[int, list[str]]:
    with st.sidebar:
        st.header(":material/tune: Filtros", divider="gray")
        services = st.multiselect(
            "Tipo de servicio", SERVICES, format_func=service_label, placeholder="Todos los servicios",
            help="Se aplica al mapa, a la tabla por servicio y a los retrasos.",
        )
        refresh = st.selectbox(
            "Actualización automática", [0, 15, 30, 60, 120], index=2,
            format_func=lambda s: "Desactivada" if s == 0 else f"Cada {s} s",
        )
        if st.button("Actualizar ahora", icon=":material/refresh:", width="stretch"):
            st.cache_data.clear()
            st.rerun()
        with st.expander(":material/info: Fuentes y avisos"):
            st.caption(
                "Datos: Renfe y ADIF, vía [RadarDeTrenes](https://radardetrenes.com) y "
                "[Trenalia](https://trenalia.org) (Elaboración: Trenalia); avisos de Renfe Data. "
                "Uso informativo, no apto para la seguridad ferroviaria. Inspirado en Trenes.pro. "
                "En modo *sintético* los datos son de ejemplo."
            )
            st.caption(DISCLAIMER)
            st.caption(f"API: `{API_URL}`")
    return refresh, services


# --------------------------------------------------------------------------- cabecera
def header() -> None:
    snap = api_get("/api/snapshot")
    st.title(":material/train: Centro de control ferroviario")
    if snap is None:
        return
    mode = snap.get("data_mode", "?")
    age = snap.get("data_age_s")
    mode_badge = ":green-badge[:material/sensors: En vivo]" if mode == "live" else \
        ":orange-badge[:material/science: Datos sintéticos]"
    if age is not None and age > STALE_AFTER_S:
        age_badge = f":red-badge[:material/schedule: Dato de hace {format_age(age)}]"
    else:
        age_badge = f":gray-badge[:material/schedule: Actualizado hace {format_age(age)}]"
    st.markdown(f"{mode_badge} {age_badge} :gray[· Supervisión de la red con apoyo de agentes de IA. "
                f"{DISCLAIMER}]")
    if mode != "live":
        st.info("Se muestran **datos sintéticos** porque las fuentes en vivo no están disponibles o se ha "
                "forzado `CCF_DATA_MODE=sample`.", icon=":material/science:")

    running = int(snap.get("trains_running", 0))
    delayed = int(snap.get("trains_delayed", 0))
    alerts = api_get("/api/alerts") or []
    sev = count_by_severity(alerts)
    urgent = sev.get("critica", 0) + sev.get("alta", 0)
    k = st.columns(5)
    k[0].metric("Trenes en circulación", running, border=True)
    k[1].metric("Con retraso (≥ 5 min)", f"{delayed} ({100 * delayed / running:.0f} %)" if running else delayed,
                help="Trenes con 5 minutos o más de retraso y su porcentaje sobre los que circulan.", border=True)
    k[2].metric("Retraso medio", f"{snap.get('avg_delay_min', 0):.1f} min",
                help=f"El 90 % de los trenes va con menos de {snap.get('p90_delay_min', 0):.0f} min de retraso.",
                border=True)
    k[3].metric("Alertas críticas y altas", urgent,
                help=f"{len(alerts)} alertas activas en total. Detalle en la pestaña Alertas.", border=True)
    k[4].metric("Incidencias activas", snap.get("active_incidents", 0), border=True)


# --------------------------------------------------------------------------- pestaña: panorama
def render_map(trains: list[dict[str, Any]], stations: list[dict[str, Any]]) -> None:
    bands = [label for _, label, _ in DELAY_BANDS]
    shown = st.pills("Mostrar trenes", bands, selection_mode="multi", default=bands, key="map_bands",
                     label_visibility="collapsed")
    train_rows = [r for r, t in zip(build_train_rows(trains), [t for t in trains if t.get("lat") is not None
                                                                and t.get("lon") is not None], strict=True)
                  if delay_band(t.get("delay_min"))[0] in (shown or [])]
    station_rows = build_station_rows(stations)
    layers = []
    if station_rows:
        layers.append(pdk.Layer(
            "ScatterplotLayer", data=pd.DataFrame(station_rows), get_position="[lon, lat]",
            get_fill_color=[90, 90, 110, 160], get_radius=1500, radius_min_pixels=2, pickable=True,
        ))
    if train_rows:
        layers.append(pdk.Layer(
            "ScatterplotLayer", data=pd.DataFrame(train_rows), get_position="[lon, lat]",
            get_fill_color="color", get_radius="radius", radius_min_pixels=4, radius_max_pixels=14,
            get_line_color=[30, 30, 30], line_width_min_pixels=1, stroked=True, pickable=True,
        ))
    deck = pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(latitude=40.0, longitude=-3.7, zoom=5.1, pitch=0),
        map_style=pdk.map_styles.CARTO_LIGHT,
        tooltip={"html": "{info}", "style": {"fontSize": "12px"}},
    )
    st.pydeck_chart(deck, width="stretch", height=540)
    legend = "".join(
        f"<span class='dot' style='background:rgb({r},{g},{b})'></span>{label}"
        for _, label, (r, g, b) in DELAY_BANDS
    ) + "<span class='dot' style='background:rgb(90,90,110)'></span>Estación"
    st.markdown(f"<div class='ccf-legend'>{legend}</div>", unsafe_allow_html=True)
    st.caption(f"{len(train_rows)} trenes en el mapa · {len(station_rows)} estaciones · "
               "pasa el ratón por un punto para ver el tren.")


def render_attention(alerts: list[dict[str, Any]]) -> None:
    urgent = [a for a in sort_by_severity(alerts) if a.get("severity") in DEFAULT_ALERT_SEVERITIES]
    st.subheader(":material/priority_high: Requiere atención")
    if not urgent:
        st.success("No hay alertas críticas ni altas.", icon=":material/check_circle:")
        return
    st.caption(f"{len(urgent)} alertas críticas o altas, de la más grave a la menos. "
               "Filtra y analiza con IA en la pestaña **Alertas**.")
    with st.container(border=True, height=330):
        for al in urgent[:25]:
            st.markdown(f"{severity_badge(al.get('severity'))} {short(al.get('title'), 70)}  \n"
                        f":gray[{short(al.get('detail'), 80)}]")


def render_by_service(snap: dict[str, Any], services: list[str]) -> None:
    by_service = snap.get("by_service") or {}
    if services:
        by_service = {k: v for k, v in by_service.items() if k in services}
    if not by_service:
        return
    st.subheader(":material/bar_chart: Por tipo de servicio")
    rows = []
    for k, v in by_service.items():
        count = int(v.get("count", 0))
        rows.append({
            "Servicio": service_label(k), "Trenes": count,
            "Retrasados": round(100 * v.get("delayed", 0) / count) if count else 0,
            "Retraso medio": round(v.get("avg_delay", 0), 1),
        })
    df = pd.DataFrame(rows).sort_values("Trenes", ascending=False)
    st.dataframe(
        df, hide_index=True, width="stretch",
        column_config={
            "Retrasados": st.column_config.ProgressColumn(
                "Con retraso", format="%d %%", min_value=0, max_value=100),
            "Retraso medio": st.column_config.NumberColumn("Media", format="%.1f min",
                                                           help="Retraso medio del servicio"),
        },
    )


def tab_overview(services: list[str]) -> None:
    snap = api_get("/api/snapshot")
    if snap is None:
        return
    trains = api_get("/api/trains", {"limit": 2000}) or []
    if services:
        trains = [t for t in trains if t.get("service_type") in services]
    left, right = st.columns([3, 2], gap="large")
    with left:
        render_map(trains, cached_stations())
    with right:
        render_attention(api_get("/api/alerts") or [])
        render_by_service(snap, services)


# --------------------------------------------------------------------------- pestaña: alertas
def severity_pills(items: list[dict[str, Any]], key: str, default: list[str]) -> list[str]:
    counts = count_by_severity(items)
    options = [s for s in SEVERITY_ORDER if counts.get(s)]
    return st.pills(
        "Severidad", options, selection_mode="multi", key=key,
        default=[s for s in default if s in options] or options,
        format_func=lambda s: f"{SEVERITY_ICON[s]} {SEVERITY_LABEL[s]} ({counts[s]})",
    ) or []


def run_analysis() -> None:
    with st.spinner("El agente monitor está analizando las alertas…"):
        result = api_get("/api/alerts/analysis", timeout=CHAT_TIMEOUT_S, cache=False)
    if result is not None:
        st.session_state["analysis"] = result


def analysis_by_alert() -> dict[str, dict[str, Any]]:
    analysis = st.session_state.get("analysis") or {}
    out = {}
    for raw in analysis.get("items", []):
        item = normalize_analysis_item(raw)
        out[str(item["alert_id"])] = item
    return out


def tab_alerts() -> None:
    alerts = api_get("/api/alerts") or []
    if not alerts:
        st.success("No hay alertas activas.", icon=":material/check_circle:")
        return
    by_alert = analysis_by_alert()

    f1, f2 = st.columns([3, 2], vertical_alignment="bottom")
    with f1:
        sevs = severity_pills(alerts, "alert_sev", DEFAULT_ALERT_SEVERITIES)
    with f2:
        query = st.text_input("Buscar", key="alert_q", placeholder="Buscar tren, estación o texto…",
                              label_visibility="collapsed", icon=":material/search:")
    types = sorted({a.get("type") for a in alerts if a.get("type")})
    chosen_types = st.pills("Tipo", types, selection_mode="multi", key="alert_types",
                            format_func=alert_type_label) or []
    shown = sort_by_severity(filter_items(alerts, sevs, "type", chosen_types, query))
    info, action = st.columns([3, 2], vertical_alignment="center")
    with action:
        if st.button("Analizar alertas con IA", type="primary", icon=":material/auto_awesome:", width="stretch",
                     help="El agente monitor explica cada alerta activa y propone acciones con citas a "
                          "los protocolos."):
            run_analysis()
            by_alert = analysis_by_alert()
    analysis = st.session_state.get("analysis")
    info.caption(
        f"Mostrando **{len(shown)}** de {len(alerts)} alertas. Selecciona una fila para ver el detalle."
        + (f" · Análisis IA de las {analysis.get('generated_at', '')[11:16]} UTC"
           + (" (caché)" if analysis.get("cached") else "") if analysis else "")
    )
    if not shown:
        st.info("Ninguna alerta cumple los filtros. Prueba a añadir severidades o borrar la búsqueda.",
                icon=":material/filter_alt_off:")
        return

    df = pd.DataFrame([{
        "Severidad": severity_text(a.get("severity")),
        "Tipo": alert_type_label(a.get("type")),
        "Alerta": a.get("title", ""),
        "Detalle": short(a.get("detail"), 120),
        "Estaciones": ", ".join(a.get("stations") or []),
        "IA": "✓" if str(a.get("alert_id")) in by_alert else "",
    } for a in shown])
    event = st.dataframe(
        df, hide_index=True, width="stretch", height=min(38 + 35 * len(df), 420),
        on_select="rerun", selection_mode="single-row", key="alert_table",
        column_config={
            "Severidad": st.column_config.TextColumn(width="small"),
            "Tipo": st.column_config.TextColumn(width="medium"),
            "Alerta": st.column_config.TextColumn(width="large"),
            "IA": st.column_config.TextColumn("IA", width="small", help="Tiene análisis del agente monitor"),
        },
    )
    rows = event.selection.rows if event and event.selection else []
    selected = shown[rows[0]] if rows and rows[0] < len(shown) else shown[0]
    render_alert_detail(selected, by_alert.get(str(selected.get("alert_id"))), is_default=not rows)

    known = {str(a.get("alert_id")) for a in alerts}
    orphans = [i for k, i in by_alert.items() if k not in known]
    if orphans:
        with st.expander(f"Otros resultados del análisis ({len(orphans)})"):
            for item in orphans:
                st.markdown(f"**{item['title']}**")
                render_analysis_item(item)


def render_alert_detail(al: dict[str, Any], item: dict[str, Any] | None, is_default: bool) -> None:
    with st.container(border=True):
        if is_default:
            st.caption("Detalle de la alerta más grave (selecciona otra en la tabla)")
        st.markdown(f"{severity_badge(al.get('severity'))} · {alert_type_label(al.get('type'))}")
        st.markdown(f"#### {al.get('title', '')}")
        st.write(al.get("detail", ""))
        metrics = format_metrics(al.get("metrics"))
        if metrics:
            cols = st.columns(min(len(metrics), 5))
            for i, (label, value) in enumerate(metrics[:5]):
                cols[i].metric(label, value)
        extra = []
        if al.get("stations"):
            extra.append("Estaciones: " + ", ".join(al["stations"]))
        if al.get("train_ids"):
            extra.append("Trenes: " + ", ".join(t.split("-")[0] for t in al["train_ids"][:15]))
        if extra:
            st.caption(" · ".join(extra))
        if item:
            st.divider()
            render_analysis_item(item)
        elif st.session_state.get("analysis"):
            st.caption("Esta alerta no estaba activa cuando se generó el análisis IA; vuelve a analizar.")


def render_analysis_item(item: dict[str, Any]) -> None:
    st.markdown("**:material/auto_awesome: Análisis IA:** " + (item["explanation"] or "_sin explicación_"))
    if item["actions"]:
        st.markdown("**Acciones recomendadas:**\n" + "\n".join(f"1. {a}" for a in item["actions"]))
    if item["citations"]:
        with st.expander(f"Protocolos citados ({len(item['citations'])})"):
            for c in item["citations"]:
                if isinstance(c, dict):
                    st.markdown(f"- **{citation_label(c)}**")
                    if c.get("snippet"):
                        st.caption(c["snippet"])
                else:
                    st.markdown(f"- {c}")
    st.caption((f"Agente monitor · modo {item['mode']} · " if item.get("mode") else "") + DISCLAIMER)


# --------------------------------------------------------------------------- pestaña: incidencias
def tab_incidents() -> None:
    incidents = api_get("/api/incidents", {"active_only": True}) or []
    if not incidents:
        st.success("No hay incidencias activas.", icon=":material/check_circle:")
        return
    f1, f2 = st.columns([3, 2], vertical_alignment="bottom")
    with f1:
        sevs = severity_pills(incidents, "inc_sev", SEVERITY_ORDER)
    with f2:
        query = st.text_input("Buscar", key="inc_q", placeholder="Buscar línea, estación, tren o texto…",
                              label_visibility="collapsed", icon=":material/search:")
    cats = sorted({i.get("category") or "otra" for i in incidents})
    chosen = st.pills("Categoría", cats, selection_mode="multi", key="inc_cats",
                      format_func=lambda c: c.capitalize()) or []
    shown = sort_by_severity(filter_items(incidents, sevs, "category", chosen, query))
    st.caption(f"Mostrando **{len(shown)}** de {len(incidents)} incidencias. "
               "Selecciona una fila para ver el texto completo.")
    if not shown:
        st.info("Ninguna incidencia cumple los filtros.", icon=":material/filter_alt_off:")
        return
    df = pd.DataFrame([{
        "Severidad": severity_text(i.get("severity")),
        "Categoría": (i.get("category") or "otra").capitalize(),
        "Incidencia": short(i.get("title"), 140),
        "Afecta a": short(", ".join(([i["line"]] if i.get("line") else []) + (i.get("stations") or [])
                                    + (i.get("affected_services") or [])), 40),
    } for i in shown])
    event = st.dataframe(
        df, hide_index=True, width="stretch", height=min(38 + 35 * len(df), 460),
        on_select="rerun", selection_mode="single-row", key="inc_table",
        column_config={
            "Severidad": st.column_config.TextColumn(width="small"),
            "Categoría": st.column_config.TextColumn(width="small"),
            "Incidencia": st.column_config.TextColumn(width="large"),
            "Afecta a": st.column_config.TextColumn(width="medium"),
        },
    )
    rows = event.selection.rows if event and event.selection else []
    if rows and rows[0] < len(shown):
        inc = shown[rows[0]]
        with st.container(border=True):
            st.markdown(f"{severity_badge(inc.get('severity'))} · {(inc.get('category') or '').capitalize()}"
                        + (f" · línea {inc['line']}" if inc.get("line") else ""))
            st.markdown(f"**{inc.get('title', '')}**")
            desc = incident_description(inc)
            if desc:
                st.write(desc)
            if inc.get("stations"):
                st.caption("Estaciones: " + ", ".join(inc["stations"]))
            if inc.get("affected_services"):
                st.caption("Servicios: " + ", ".join(inc["affected_services"]))
            st.caption(f"Fuente: {inc.get('source', '?')}")


# --------------------------------------------------------------------------- pestaña: retrasos
def tab_delays(services: list[str]) -> None:
    delays = api_get("/api/delays", {"since_minutes": 180}) or []
    df = pd.DataFrame(delays)
    if df.empty:
        st.info("Sin observaciones de retraso en las últimas 3 horas.", icon=":material/schedule:")
        return
    c1, c2, c3 = st.columns([2, 3, 1.3], vertical_alignment="bottom")
    min_delay = c1.slider("Retraso mínimo", 1, 60, 5, format="%d min", key="delay_min")
    per_train = c3.toggle("Una fila por tren", value=True, key="delay_per_train",
                          help="Muestra solo la peor observación de cada tren (las fuentes repiten datos).")
    query = c2.text_input("Buscar tren o estación", key="delay_q", placeholder="Buscar tren o estación (p. ej. 01460)",
                          label_visibility="collapsed", icon=":material/search:")
    if services:
        df = df[df["service_type"].isin(services)]
    df = df[df["delay_min"] >= min_delay]
    if query:
        q = query.strip().lower()
        df = df[df["train_number"].astype(str).str.lower().str.contains(q, regex=False)
                | df["station_name"].fillna("").str.lower().str.contains(q, regex=False)]
    df = df.sort_values(["delay_min", "observed_at"], ascending=False)
    if per_train:
        df = df.drop_duplicates("train_number")
    noun = "trenes" if per_train else "llegadas"
    st.caption(f"**{len(df)}** {noun} con al menos {min_delay} min de retraso en las últimas 3 horas"
               + (" (se muestran las 300 mayores)" if len(df) > 300 else "") + ".")
    if df.empty:
        return
    df = df.head(300).assign(service_type=lambda d: d["service_type"].map(service_label))
    cols = [c for c in ["delay_min", "train_number", "service_type", "station_name", "scheduled", "observed_at",
                        "source"] if c in df.columns and df[c].notna().any()]
    st.dataframe(
        df[cols], hide_index=True, width="stretch", height=480,
        column_config={
            "delay_min": st.column_config.ProgressColumn("Retraso", format="%d min", min_value=0,
                                                         max_value=max(60, float(df["delay_min"].max()))),
            "train_number": "Tren", "service_type": "Servicio", "station_name": "Estación",
            "scheduled": st.column_config.DatetimeColumn("Programada", format="HH:mm"),
            "observed_at": st.column_config.DatetimeColumn("Observado", format="HH:mm:ss"),
            "source": "Fuente",
        },
    )


# --------------------------------------------------------------------------- pestaña: consulta
def render_chat_meta(meta: dict[str, Any]) -> None:
    if meta.get("blocked"):
        st.warning(f"Petición bloqueada por un guardrail: {meta.get('guardrail_reason') or 'política de uso'}",
                   icon=":material/shield:")
    citations = meta.get("citations") or []
    if citations:
        with st.expander(f"Fuentes citadas ({len(citations)})"):
            for c in citations:
                st.markdown(f"- **{citation_label(c)}**")
                if c.get("snippet"):
                    st.caption(c["snippet"])
    bits = []
    if meta.get("tools_used"):
        bits.append("Herramientas: " + ", ".join(f"`{t}`" for t in meta["tools_used"]))
    if meta.get("latency_ms") is not None:
        ms = float(meta["latency_ms"])
        bits.append(f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s")
    if meta.get("mode"):
        bits.append(f"modo {meta['mode']}")
    if meta.get("agent"):
        bits.append(f"agente {meta['agent']}")
    if bits:
        st.caption(" · ".join(bits))


def tab_chat() -> None:
    if "session_id" not in st.session_state:
        st.session_state["session_id"] = uuid.uuid4().hex
    messages: list[dict[str, Any]] = st.session_state.setdefault("messages", [])

    intro, reset = st.columns([4, 1.2], vertical_alignment="center")
    intro.caption("Pregunta en lenguaje natural por el estado de la red, trenes, incidencias o protocolos. "
                  + DISCLAIMER)
    if messages and reset.button("Nueva conversación", icon=":material/add_comment:", width="stretch"):
        st.session_state["messages"] = []
        st.session_state["session_id"] = uuid.uuid4().hex
        st.rerun()

    if not messages:
        picked = st.pills("Prueba con una de estas preguntas", EXAMPLE_QUESTIONS, key="example_q")
        if picked:
            st.session_state["pending_prompt"] = picked
            st.session_state.pop("example_q", None)

    for m in messages:
        with st.chat_message(m["role"]):
            st.markdown(m["content"])
            if m.get("meta"):
                render_chat_meta(m["meta"])

    prompt = st.chat_input("Escribe tu consulta…", max_chars=2000) or st.session_state.pop("pending_prompt", None)
    if not prompt:
        return
    messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        with st.spinner("Consultando a los agentes…"):
            resp = api_post("/api/chat", {"message": prompt, "session_id": st.session_state["session_id"]},
                            timeout=CHAT_TIMEOUT_S)
        if resp is None:
            content, meta = "No se pudo obtener respuesta de la API.", {}
        else:
            content, meta = resp.get("answer", ""), resp
        st.markdown(content)
        render_chat_meta(meta)
    messages.append({"role": "assistant", "content": content, "meta": meta})
    st.rerun()


# --------------------------------------------------------------------------- pestaña: monitorización
def tab_monitoring() -> None:
    intro, g, p = st.columns([4, 1, 1], vertical_alignment="center")
    if GRAFANA_URL:
        intro.caption("Valores acumulados desde el arranque de la API. Para series temporales, usa Grafana.")
        g.link_button("Grafana", GRAFANA_URL, icon=":material/open_in_new:", width="stretch")
    else:  # p. ej. en la demo de Hugging Face Spaces, sin Grafana ni Prometheus
        intro.caption("Valores acumulados desde el arranque de la API.")
    if PROMETHEUS_URL:
        p.link_button("Prometheus", PROMETHEUS_URL, icon=":material/open_in_new:", width="stretch")
    try:
        r = requests.get(f"{API_URL}/metrics", timeout=TIMEOUT_S)
        r.raise_for_status()
    except requests.RequestException as exc:
        st.error(f"No se pudo leer /metrics: {_describe_error(exc)}", icon=":material/error:")
        return
    s = parse_metrics(r.text)

    st.subheader(":material/dns: Sistema / API")
    req_total = total(s, "ccf_http_requests_total")
    err5 = total(s, "ccf_http_requests_total", where={"status": lambda v: v.startswith("5")})
    err4 = total(s, "ccf_http_requests_total", where={"status": lambda v: v.startswith("4")})
    m = st.columns(4)
    m[0].metric("Peticiones", int(req_total), border=True)
    m[1].metric("Errores 5xx", int(err5), f"{100 * err5 / req_total:.1f} %" if req_total else None,
                delta_color="inverse", border=True)
    m[2].metric("Errores 4xx", int(err4), border=True)
    lat = latency_table(s, "ccf_http_request_seconds", "path")
    all_lat = latency_table(s, "ccf_http_request_seconds")
    m[3].metric("Latencia p95 global",
                f"{all_lat[0]['p95_ms']:.0f} ms" if all_lat and all_lat[0]["p95_ms"] else "—", border=True)
    if lat:
        with st.expander("Latencia por endpoint"):
            st.dataframe(pd.DataFrame(lat), hide_index=True, width="stretch")

    st.subheader(":material/psychology: Modelo (Claude)")
    llm = sum_by(s, "ccf_llm_requests_total", "agent", "outcome")
    tokens = sum_by(s, "ccf_llm_tokens_total", "kind")
    m = st.columns(5)
    m[0].metric("Llamadas al modelo", int(sum(llm.values())), border=True)
    m[1].metric("Errores", int(sum(v for k, v in llm.items() if k[1] == "error")), border=True)
    m[2].metric("Rechazos", int(sum(v for k, v in llm.items() if k[1] == "refusal")), border=True)
    m[3].metric("Tokens de entrada", int(tokens.get(("input",), 0)), border=True)
    m[4].metric("Tokens de salida", int(tokens.get(("output",), 0)), border=True)
    llm_lat = latency_table(s, "ccf_llm_request_seconds", "agent")
    if llm_lat:
        with st.expander("Latencia por agente"):
            st.dataframe(pd.DataFrame(llm_lat), hide_index=True, width="stretch")
    if not llm:
        st.caption("Sin llamadas al modelo (¿modo offline sin ANTHROPIC_API_KEY?).")

    st.subheader(":material/smart_toy: Agentes y guardrails")
    a, b = st.columns(2)
    tools = sum_by(s, "ccf_agent_tool_calls_total", "tool", "outcome")
    blocks = sum_by(s, "ccf_guardrail_blocks_total", "rule")
    with a:
        st.markdown("**Herramientas invocadas**")
        if tools:
            st.dataframe(pd.DataFrame([{"herramienta": k[0], "resultado": k[1], "llamadas": int(v)}
                                       for k, v in tools.items()]), hide_index=True, width="stretch")
        else:
            st.caption("Aún no se ha invocado ninguna herramienta.")
    with b:
        st.markdown(f"**Bloqueos de guardrails** ({int(sum(blocks.values()))})")
        if blocks:
            st.dataframe(pd.DataFrame([{"regla": k[0], "bloqueos": int(v)} for k, v in blocks.items()]),
                         hide_index=True, width="stretch")
        else:
            st.caption("Ningún bloqueo.")
    st.caption(f"Consultas RAG: {int(total(s, 'ccf_rag_queries_total'))}")

    st.subheader(":material/cloud_download: Ingesta y dato de red")
    runs = sum_by(s, "ccf_ingest_runs_total", "source", "outcome")
    recs = sum_by(s, "ccf_ingest_records_total", "source", "kind")
    dropped = sum_by(s, "ccf_ingest_dropped_total", "source", "reason")
    m = st.columns(4)
    m[0].metric("Ingestas correctas", int(sum(v for k, v in runs.items() if k[1] == "ok")), border=True)
    m[1].metric("Ingestas con error", int(sum(v for k, v in runs.items() if k[1] != "ok")), border=True)
    m[2].metric("Registros ingeridos", int(sum(recs.values())), border=True)
    m[3].metric("Registros descartados", int(sum(dropped.values())), border=True)
    if runs:
        with st.expander("Ejecuciones por fuente"):
            st.dataframe(pd.DataFrame([{"fuente": k[0], "resultado": k[1], "ejecuciones": int(v)}
                                       for k, v in runs.items()]), hide_index=True, width="stretch")
    alerts_sev = sum_by(s, "ccf_network_active_alerts", "severity")
    if alerts_sev:
        st.markdown("**Alertas activas por severidad:** " + " · ".join(
            f"{severity_badge(k[0])} {int(v)}" for k, v in sorted(alerts_sev.items(),
                                                                   key=lambda kv: SEVERITY_ORDER.index(kv[0][0])
                                                                   if kv[0][0] in SEVERITY_ORDER else 9)))


# --------------------------------------------------------------------------- main
def main() -> None:
    st.set_page_config(page_title="Centro de control ferroviario", page_icon=":material/train:", layout="wide")
    st.markdown(CSS, unsafe_allow_html=True)
    refresh, services = sidebar()
    if not api_is_up():
        st.title(":material/train: Centro de control ferroviario")
        st.error(
            f"La API no responde en `{API_URL}`.\n\n"
            "Arráncala en otra ventana y pulsa **Actualizar ahora**:\n"
            "- Windows: `scripts\\windows\\api.ps1`\n"
            "- Linux/macOS: `make run-api`\n\n"
            "Si la API está en otra dirección, define la variable `CCF_API_URL`.",
            icon=":material/cloud_off:",
        )
        return
    run_every = timedelta(seconds=refresh) if refresh else None

    st.fragment(run_every=run_every)(header)()
    t_map, t_alerts, t_inc, t_delays, t_chat, t_mon = st.tabs([
        ":material/map: Panorama", ":material/notifications_active: Alertas", ":material/report: Incidencias",
        ":material/schedule: Retrasos", ":material/forum: Consulta IA", ":material/monitoring: Monitorización",
    ])
    with t_map:
        st.fragment(run_every=run_every)(tab_overview)(services)
    with t_alerts:
        st.fragment(run_every=run_every)(tab_alerts)()
    with t_inc:
        st.fragment(run_every=run_every)(tab_incidents)()
    with t_delays:
        st.fragment(run_every=run_every)(tab_delays)(services)
    with t_chat:
        tab_chat()
    with t_mon:
        st.fragment(run_every=run_every)(tab_monitoring)()


if __name__ == "__main__":
    main()
