# Atajos de desarrollo del centro de control ferroviario.
PYTHON ?= python
API_HOST ?= 0.0.0.0
API_PORT ?= 8000
UI_PORT ?= 8501
export PYTHONPATH := src

.PHONY: help install test cov lint format run-api run-ui ingest up down logs clean

help:  ## Muestra esta ayuda
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

install:  ## Instala el paquete en modo editable con extras de UI y desarrollo
	$(PYTHON) -m pip install -e ".[ui,dev]"
	@test -f .env || cp .env.example .env

test:  ## Ejecuta los tests (sin ingesta en segundo plano)
	CCF_DISABLE_BACKGROUND_INGEST=1 $(PYTHON) -m pytest tests -q

cov:  ## Tests con informe de cobertura
	CCF_DISABLE_BACKGROUND_INGEST=1 $(PYTHON) -m pytest tests -q --cov=ccf --cov-report=term-missing

lint:  ## Análisis estático con ruff
	$(PYTHON) -m ruff check src ui tests

format:  ## Formatea y corrige automáticamente con ruff
	$(PYTHON) -m ruff check --fix src ui tests
	$(PYTHON) -m ruff format src ui tests

run-api:  ## Arranca la API en local con recarga
	$(PYTHON) -m uvicorn ccf.api.main:app --reload --host $(API_HOST) --port $(API_PORT)

run-ui:  ## Arranca la UI de Streamlit (requiere la API levantada)
	$(PYTHON) -m streamlit run ui/app.py --server.port $(UI_PORT)

ingest:  ## Ejecuta una ingesta puntual de todas las fuentes y muestra el resumen
	$(PYTHON) -c "from ccf.config import get_settings; from ccf.data.repository import get_repository; \
	from ccf.data.ingest import IngestService; import json; \
	print(json.dumps(IngestService(get_repository(), get_settings()).run_once(), indent=2, default=str))"

up:  ## Levanta API, UI, Prometheus y Grafana con Docker
	docker compose up --build -d
	@echo "API http://localhost:8000/docs | UI http://localhost:8501 | Grafana http://localhost:3000 | Prometheus http://localhost:9090"

down:  ## Para los contenedores (los volúmenes se conservan)
	docker compose down

logs:  ## Sigue los logs de los contenedores
	docker compose logs -f --tail=100

clean:  ## Borra cachés locales
	rm -rf .pytest_cache .ruff_cache .coverage coverage.xml htmlcov
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
