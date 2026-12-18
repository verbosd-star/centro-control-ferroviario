# Ejecuta una ingesta puntual y muestra el resumen (modo: auto, live o sample).
param([string]$Modo = "auto")
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m ccf.data.ingest --once --mode $Modo
