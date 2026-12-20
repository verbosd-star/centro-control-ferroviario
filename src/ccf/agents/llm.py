"""Bucle agéntico MANUAL sobre la Messages API del SDK oficial ``anthropic``.

Elegimos el bucle manual (frente al *tool runner* del SDK u otros frameworks) porque necesitamos
controlar en cada paso: guardrails, métricas Prometheus, límite de pasos y recogida de citas.

Reglas del API que se respetan aquí (modelo ``claude-opus-5-5`` por defecto):
  * No se envía ``thinking`` (el pensamiento adaptativo está siempre activo; desactivarlo da 400).
    La profundidad se controla con ``output_config={"effort": ...}``. Sin temperature/top_p.
  * ``tool_choice`` se deja en ``auto`` (forzar "any"/"tool" da 400); se guía con el prompt.
  * ``betas=["server-side-fallback-2026-07-01"]`` + ``fallbacks="default"``: si el modelo rechaza por
    política, el servidor reintenta con otro modelo dentro de la misma llamada.
  * Siempre se mira ``stop_reason`` antes de leer el contenido.
  * El turno del asistente se añade al historial TAL CUAL (``response.content``, con bloques
    thinking incluidos) y todos los ``tool_result`` de un turno van en UN único mensaje ``user``.
  * Prompt caching: el system es una lista de bloques con ``cache_control`` en el último bloque
    estable (cachea herramientas + system). Nada variable en el system.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import anthropic

from ccf.agents.tools import TOOLS, ToolOutcome
from ccf.config import Settings
from ccf.domain.models import Citation
from ccf.observability.metrics import LLM_LATENCY, LLM_REQUESTS, LLM_TOKENS

FALLBACK_BETA = "server-side-fallback-2026-07-01"

log = logging.getLogger(__name__)

REFUSAL_ANSWER = (
    "No puedo responder a esta petición. Puedo ayudarte con el estado de la red ferroviaria, "
    "retrasos, incidencias, alertas y protocolos de actuación."
)
MAX_TOKENS_NOTE = "Aviso: la respuesta se ha cortado por longitud; reformula la consulta de forma más concreta."
MAX_STEPS_NOTE = ("Aviso: se alcanzó el límite de pasos del agente antes de completar el análisis; "
                  "la respuesta puede estar incompleta.")

ToolExecutor = Callable[[str, dict[str, Any]], ToolOutcome]


class LLMError(Exception):
    """Fallo al llamar al modelo. ``kind``: rate_limit | api_status | connection."""

    def __init__(self, kind: str, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


@dataclass
class AgentRun:
    """Resultado de una ejecución completa del bucle."""
    text: str
    stop_reason: str | None
    steps: int = 0
    tools_used: list[str] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    refused: bool = False
    truncated: bool = False
    hit_step_limit: bool = False


def system_blocks(prompt: str) -> list[dict[str, Any]]:
    """System como lista de bloques; ``cache_control`` en el último bloque estable."""
    return [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}]


def api_error_detail(exc: anthropic.APIStatusError) -> str:
    """Mensaje legible de un error del API (``error.message`` del cuerpo JSON, si lo hay)."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            kind = err.get("type")
            return f"{kind}: {err['message']}" if kind else str(err["message"])
        if body.get("message"):
            return str(body["message"])
    message = getattr(exc, "message", None) or str(exc)
    return str(message)


def extract_text(content: Any) -> str:
    """Concatena solo los bloques de tipo ``text`` (ignora thinking, tool_use, fallback...)."""
    parts = [getattr(b, "text", "") for b in (content or []) if getattr(b, "type", None) == "text"]
    return "\n".join(p for p in parts if p).strip()


