# Centro de control ferroviario asistido por IA agéntica

Práctica universitaria: un **centro de control** para la red ferroviaria española que ingiere datos de
circulaciones, retrasos e incidencias, detecta anomalías y ofrece **agentes de IA** (Claude) que responden
preguntas en lenguaje natural y explican las alertas proponiendo acciones con **citas a protocolos**.

> **Aviso:** las recomendaciones de la IA requieren **validación humana**; los protocolos de la base de
> conocimiento son **ilustrativos** y no sustituyen a la normativa real de Adif/Renfe.

## Qué hace

- **Ingesta y limpieza** periódica de varias fuentes (posiciones, retrasos por estación, avisos), con caída
  automática a datos sintéticos realistas si una fuente falla.
- **Almacenamiento** en SQLite (fichero local, sin servidor).
- **Analítica de anomalías**: retrasos anómalos (z-score), propagación de retrasos, incidencias que afectan a
  varios servicios, congestión en estaciones y datos desactualizados.
- **Agentes** sobre Claude Opus 5.5 (SDK oficial `anthropic`):
  - *Agente de consulta*: responde en lenguaje natural usando herramientas (consultar trenes, retrasos,
    incidencias, alertas) y RAG sobre protocolos.
  - *Agente monitor*: explica cada alerta y propone acciones recomendadas con citas.
  - *Guardrails* de entrada (inyección de prompts, datos personales, órdenes operativas sobre la red, temas
    fuera de ámbito) y de salida (recomendaciones sin cita, aviso de validación humana).
- **API REST** (FastAPI) + **UI** (Streamlit con mapa pydeck) + **observabilidad** (Prometheus y Grafana).

## Arquitectura

```mermaid
flowchart LR
    subgraph Fuentes
        RD[RadarDeTrenes]
        TR[Trenalia]
        RF[Renfe Data<br/>GTFS-RT avisos]
        SM[Generador sintético<br/>modo sample]
    end
    subgraph Datos["ccf.data / ccf.analytics"]
        IN[IngestService<br/>ingesta + limpieza]
        DB[(SQLite)]
        AN[Analítica de anomalías<br/>detect_alerts]
    end
    subgraph IA["ccf.agents / ccf.rag"]
        GR[Guardrails]
        OR[Orchestrator]
        AQ[Agente de consulta]
        AM[Agente monitor]
        TO[Herramientas]
        KB[RAG<br/>base de conocimiento]
        LLM[Claude Opus 5.5<br/>SDK anthropic]
    end
    API[API FastAPI<br/>ccf.api]
    UI[UI Streamlit<br/>mapa, chat, monitorización]
    PR[Prometheus]
    GF[Grafana]

    RD & TR & RF & SM --> IN --> DB
    IN --> AN --> DB
    API --> GR --> OR
    OR --> AQ & AM
    AQ & AM --> TO --> DB
    AQ & AM --> KB
    AQ & AM --> LLM
    DB --> API
    UI -- HTTP --> API
    PR -- /metrics --> API
    GF --> PR
```

Flujo: las fuentes se ingieren cada `CCF_INGEST_INTERVAL_S` segundos en un hilo de fondo de la API; se limpian,
se guardan en SQLite y se recalculan las alertas. La API expone los datos y los agentes; la UI solo habla con la
API por HTTP. Todas las capas publican métricas Prometheus (`ccf.observability.metrics`) que Grafana visualiza.

## Estructura de carpetas

```
.
├── src/ccf/
│   ├── domain/models.py        # Modelos Pydantic compartidos (contrato entre capas)
│   ├── config.py               # Configuración (variables CCF_*)
│   ├── observability/metrics.py# Métricas Prometheus
│   ├── data/                   # Repositorio SQLite, ingesta, fuentes (live y sample), limpieza
│   ├── analytics/              # Detección de anomalías y alertas
│   ├── rag/                    # Base de conocimiento (protocolos .md) y recuperador
│   ├── agents/                 # Orquestador, agentes, herramientas, guardrails, prompts
│   └── api/                    # FastAPI: main.py (endpoints), deps.py (inyección), logging JSON
├── ui/                         # Streamlit: app.py (6 pestañas) y helpers.py (funciones puras)
├── .claude/agents/             # Agente diseñador de UX para Claude Code (disenador-ux.md)
├── monitoring/                 # prometheus.yml y aprovisionamiento de Grafana (datasource + dashboard)
├── infra/terraform/            # IaC con el proveedor Docker de Terraform
├── tests/                      # Pytest (API con dobles, datos, analítica, agentes, RAG)
├── Dockerfile                  # Imagen multi-stage (API y UI), usuario no root, healthcheck
├── docker-compose.yml          # api + ui + prometheus + grafana
├── .github/workflows/ci.yml    # Lint, tests con cobertura, build y publicación en GHCR
├── Makefile                    # Atajos (install, test, lint, run-api, run-ui, ingest, up, down)
└── .env.example                # Todas las variables de configuración
```

