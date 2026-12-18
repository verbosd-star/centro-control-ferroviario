# Instala la app en Windows (PowerShell). Ejecutar desde la raíz del proyecto:
#   powershell -ExecutionPolicy Bypass -File scripts\windows\instalar.ps1
$ErrorActionPreference = "Stop"
if (-not (Test-Path ".venv")) { py -3 -m venv .venv }
.\.venv\Scripts\python.exe -m pip install --upgrade pip
# Importante: los extras [ui] instalan Streamlit; sin ellos la interfaz no arranca.
.\.venv\Scripts\python.exe -m pip install -e ".[ui,dev]"
if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env" }
Write-Host "Listo. Arranca la API con scripts\windows\api.ps1 y la UI con scripts\windows\ui.ps1 (en otra ventana)."
