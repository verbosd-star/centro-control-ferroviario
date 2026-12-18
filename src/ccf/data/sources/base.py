"""Piezas comunes de las fuentes: el lote de datos que devuelven y el cliente HTTP base."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from ccf.config import Settings
from ccf.domain.models import DelayRecord, Incident, Station, TrainPosition


@dataclass
class SourceBatch:
    """Resultado de consultar una fuente: modelos de dominio ya parseados."""
    source: str
    trains: list[TrainPosition] = field(default_factory=list)
    delays: list[DelayRecord] = field(default_factory=list)
    incidents: list[Incident] = field(default_factory=list)
    stations: list[Station] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)      # p. ej. puntualidad agregada
    errors: list[str] = field(default_factory=list)          # errores parciales no fatales

    def counts(self) -> dict[str, int]:
        return {
            "trains": len(self.trains),
            "delays": len(self.delays),
            "incidents": len(self.incidents),
            "stations": len(self.stations),
        }


class SourceError(RuntimeError):
    """Fallo total de una fuente (red, HTTP, JSON inválido)."""


class HttpSource:
    """Cliente HTTP base: timeout y User-Agent desde settings; sin claves ni secretos."""

    name: str = "http"

    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        self.settings = settings
        self._client = client

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.settings.http_timeout_s,
            headers={"User-Agent": self.settings.user_agent, "Accept": "application/json"},
            follow_redirects=True,
        )

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """GET que devuelve JSON o lanza ``SourceError`` con un mensaje legible."""
        client = self._client or self._new_client()
        try:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as exc:
            raise SourceError(f"{self.name}: HTTP {exc.response.status_code} en {url}") from exc
        except httpx.HTTPError as exc:
            raise SourceError(f"{self.name}: error de red en {url}: {exc.__class__.__name__}") from exc
        except ValueError as exc:
            raise SourceError(f"{self.name}: respuesta no JSON en {url}") from exc
        finally:
            if self._client is None:
                client.close()

    def fetch(self) -> SourceBatch:  # pragma: no cover - interfaz
        raise NotImplementedError
