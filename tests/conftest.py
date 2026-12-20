"""Configuración común de pytest."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _sin_clave_real(monkeypatch: pytest.MonkeyPatch) -> None:
    """Los tests nunca usan una clave real: get_settings() copia el .env local al entorno al arrancar."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