## Correspondencia con el enunciado

| Requisito | Dónde está |
|-----------|------------|
| Datos en tiempo real y/o locales, procesados y limpiados | `src/ccf/data/` (fuentes en `sources/`, limpieza en `cleaning.py`, ingesta en `ingest.py`, SQLite en `repository.py`) |
| Agentes con herramientas y guardrails | `src/ccf/agents/` (`orchestrator.py`, `tools.py`, `guardrails.py`) y `src/ccf/analytics/anomalies.py` |
| RAG con citas a la fuente | `src/ccf/rag/retriever.py` y protocolos en `src/ccf/rag/knowledge_base/` |
| UI con mapa, retrasos, incidencias, alertas y consulta en lenguaje natural | `ui/app.py` (Streamlit) sobre la API de `src/ccf/api/` |
| Monitorización del sistema y del dato | `src/ccf/observability/metrics.py`, `monitoring/` (Prometheus y Grafana) |
| Contenedores (opcional) | `Dockerfile`, `docker-compose.yml` |
| CI/CD e IaC (opcional) | `.github/workflows/ci.yml`, `infra/terraform/` |
| Pruebas | `tests/` (pytest, sin red ni clave) |

## Cómo ejecutar

### Con Docker (recomendado, un único comando)

```bash
cp .env.example .env          # opcional: añade ANTHROPIC_API_KEY
docker compose up --build     # o: make up
```

| Servicio   | URL                                   |
|------------|---------------------------------------|
| UI         | http://localhost:8501                 |
| API (docs) | http://localhost:8000/docs            |
| Prometheus | http://localhost:9090                 |
| Grafana    | http://localhost:3000 (dashboard «Centro de control ferroviario»; acceso anónimo de lectura, admin con `GRAFANA_ADMIN_PASSWORD`) |

Los datos SQLite y los de Grafana/Prometheus persisten en volúmenes Docker (`make down` los conserva;
`docker compose down -v` los borra). Requiere Docker Compose ≥ 2.24 (`env_file` opcional).

### En local (Python 3.11+)

```bash
python -m venv .venv && source .venv/bin/activate
make install                  # pip install -e ".[ui,dev]" y crea .env
make run-api                  # http://localhost:8000  (hace una ingesta inicial y luego periódica)
make run-ui                   # en otra terminal: http://localhost:8501
make ingest                   # ingesta puntual por línea de comandos
```

### En Windows sin Docker (PowerShell)

