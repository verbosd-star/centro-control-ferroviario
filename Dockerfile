# syntax=docker/dockerfile:1
# Imagen única para la API (FastAPI) y la UI (Streamlit) del centro de control ferroviario.
# Multi-stage: la etapa "builder" instala dependencias en un virtualenv; la final solo copia
# el virtualenv y el código, y se ejecuta con un usuario sin privilegios.

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------- builder
FROM python:${PYTHON_VERSION}-slim AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# Solo pyproject primero: la capa de dependencias se cachea mientras no cambien.
COPY pyproject.toml ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; \
print('\n'.join(p['dependencies'] + p.get('optional-dependencies', {}).get('ui', [])))" > requirements.txt \
 && cat requirements.txt
RUN pip install -r requirements.txt

# ---------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim AS runtime
LABEL org.opencontainers.image.title="centro-control-ferroviario" \
      org.opencontainers.image.description="Centro de control ferroviario asistido por IA agéntica" \
      org.opencontainers.image.licenses="MIT"
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    CCF_DB_PATH=/app/data/ccf.sqlite3 \
    CCF_KNOWLEDGE_BASE_DIR=/app/src/ccf/rag/knowledge_base \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_SERVER_HEADLESS=true

RUN groupadd --system --gid 10001 ccf \
 && useradd --system --uid 10001 --gid ccf --home-dir /app --shell /usr/sbin/nologin ccf

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY --chown=ccf:ccf pyproject.toml ./
COPY --chown=ccf:ccf src ./src
COPY --chown=ccf:ccf ui ./ui
RUN mkdir -p /app/data && chown -R ccf:ccf /app/data

USER ccf
EXPOSE 8000 8501
VOLUME ["/app/data"]

# Healthcheck de la API (la UI lo sustituye en docker-compose). Sin curl: se usa Python.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "ccf.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
