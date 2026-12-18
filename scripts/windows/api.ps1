# Arranca la API en http://localhost:8000 (docs en /docs).
$ErrorActionPreference = "Stop"
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m uvicorn ccf.api.main:app --host 127.0.0.1 --port 8000