`make` no existe en Windows, así que hay scripts equivalentes en `scripts/windows/`. Desde la raíz del proyecto:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\instalar.ps1   # crea .venv e instala con los extras [ui,dev]
powershell -ExecutionPolicy Bypass -File scripts\windows\api.ps1        # ventana 1: API en http://localhost:8000
powershell -ExecutionPolicy Bypass -File scripts\windows\ui.ps1         # ventana 2: UI en http://localhost:8501
```

Si la interfaz no aparece en el 8501, comprueba lo siguiente:
- Streamlit está instalado: hace falta `pip install -e ".[ui,dev]"`; con `pip install -e .` a secas no se instala.
- La consola de Streamlit no está esperando un email: `.streamlit/config.toml` lo evita con `headless = true`,
  pero solo si lanzas el comando desde la raíz del proyecto.
- La API está levantada antes que la UI (si no, la UI carga pero muestra «la API no responde»).

### Demo pública en Hugging Face Spaces (opcional)

`deploy/huggingface/` contiene lo necesario para publicar la app como Space de tipo Docker: API y UI en
un solo contenedor, con la UI en el puerto 7860. Crea un Space con SDK **Docker** y sube a su raíz
`deploy/huggingface/Dockerfile` y `deploy/huggingface/README.md`; el Space descarga este repositorio al
construirse. Sin el secreto `ANTHROPIC_API_KEY` la consulta IA va en modo offline; con él, las consultas
se limitan a 6 por minuto (`CCF_CHAT_RATE_LIMIT_PER_MIN`). Grafana y Prometheus no se incluyen.

El mismo contenedor se despliega en **Render** con el blueprint `render.yaml` (plan gratuito; la app se
duerme tras 15 min sin uso).

### Despliegue con Terraform (opcional)

`infra/terraform/` declara la misma topología con el proveedor `kreuzwerker/docker` (red, volúmenes y los
cuatro contenedores). Puede apuntar al Docker local o a un servidor remoto (`docker_host = "ssh://..."`) usando
la imagen publicada en GHCR por la CI (`build_local = false`).

```bash
cd infra/terraform
export TF_VAR_grafana_admin_password='...'
export TF_VAR_anthropic_api_key='...'     # opcional
terraform init && terraform apply
```

Las claves nunca están en el código: llegan como variables `sensitive` (ver `terraform.tfvars.example`).

## Configuración

Todo se configura con variables de entorno o `.env` (ver [.env.example](.env.example)); prefijo `CCF_`.

| Variable | Por defecto | Descripción |
|---|---|---|
| `ANTHROPIC_API_KEY` | *(vacía)* | Clave de Anthropic. Vacía = modo offline |
| `CCF_LLM_MODEL` | `claude-opus-5-5` | Modelo de Claude |
| `CCF_LLM_EFFORT` / `CCF_LLM_MAX_TOKENS` | `low` / `4000` | Esfuerzo y tokens máximos de respuesta |
| `CCF_DATA_MODE` | `auto` | `live`, `sample` o `auto` |
| `CCF_DB_PATH` | `data/ccf.sqlite3` | Ruta de la base de datos SQLite |
| `CCF_INGEST_INTERVAL_S` | `60` | Periodo de ingesta |
| `CCF_DELAY_THRESHOLD_MIN` | `5` | Minutos a partir de los cuales un tren cuenta como retrasado |
| `CCF_ANOMALY_ZSCORE`, `CCF_ANOMALY_MIN_DELAY_MIN`, `CCF_MULTI_SERVICE_MIN`, `CCF_STALE_DATA_S` | | Umbrales de la analítica |
| `CCF_API_KEY` | *(vacía)* | Si se define, `/api/chat`, `/api/alerts/analysis` y `/api/ingest/run` exigen `X-API-Key` |
| `CCF_CORS_ORIGINS` | `*` | Orígenes CORS permitidos (separados por comas) |
| `CCF_CHAT_RATE_LIMIT_PER_MIN` | `20` | Límite de consultas al chat por minuto e IP |
| `CCF_ALERTS_ANALYSIS_TTL_S` | `60` | Caché del análisis de alertas (evita llamadas repetidas al LLM) |
| `CCF_API_URL` | `http://localhost:8000` | URL de la API que usa la UI |
| `CCF_DISABLE_BACKGROUND_INGEST` | `0` | `1` desactiva la ingesta en segundo plano (tests) |
| `CCF_LOG_LEVEL` | `INFO` | Nivel de log (salida JSON estructurada) |

### Credenciales de Claude

El modelo es **Claude Opus 5.5** (`claude-opus-5-5`) a través del SDK oficial `anthropic`. Dos opciones:

1. Variable de entorno `ANTHROPIC_API_KEY` (en `.env`, o `TF_VAR_anthropic_api_key` con Terraform).
2. En local, `ant auth login` para usar las credenciales del CLI.

### Modos de datos

- **live**: solo fuentes reales. Si fallan, no hay datos nuevos (y salta la alerta de datos desactualizados).
- **sample**: generador sintético realista y determinista (semilla fija) con trenes, retrasos e incidencias
  sobre estaciones reales. Ideal para demos y para CI.
- **auto** (por defecto): intenta las fuentes reales y, si una falla, usa datos sintéticos para esa fuente.

