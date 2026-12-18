"""Métricas Prometheus compartidas. Todos los módulos importan de aquí para no duplicar nombres."""
from prometheus_client import Counter, Gauge, Histogram

# --- Sistema / API ---
HTTP_REQUESTS = Counter("ccf_http_requests_total", "Peticiones HTTP a la API", ["method", "path", "status"])
HTTP_LATENCY = Histogram("ccf_http_request_seconds", "Latencia de la API", ["method", "path"])

# --- Modelo / agentes ---
LLM_REQUESTS = Counter("ccf_llm_requests_total", "Llamadas al modelo", ["agent", "outcome"])  # outcome: ok|error|refusal
LLM_LATENCY = Histogram("ccf_llm_request_seconds", "Latencia de cada llamada al modelo", ["agent"],
                        buckets=(0.5, 1, 2, 4, 8, 16, 32, 64))
LLM_TOKENS = Counter("ccf_llm_tokens_total", "Tokens consumidos", ["agent", "kind"])  # kind: input|output|cache_read
AGENT_TOOL_CALLS = Counter("ccf_agent_tool_calls_total", "Herramientas invocadas por los agentes", ["tool", "outcome"])
GUARDRAIL_BLOCKS = Counter("ccf_guardrail_blocks_total", "Peticiones bloqueadas por guardrails", ["rule"])
RAG_QUERIES = Counter("ccf_rag_queries_total", "Consultas a la base de conocimiento")
RAG_TOP_SCORE = Histogram("ccf_rag_top_score", "Puntuación del mejor fragmento recuperado",
                          buckets=(0, 1, 2, 4, 6, 8, 12, 16, 24))

# --- Ingesta y dato de red ---
INGEST_RUNS = Counter("ccf_ingest_runs_total", "Ejecuciones de ingesta", ["source", "outcome"])
INGEST_LATENCY = Histogram("ccf_ingest_seconds", "Duración de la ingesta por fuente", ["source"])
INGEST_RECORDS = Counter("ccf_ingest_records_total", "Registros ingeridos", ["source", "kind"])
INGEST_DROPPED = Counter("ccf_ingest_dropped_total", "Registros descartados en limpieza", ["source", "reason"])
NET_TRAINS = Gauge("ccf_network_trains_running", "Trenes en circulación")
NET_DELAYED = Gauge("ccf_network_trains_delayed", "Trenes con retraso >= umbral")
NET_AVG_DELAY = Gauge("ccf_network_avg_delay_minutes", "Retraso medio (min)")
NET_P90_DELAY = Gauge("ccf_network_p90_delay_minutes", "Percentil 90 de retraso (min)")
NET_INCIDENTS = Gauge("ccf_network_active_incidents", "Incidencias activas")
NET_ALERTS = Gauge("ccf_network_active_alerts", "Alertas activas", ["severity"])
NET_DATA_AGE = Gauge("ccf_network_data_age_seconds", "Antigüedad del dato más reciente")
