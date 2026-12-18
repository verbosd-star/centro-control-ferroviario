# Arranca la interfaz en http://localhost:8501 (la API debe estar levantada en otra ventana).
$ErrorActionPreference = "Stop"
if (-not $env:CCF_API_URL) { $env:CCF_API_URL = "http://127.0.0.1:8000" }
.\.venv\Scripts\python.exe -m streamlit run ui\app.py --server.headless true --server.port 8501