La UI muestra siempre el modo (en vivo / datos sintéticos) y la antigüedad del dato.

### Modo offline (sin clave)

Sin `ANTHROPIC_API_KEY` todo funciona: los agentes ejecutan las mismas herramientas y la búsqueda RAG y
componen una respuesta determinista (`mode="offline"`), sin llamar al modelo. Útil para desarrollar, para la
CI y para evaluar sin coste.

## Endpoints

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/health` | Estado del servicio (usado por el healthcheck) |
| GET | `/metrics` | Métricas Prometheus |
| GET | `/api/snapshot` | KPIs de la red (trenes, retrasados, medio, p90, incidencias, alertas, antigüedad, modo) |
| GET | `/api/trains?service_type=&min_delay=&limit=` | Circulaciones recientes |
| GET | `/api/trains/{id}` | Una circulación por id o número (404 si no existe) |
| GET | `/api/stations` | Estaciones con coordenadas (para el mapa) |
| GET | `/api/delays?train_id=&station=&since_minutes=` | Observaciones de retraso |
| GET | `/api/incidents?active_only=` | Incidencias |
| GET | `/api/alerts` | Alertas activas |
| GET | `/api/alerts/analysis?refresh=` | Análisis del agente monitor (caché 60 s) · requiere `X-API-Key` si está configurada |
| POST | `/api/chat` | `{"message": "...", "session_id": "..."}` → respuesta con citas, herramientas, guardrail y latencia · `X-API-Key` + rate limit |
| GET | `/api/kb/search?q=&k=` | Búsqueda en la base de conocimiento |
| POST | `/api/ingest/run` | Ingesta inmediata · `X-API-Key` si está configurada |

Los errores se devuelven como JSON `{"error": "<código>", "detail": "<mensaje>"}` (422 incluye `errors`,
429 incluye cabecera `Retry-After`, 503 si un componente no está disponible). Cada respuesta lleva
`X-Request-ID`. Ejemplo:

```bash
curl -s localhost:8000/api/trains -G -d service_type=AVE -d min_delay=15 | jq '.[0]'
curl -s localhost:8000/api/chat -H 'Content-Type: application/json' \
     -d '{"message":"¿Qué trenes AVE llevan más de 15 minutos de retraso?"}' | jq