class LLMAgentLoop:
    """Encapsula el cliente, la llamada con métricas y el bucle de herramientas."""

    def __init__(self, client: Any, settings: Settings, tools: list[dict[str, Any]] | None = None) -> None:
        self.client = client
        self.settings = settings
        self.tools = tools if tools is not None else TOOLS
        # Los fallbacks del servidor son una beta: si la cuenta no la admite (400), se desactivan.
        self.use_fallbacks = settings.llm_fallbacks

    # -- una llamada --------------------------------------------------------
    def create(self, agent: str, system: str, messages: list[dict[str, Any]]) -> Any:
        """Una petición al modelo con métricas y cadena de errores específica."""
        start = time.perf_counter()
        try:
            try:
                response = self._send(system, messages)
            except anthropic.BadRequestError as exc:
                if not self.use_fallbacks:
                    raise
                # Reintento único sin la beta de fallbacks (p. ej. cuenta sin acceso a esa beta).
                log.warning("El API rechazó la petición con fallbacks (%s); se reintenta sin ellos.",
                            api_error_detail(exc))
                self.use_fallbacks = False
                try:
                    response = self._send(system, messages)
                except anthropic.APIStatusError:
                    self.use_fallbacks = True  # el problema no eran los fallbacks: se mantienen
                    raise
                log.warning("Sin fallbacks sí funciona: se desactivan para el resto de la sesión.")
        except anthropic.RateLimitError as exc:
            LLM_REQUESTS.labels(agent=agent, outcome="error").inc()
            raise LLMError("rate_limit", "Límite de peticiones del modelo alcanzado.", 429) from exc
        except anthropic.APIStatusError as exc:
            LLM_REQUESTS.labels(agent=agent, outcome="error").inc()
            detail = api_error_detail(exc)
            log.error("Error del API del modelo (%s): %s", exc.status_code, detail)
            raise LLMError("api_status", f"Error del API del modelo ({exc.status_code}): {detail}",
                           exc.status_code) from exc
        except anthropic.APIConnectionError as exc:
            LLM_REQUESTS.labels(agent=agent, outcome="error").inc()
            raise LLMError("connection", "No se pudo conectar con el API del modelo.") from exc
        finally:
            LLM_LATENCY.labels(agent=agent).observe(time.perf_counter() - start)

        outcome = "refusal" if getattr(response, "stop_reason", None) == "refusal" else "ok"
        LLM_REQUESTS.labels(agent=agent, outcome=outcome).inc()
        usage = getattr(response, "usage", None)
        if usage is not None:
            for kind, attr in (("input", "input_tokens"), ("output", "output_tokens"),
                               ("cache_read", "cache_read_input_tokens")):
                value = getattr(usage, attr, None) or 0
                if value:
                    LLM_TOKENS.labels(agent=agent, kind=kind).inc(value)
        return response

    def _send(self, system: str, messages: list[dict[str, Any]]) -> Any:
        params: dict[str, Any] = {
            "model": self.settings.llm_model,
            "max_tokens": self.settings.llm_max_tokens,
            "system": system_blocks(system),
            "tools": self.tools,
            "messages": messages,
            "output_config": {"effort": self.settings.llm_effort},
        }
        if self.use_fallbacks:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return self.client.beta.messages.create(**params)

    # -- bucle --------------------------------------------------------------
    def run(self, agent: str, system: str, messages: list[dict[str, Any]],
            execute: ToolExecutor) -> AgentRun:
        """Ejecuta el bucle hasta ``end_turn`` (o límite de pasos). ``messages`` se amplía in situ."""
        run = AgentRun(text="", stop_reason=None)
        max_steps = max(1, self.settings.agent_max_steps)
        while run.steps < max_steps:
            run.steps += 1
            response = self.create(agent, system, messages)
            stop = getattr(response, "stop_reason", None)
            run.stop_reason = stop

            if stop == "refusal":
                # Con fallbacks="default" el servidor ya reintentó: si llega aquí, toda la cadena rechazó.
                run.refused = True
                run.text = REFUSAL_ANSWER
                return run

            # El turno del asistente se guarda TAL CUAL (incluidos bloques thinking).
            messages.append({"role": "assistant", "content": response.content})

            if stop == "pause_turn":
                continue  # reenviar para que el modelo continúe su turno

            if stop == "tool_use":
                results: list[dict[str, Any]] = []
                for block in response.content:
                    if getattr(block, "type", None) != "tool_use":
                        continue
                    outcome = execute(block.name, dict(block.input or {}))
                    run.tools_used.append(block.name)
                    run.citations.extend(outcome.citations)
                    result: dict[str, Any] = {"type": "tool_result", "tool_use_id": block.id,
                                              "content": outcome.content}
                    if outcome.is_error:
                        result["is_error"] = True
                    results.append(result)
                # Todos los resultados del turno en un único mensaje user.
                messages.append({"role": "user", "content": results})
                continue

            run.text = extract_text(response.content)
            if stop == "max_tokens":
                run.truncated = True
                run.text = f"{run.text}\n\n{MAX_TOKENS_NOTE}".strip()
            return run

        run.hit_step_limit = True
        run.text = MAX_STEPS_NOTE
        return run
