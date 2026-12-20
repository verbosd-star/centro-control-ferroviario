# Dockerfile del Space de Hugging Face (SDK "docker").
# Copia este fichero y README.md (de esta misma carpeta) a la raíz del Space: el Space descarga
# el código de GitHub al construirse, así que no hay que subir nada más.
FROM python:3.12-slim

ARG REPO=https://github.com/verbosd-star/centro-control-ferroviario
ARG REF=main

RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

# Spaces ejecuta el contenedor con el usuario 1000.
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/home/user/app/src \
    CCF_DB_PATH=/home/user/app/data/ccf.sqlite3 \
    CCF_API_URL=http://127.0.0.1:8000 \
    CCF_GRAFANA_URL= \
    CCF_PROMETHEUS_URL= \
    CCF_CHAT_RATE_LIMIT_PER_MIN=6 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false
WORKDIR /home/user/app

RUN git clone --depth 1 --branch ${REF} ${REPO} . \
 && mkdir -p data \
 && pip install --no-cache-dir --user ".[ui]"

EXPOSE 7860
CMD ["sh", "deploy/huggingface/start.sh"]