```

## Interfaz

Diseñada para un operador que vigila la red durante horas: lo urgente arriba y las listas largas filtradas.

- **Cabecera fija**: estado del dato (en vivo / sintético y antigüedad, en rojo si está desactualizado) y cinco
  indicadores: trenes en circulación, con retraso (y %), retraso medio, alertas críticas y altas, incidencias.
- **Panorama**: mapa de España con trenes coloreados por retraso (verde < 5, amarillo 5-15, naranja 15-30,
  rojo > 30 min), filtro por banda de retraso y leyenda bajo el mapa; al lado, «Requiere atención» con las
  alertas críticas y altas, y la tabla por tipo de servicio con el % de trenes retrasados.
- **Alertas**: con datos reales hay ~100-150, así que se muestran en tabla, ordenadas por gravedad y filtradas
  por defecto a críticas y altas. Filtros por severidad (con recuento), tipo y texto libre. Al seleccionar una
  fila se ve el detalle con sus métricas en lenguaje claro y, tras pulsar **«Analizar alertas con IA»**, la
  explicación, las acciones recomendadas y los protocolos citados.
- **Incidencias**: misma mecánica (severidad, categoría, búsqueda) y texto completo al seleccionar una fila,
  sin repetir el título cuando la descripción lo duplica.
- **Retrasos**: llegadas con demora de las últimas 3 h, con retraso mínimo ajustable, búsqueda por tren o
  estación y una fila por tren (la peor observación) para no repetir datos de varias fuentes.
- **Consulta IA**: chat con historial por sesión, preguntas de ejemplo, fuentes citadas, herramientas usadas,
  latencia, modo y aviso si un guardrail bloqueó la petición.
- **Monitorización**: lectura de `/metrics` (peticiones, latencias p50/p95, errores, llamadas y tokens del
  modelo, rechazos, herramientas, bloqueos de guardrails, ingestas) y enlaces a Grafana/Prometheus.
- Barra lateral: filtro por tipo de servicio, actualización automática, botón «Actualizar ahora» y fuentes.
  Si la API no responde, la UI lo dice en una sola pantalla con el comando para arrancarla.

### Agente diseñador de UX

`.claude/agents/disenador-ux.md` define un subagente de Claude Code especializado en la experiencia de usuario
de esta interfaz: conoce sus límites (solo `ui/`, la UI habla únicamente con la API, lógica pura en
`helpers.py` con tests), sus principios (lo urgente primero, listas largas bajo control, color siempre con
texto, Windows) y su forma de trabajar (probar con datos reales, `pytest` y `ruff` tras cada cambio).
Para usarlo, abre Claude Code en la carpeta del proyecto y pide, por ejemplo:
«usa el agente disenador-ux para revisar la pestaña de alertas».

## Observabilidad

- Logs estructurados JSON (una línea por evento, con `request_id`, ruta, estado y duración).
- Métricas Prometheus etiquetadas por **plantilla de ruta** (`/api/trains/{train_id}`), no por URL, para no
  disparar la cardinalidad.
- Dashboard de Grafana aprovisionado con cuatro bloques: dato de red, sistema (req/s, latencia p50/p95,
  errores 5xx), modelo (llamadas, latencia, tokens, refusals) y agentes (herramientas, guardrails, RAG).

## Pruebas y calidad

```bash
make test        # pytest (CCF_DISABLE_BACKGROUND_INGEST=1)
make cov         # con cobertura
make lint        # ruff
```

Los tests de la API (`tests/test_api_*.py`) usan `TestClient` y sustituyen repositorio, orquestador e ingesta
por dobles mediante `app.dependency_overrides`: no necesitan red, base de datos ni clave de Anthropic.

La CI (`.github/workflows/ci.yml`) ejecuta ruff y pytest con cobertura en Python 3.11 y 3.12, valida los
YAML/JSON de monitorización, construye la imagen Docker (con *smoke test* en PR) y, en cada push a `main`,
la publica en GHCR (`ghcr.io/<usuario>/<repo>`) usando `GITHUB_TOKEN`.

## Fuentes de datos y atribución

- **RadarDeTrenes** (`https://radardetrenes.com/api/v1`): posiciones de la flota (`/fleet`), tableros de
  estación (`/stations/{code}/board-renfe`) y puntualidad (`/stats/punctuality`). Condición de uso: mantener la
  atribución a **Renfe y ADIF** y citar a RadarDeTrenes como intermediario. Cuotas: 10/min en `/fleet`,
  40/min en tableros y 30/min en estadísticas; la ingesta por defecto (cada 60 s) hace 1 + 6 + 1 peticiones.
- **Trenalia** (`https://trenalia.org/api/v1`): trenes, incidencias y estaciones. Límite de 120 peticiones por
  minuto; cada respuesta trae un campo `attribution` que debe citarse («Elaboración: Trenalia»). Uso informativo,
  no apto para la seguridad ferroviaria.
- **Renfe Data** (`https://gtfsrt.renfe.com/alerts.json`): avisos de Cercanías en GTFS-RT (JSON).
- Proyecto **inspirado en [Trenes.pro](https://trenes.pro)**.

La interfaz muestra esta atribución en la barra lateral. El cliente se identifica con `User-Agent`
(`CCF_USER_AGENT`) y consulta a intervalos moderados. Los formatos de las tres APIs se verificaron contra
respuestas reales el 18-12-2026 (`tests/test_data_real_formats.py`). Este proyecto es académico y no está
afiliado a ninguna de las fuentes.

## Limitaciones

- Las APIs no oficiales pueden cambiar o no estar disponibles; por eso existe el modo `auto`/`sample`.
- SQLite y el rate limit/caché en memoria están pensados para **una única réplica**; para escalar
  horizontalmente harían falta una base de datos de servidor y Redis o similar.
- La base de conocimiento contiene **protocolos ilustrativos**, no la normativa oficial.
- Los agentes **no ejecutan acciones** sobre la red: solo informan y recomiendan; toda decisión requiere
  validación humana.
- La analítica es estadística sencilla (z-score, umbrales), no un modelo predictivo.

## Nota sobre la entrega

Este README documenta el código. El **documento explicativo de la entrega** (memoria de la práctica) lo
redacta el alumno.
