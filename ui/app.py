"""Interfaz Streamlit del centro de control ferroviario.

Consume EXCLUSIVAMENTE la API HTTP (``CCF_API_URL``); no importa nada de ``ccf``.
Ejecución: ``streamlit run ui/app.py``.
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
    SEVERITY_ORDER,
    build_station_rows,
    build_train_rows,
    citation_label,
    format_age,
    latency_table,
    normalize_analysis_item,
    parse_metrics,
    severity_badge,
    sum_by,
    total,
)

API_URL = os.getenv("CCF_API_URL", "http://localhost:8000").rstrip("/")
API_KEY = os.getenv("CCF_API_KEY", "")
GRAFANA_URL = os.getenv("CCF_GRAFANA_URL", "http://localhost:3000")
PROMETHEUS_URL = os.getenv("CCF_PROMETHEUS_URL", "http://localhost:9090")
TIMEOUT_S = float(os.getenv("CCF_UI_TIMEOUT_S", "15"))
CHAT_TIMEOUT_S = float(os.getenv("CCF_UI_CHAT_TIMEOUT_S", "120"))

DISCLAIMER = "Las recomendaciones de la IA requieren validación humana; los protocolos son ilustrativos."
EXAMPLE_QUESTIONS = [
    "¿Cuántos trenes circulan ahora y cuál es el retraso medio?",
    "¿Qué trenes AVE llevan más de 15 minutos de retraso?",
    "¿Hay incidencias activas que afecten a varias líneas?",
    "¿Qué dice el protocolo ante un retraso que se propaga a otros servicios?",
    "¿Qué estaciones están más congestionadas?",
]


# --------------------------------------------------------------------------- cliente HTTP
def _headers() -> dict[str, str]:
    return {"X-API-Key": API_KEY} if API_KEY else {}


def api_get(path: str, params: dict[str, Any] | None = None, timeout: float = TIMEOUT_S) -> Any:
    """GET a la API. Devuelve el JSON o None (y muestra el error en la página)."""
    try:
        r = requests.get(f"{API_URL}{path}", params=params, headers=_headers(), timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as exc:
        st.error(f"No se pudo consultar `{path}`: {_describe_error(exc)}")
        return None


def api_post(path: str, payload: dict[str, Any] | None = None, timeout: float = TIMEOUT_S) -> Any:
    try:
        r = requests.post(f"{API_URL}{path}", json=payload, headers=_headers(), timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as exc:
        st.error(f"Error en `{path}`: {_describe_error(exc)}")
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


# --------------------------------------------------------------------------- barra lateral
def sidebar() -> tuple[int, list[str]]:
    st.sidebar.title("Centro de control")
    st.sidebar.caption(f"API: `{API_URL}`")
    refresh = st.sidebar.selectbox(
        "Autorefresco", [0, 15, 30, 60, 120], index=2,
        format_func=lambda s: "Desactivado" if s == 0 else f"Cada {s} s",
    )
    services = st.sidebar.multiselect(
        "Filtrar por servicio",
        ["AVE", "AVLO", "AVANT", "ALVIA", "EUROMED", "INTERCITY", "MEDIA_DISTANCIA", "REGIONAL", "CERCANIAS", "OTRO"],
    )
    st.sidebar.markdown("**Leyenda de retraso**")
    for _, label, rgb in DELAY_BANDS:
        st.sidebar.markdown(
            f"<span style='display:inline-block;width:12px;height:12px;border-radius:6px;"
            f"background:rgb({rgb[0]},{rgb[1]},{rgb[2]});margin-right:6px'></span>{label}",
            unsafe_allow_html=True,
        )
    st.sidebar.markdown(
        "<span style='display:inline-block;width:10px;height:10px;border-radius:5px;"
        "background:rgb(90,90,110);margin-right:6px'></span>Estación", unsafe_allow_html=True,
    )
    st.sidebar.divider()
    st.sidebar.warning(DISCLAIMER)
    st.sidebar.caption(
        "Datos: Renfe y ADIF, vía [RadarDeTrenes](https://radardetrenes.com) y "
        "[Trenalia](https://trenalia.org) (Elaboración: Trenalia); avisos de Renfe Data. "
        "Uso informativo, no apto para la seguridad ferroviaria. Inspirado en Trenes.pro. "
        "En modo *sample* los datos son sintéticos."
    )
    return refresh, services


# --------------------------------------------------------------------------- pestaña 1: estado de la red
def render_kpis(snap: dict[str, Any]) -> None:
    running = snap.get("trains_running", 0)
    delayed = snap.get("trains_delayed", 0)
    pct = f"{100 * delayed / running:.0f} %" if running else None
    cols = st.columns(8)
    cols[0].metric("Trenes en circulación", running)
    cols[1].metric("Retrasados", delayed, pct, delta_color="off")
    cols[2].metric("Retraso medio", f"{snap.get('avg_delay_min', 0):.1f} min")
    cols[3].metric("Retraso p90", f"{snap.get('p90_delay_min', 0):.1f} min")
    cols[4].metric("Incidencias", snap.get("active_incidents", 0))
    cols[5].metric("Alertas", snap.get("active_alerts", 0))
    cols[6].metric("Antigüedad dato", format_age(snap.get("data_age_s")))
    mode = snap.get("data_mode", "?")
    cols[7].metric("Modo del dato", mode.upper())
    if mode != "live":
        st.info("Modo **sample**: datos sintéticos realistas (las fuentes en vivo no están disponibles o "
                "se ha forzado `CCF_DATA_MODE=sample`).")


def render_map(trains: list[dict[str, Any]], stations: list[dict[str, Any]]) -> None:
    train_rows = build_train_rows(trains)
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
    st.pydeck_chart(deck, width="stretch", height=520)
    st.caption(f"{len(train_rows)} trenes con posición · {len(station_rows)} estaciones")


def render_delays_table(delays: list[dict[str, Any]], services: list[str]) -> None:
    st.subheader("Llegadas con demora (últimas 3 h)")
    df = pd.DataFrame(delays or [])
    if df.empty:
        st.caption("Sin observaciones de retraso.")
        return
    if services:
        df = df[df["service_type"].isin(services)]
    df = df[df["delay_min"] >= 1].sort_values("delay_min", ascending=False)
    cols = [c for c in ["train_number", "service_type", "station_name", "scheduled", "delay_min", "observed_at",
                        "source"] if c in df.columns]
    st.dataframe(
        df[cols].head(200), hide_index=True, width="stretch",
        column_config={
            "train_number": "Tren", "service_type": "Servicio", "station_name": "Estación",
            "scheduled": st.column_config.DatetimeColumn("Programada", format="HH:mm"),
            "delay_min": st.column_config.NumberColumn("Retraso (min)", format="%.0f"),
            "observed_at": st.column_config.DatetimeColumn("Observado", format="HH:mm:ss"),
            "source": "Fuente",
        },
    )


def render_incidents(incidents: list[dict[str, Any]]) -> None:
    st.subheader(f"Incidencias activas ({len(incidents)})")
    if not incidents:
        st.caption("No hay incidencias activas.")
    for inc in sorted(incidents, key=lambda i: SEVERITY_ORDER.index(i.get("severity", "info"))
                      if i.get("severity") in SEVERITY_ORDER else 9):
        with st.container(border=True):
            st.markdown(f"{severity_badge(inc.get('severity'))} **{inc.get('title', '')}** "
                        f"· _{inc.get('category', '')}_" + (f" · línea {inc['line']}" if inc.get("line") else ""))
            if inc.get("description"):
                st.caption(inc["description"])
            extra = []
            if inc.get("stations"):
                extra.append("Estaciones: " + ", ".join(inc["stations"]))
            if inc.get("affected_services"):
                extra.append("Servicios: " + ", ".join(inc["affected_services"][:12]))
            if extra:
                st.caption(" · ".join(extra) + f" · Fuente: {inc.get('source', '?')}")


def render_alerts(alerts: list[dict[str, Any]]) -> None:
    head, button = st.columns([4, 1])
    head.subheader(f"Alertas ({len(alerts)})")
    if button.button("Analizar con IA", type="primary", disabled=not alerts, width="stretch"):
        with st.spinner("El agente monitor está analizando las alertas..."):
            result = api_get("/api/alerts/analysis", timeout=CHAT_TIMEOUT_S)
        if result is not None:
            st.session_state["analysis"] = result
    analysis = st.session_state.get("analysis")
    by_alert: dict[str, dict[str, Any]] = {}
    if analysis:
        for raw in analysis.get("items", []):
            item = normalize_analysis_item(raw)
            by_alert[str(item["alert_id"])] = item
        st.caption(
            f"Análisis generado {analysis.get('generated_at', '')[:19].replace('T', ' ')} UTC"
            + (" (caché)" if analysis.get("cached") else "")
        )
        st.warning(DISCLAIMER)
    if not alerts:
        st.caption("Sin alertas activas.")
    for al in sorted(alerts, key=lambda a: SEVERITY_ORDER.index(a.get("severity", "info"))
                     if a.get("severity") in SEVERITY_ORDER else 9):
        with st.container(border=True):
            st.markdown(f"{severity_badge(al.get('severity'))} **{al.get('title', '')}** "
                        f"· `{al.get('type', '')}`")
            st.caption(al.get("detail", ""))
            if al.get("metrics"):
                st.caption(" · ".join(f"{k}: {v:.2f}" if isinstance(v, float) else f"{k}: {v}"
                                      for k, v in al["metrics"].items()))
            item = by_alert.get(str(al.get("alert_id")))
            if item:
                render_analysis_item(item)
    # Análisis de alertas que ya no están activas o sin identificador reconocible
    known = {str(a.get("alert_id")) for a in alerts}
    orphans = [i for k, i in by_alert.items() if k not in known]
    if orphans:
        with st.expander("Otros resultados del análisis"):
            for item in orphans:
                st.markdown(f"**{item['title']}**")
                render_analysis_item(item)


def render_analysis_item(item: dict[str, Any]) -> None:
    st.markdown("**Análisis IA:** " + (item["explanation"] or "_sin explicación_"))
    if item.get("mode"):
        st.caption(f"Agente monitor · modo {item['mode']}")
    if item["actions"]:
        st.markdown("**Acciones recomendadas:**\n" + "\n".join(f"1. {a}" for a in item["actions"]))
    if item["citations"]:
        with st.expander(f"Citas ({len(item['citations'])})"):
            for c in item["citations"]:
                if isinstance(c, dict):
                    st.markdown(f"- **{citation_label(c)}**")
                    if c.get("snippet"):
                        st.caption(c["snippet"])
                else:
                    st.markdown(f"- {c}")


def tab_network(services: list[str]) -> None:
    snap = api_get("/api/snapshot")
    if snap is None:
        return
    render_kpis(snap)
    params: dict[str, Any] = {"limit": 2000}
    trains = api_get("/api/trains", params) or []
    if services:
        trains = [t for t in trains if t.get("service_type") in services]
    left, right = st.columns([3, 2])
    with left:
        render_map(trains, cached_stations())
    with right:
        by_service = snap.get("by_service") or {}
        if by_service:
            st.subheader("Por tipo de servicio")
            df = pd.DataFrame(
                [{"servicio": k, "trenes": int(v.get("count", 0)), "retraso medio (min)": round(v.get("avg_delay", 0), 1)}
                 for k, v in by_service.items()]
            ).sort_values("trenes", ascending=False)
            st.dataframe(df, hide_index=True, width="stretch")
        render_incidents(api_get("/api/incidents", {"active_only": True}) or [])
    render_alerts(api_get("/api/alerts") or [])
    render_delays_table(api_get("/api/delays", {"since_minutes": 180}) or [], services)


# --------------------------------------------------------------------------- pestaña 2: consulta
def render_chat_meta(meta: dict[str, Any]) -> None:
    if meta.get("blocked"):
        st.warning(f"Petición bloqueada por un guardrail: {meta.get('guardrail_reason') or 'política de uso'}")
    citations = meta.get("citations") or []
    if citations:
        with st.expander(f"Citas ({len(citations)})"):
            for c in citations:
                st.markdown(f"- **{citation_label(c)}**")
                if c.get("snippet"):
                    st.caption(c["snippet"])
    bits = []
    if meta.get("tools_used"):
        bits.append("Herramientas: " + ", ".join(f"`{t}`" for t in meta["tools_used"]))
    if meta.get("latency_ms") is not None:
        ms = float(meta["latency_ms"])
        bits.append(f"Latencia: {ms:.0f} ms" if ms < 1000 else f"Latencia: {ms / 1000:.1f} s")
    if meta.get("mode"):
        bits.append(f"Modo: {meta['mode']}")
    if meta.get("agent"):
        bits.append(f"Agente: {meta['agent']}")
    if bits:
        st.caption(" · ".join(bits))


def tab_chat() -> None:
    st.caption("Pregunta en lenguaje natural por el estado de la red, trenes, incidencias o protocolos. " + DISCLAIMER)
    if "session_id" not in st.session_state:
        st.session_state["session_id"] = uuid.uuid4().hex
    messages: list[dict[str, Any]] = st.session_state.setdefault("messages", [])

    with st.expander("Preguntas de ejemplo", expanded=not messages):
        cols = st.columns(len(EXAMPLE_QUESTIONS))
        for i, q in enumerate(EXAMPLE_QUESTIONS):
            if cols[i].button(q, key=f"ej-{i}", width="stretch"):
                st.session_state["pending_prompt"] = q
    if messages and st.button("Nueva conversación"):
        st.session_state["messages"] = []
        st.session_state["session_id"] = uuid.uuid4().hex
        st.rerun()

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
        with st.spinner("Consultando a los agentes..."):
            resp = api_post("/api/chat", {"message": prompt, "session_id": st.session_state["session_id"]},
                            timeout=CHAT_TIMEOUT_S)
        if resp is None:
            content, meta = "No se pudo obtener respuesta de la API.", {}
        else:
            content, meta = resp.get("answer", ""), resp
        st.markdown(content)
        render_chat_meta(meta)
    messages.append({"role": "assistant", "content": content, "meta": meta})


# --------------------------------------------------------------------------- pestaña 3: monitorización
def tab_monitoring() -> None:
    c1, c2 = st.columns(2)
    c1.link_button("Abrir Grafana", GRAFANA_URL, width="stretch")
    c2.link_button("Abrir Prometheus", PROMETHEUS_URL, width="stretch")
    try:
        r = requests.get(f"{API_URL}/metrics", timeout=TIMEOUT_S)
        r.raise_for_status()
    except requests.RequestException as exc:
        st.error(f"No se pudo leer /metrics: {_describe_error(exc)}")
        return
    s = parse_metrics(r.text)
    st.caption("Valores acumulados desde el arranque de la API (para series temporales usa Grafana).")

    st.subheader("Sistema / API")
    req_total = total(s, "ccf_http_requests_total")
    err5 = total(s, "ccf_http_requests_total", where={"status": lambda v: v.startswith("5")})
    err4 = total(s, "ccf_http_requests_total", where={"status": lambda v: v.startswith("4")})
    m = st.columns(4)
    m[0].metric("Peticiones", int(req_total))
    m[1].metric("Errores 5xx", int(err5), f"{100 * err5 / req_total:.1f} %" if req_total else None,
                delta_color="inverse")
    m[2].metric("Errores 4xx", int(err4))
    lat = latency_table(s, "ccf_http_request_seconds", "path")
    all_lat = latency_table(s, "ccf_http_request_seconds")
    m[3].metric("Latencia p95 global", f"{all_lat[0]['p95_ms']:.0f} ms" if all_lat and all_lat[0]["p95_ms"] else "—")
    if lat:
        st.dataframe(pd.DataFrame(lat), hide_index=True, width="stretch")

    st.subheader("Modelo (Claude)")
    llm = sum_by(s, "ccf_llm_requests_total", "agent", "outcome")
    tokens = sum_by(s, "ccf_llm_tokens_total", "kind")
    m = st.columns(5)
    m[0].metric("Llamadas al modelo", int(sum(llm.values())))
    m[1].metric("Errores", int(sum(v for k, v in llm.items() if k[1] == "error")))
    m[2].metric("Refusals", int(sum(v for k, v in llm.items() if k[1] == "refusal")))
    m[3].metric("Tokens entrada", int(tokens.get(("input",), 0)))
    m[4].metric("Tokens salida", int(tokens.get(("output",), 0)))
    llm_lat = latency_table(s, "ccf_llm_request_seconds", "agent")
    if llm_lat:
        st.dataframe(pd.DataFrame(llm_lat), hide_index=True, width="stretch")
    if not llm:
        st.caption("Sin llamadas al modelo (¿modo offline sin ANTHROPIC_API_KEY?).")

    st.subheader("Agentes y guardrails")
    a, b = st.columns(2)
    tools = sum_by(s, "ccf_agent_tool_calls_total", "tool", "outcome")
    blocks = sum_by(s, "ccf_guardrail_blocks_total", "rule")
    with a:
        st.markdown("**Herramientas invocadas**")
        st.dataframe(pd.DataFrame([{"herramienta": k[0], "resultado": k[1], "llamadas": int(v)}
                                   for k, v in tools.items()]), hide_index=True, width="stretch")
    with b:
        st.markdown(f"**Bloqueos de guardrails** ({int(sum(blocks.values()))})")
        st.dataframe(pd.DataFrame([{"regla": k[0], "bloqueos": int(v)} for k, v in blocks.items()]),
                     hide_index=True, width="stretch")
    st.caption(f"Consultas RAG: {int(total(s, 'ccf_rag_queries_total'))}")

    st.subheader("Ingesta y dato de red")
    runs = sum_by(s, "ccf_ingest_runs_total", "source", "outcome")
    recs = sum_by(s, "ccf_ingest_records_total", "source", "kind")
    dropped = sum_by(s, "ccf_ingest_dropped_total", "source", "reason")
    m = st.columns(4)
    m[0].metric("Ingestas OK", int(sum(v for k, v in runs.items() if k[1] == "ok")))
    m[1].metric("Ingestas con error", int(sum(v for k, v in runs.items() if k[1] != "ok")))
    m[2].metric("Registros ingeridos", int(sum(recs.values())))
    m[3].metric("Registros descartados", int(sum(dropped.values())))
    if runs:
        st.dataframe(pd.DataFrame([{"fuente": k[0], "resultado": k[1], "ejecuciones": int(v)}
                                   for k, v in runs.items()]), hide_index=True, width="stretch")
    alerts_sev = sum_by(s, "ccf_network_active_alerts", "severity")
    if alerts_sev:
        st.markdown("**Alertas activas por severidad:** " + " · ".join(
            f"{severity_badge(k[0])} {int(v)}" for k, v in sorted(alerts_sev.items())))


# --------------------------------------------------------------------------- main
def main() -> None:
    st.set_page_config(page_title="Centro de control ferroviario", layout="wide")
    refresh, services = sidebar()
    st.title("Centro de control ferroviario asistido por IA")
    st.warning(DISCLAIMER)
    run_every = timedelta(seconds=refresh) if refresh else None

    t_net, t_chat, t_mon = st.tabs(["Estado de la red", "Consulta", "Monitorización"])
    with t_net:
        st.fragment(run_every=run_every)(tab_network)(services)
    with t_chat:
        tab_chat()
    with t_mon:
        st.fragment(run_every=run_every)(tab_monitoring)()


if __name__ == "__main__":
    main()
