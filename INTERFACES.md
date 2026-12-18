# Contratos entre módulos (léelo antes de tocar código)

Paquete Python `ccf` en `src/ccf`. Python 3.11+. Instalación editable: `pip install -e ".[dev]"`.
Tests con `pytest` desde la raíz (configurado `pythonpath = ["src"]`).

Ya existen y NO deben cambiar de forma incompatible:
- `ccf/domain/models.py`: modelos Pydantic (TrainPosition, DelayRecord, Incident, Alert, NetworkSnapshot, Citation, ChatRequest, ChatResponse...).
- `ccf/config.py`: `get_settings()` con toda la configuración (prefijo de entorno `CCF_`).
- `ccf/observability/metrics.py`: todas las métricas Prometheus. Usa estas; si necesitas otra, añádela ahí.

## Capa de datos (agente DATOS) — `ccf/data`, `ccf/analytics`
- `ccf.data.repository.Repository(db_path)` (SQLite, stdlib `sqlite3`, seguro para hilos con una conexión por llamada o lock):
  - `upsert_trains(list[TrainPosition])`, `add_delays(list[DelayRecord])`, `upsert_incidents(list[Incident])`, `replace_alerts(list[Alert])`
  - `get_trains(service_type: str|None=None, min_delay: float|None=None, limit: int=500) -> list[TrainPosition]` (solo circulaciones recientes)
  - `get_train(train_id_or_number: str) -> TrainPosition|None`
  - `get_delays(train_id: str|None=None, station: str|None=None, since_minutes: int=180) -> list[DelayRecord]`
  - `get_incidents(active_only: bool=True) -> list[Incident]`
  - `get_alerts() -> list[Alert]`
  - `get_snapshot() -> NetworkSnapshot`
  - `stations() -> list[Station]`
- `ccf.data.ingest.IngestService(repo, settings)`: `run_once() -> dict` (ingiere de todas las fuentes, limpia, guarda, ejecuta analítica, actualiza gauges) y `run_forever(stop_event)`.
  Modo `sample`/`auto`: si una fuente real falla, usa `ccf.data.sources.sample` (generador sintético realista y determinista con semilla) y marca `source="sample"`.
- `ccf.analytics.anomalies.detect_alerts(trains, delays, incidents, settings) -> list[Alert]` (función pura, fácil de testear).
- Helper para todos: `ccf.data.repository.get_repository()` (singleton con la ruta de settings).

## Capa de IA (agente IA) — `ccf/rag`, `ccf/agents`
- `ccf.rag.retriever.KnowledgeBase(dir)`: `search(query, k) -> list[Citation]`, `get_document(doc_id)`; singleton `get_knowledge_base()`.
- `ccf.agents.guardrails`: `check_input(text) -> GuardrailResult(allowed: bool, rule: str|None, message: str|None)` y `check_output(text, citations) -> str`.
- `ccf.agents.tools`: definiciones JSON de herramientas + `execute_tool(name, input, repo, kb) -> (str, is_error)`.
- `ccf.agents.orchestrator.Orchestrator(repo, kb, settings)`:
  - `chat(ChatRequest) -> ChatResponse` (agente de consulta en lenguaje natural)
  - `analyze_alerts() -> list[dict]` (agente monitor: explica cada alerta activa y propone acciones con citas a protocolos)
  Sin `ANTHROPIC_API_KEY` funciona en modo `offline` (respuesta determinista con herramientas + RAG, sin LLM), `mode="offline"`.

## Plataforma (agente PLATAFORMA) — `ccf/api`, `ui/`, `monitoring/`, Docker, CI
- `ccf.api.main:app` (FastAPI). Endpoints: `GET /health`, `GET /metrics`, `GET /api/snapshot`, `GET /api/trains`, `GET /api/trains/{id}`, `GET /api/delays`, `GET /api/incidents`, `GET /api/alerts`, `GET /api/alerts/analysis`, `POST /api/chat`, `GET /api/kb/search?q=`, `POST /api/ingest/run`.
  En el arranque lanza `IngestService.run_forever` en un hilo de fondo.
- `ui/app.py` (Streamlit) consume SOLO la API HTTP (`CCF_API_URL`).
