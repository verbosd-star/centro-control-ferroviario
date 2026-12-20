#!/bin/sh
# Arranque para Hugging Face Spaces: un solo contenedor y un solo puerto público (7860).
# La API queda interna en 127.0.0.1:8000 y la UI de Streamlit se publica en 7860.
set -e
uvicorn ccf.api.main:app --host 127.0.0.1 --port 8000 &
# Espera a que la API responda antes de abrir la UI (máx. ~60 s).
python - <<'PY'
import time, urllib.request
for _ in range(60):
    try:
        urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=2)
        break
    except Exception:
        time.sleep(1)
PY
exec streamlit run ui/app.py --server.port=7860 --server.address=0.0.0.0 --server.headless=true \
  --server.enableCORS=false --server.enableXsrfProtection=false
