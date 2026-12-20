"""Tests del bucle agéntico con un cliente LLM falso (sin red ni clave)."""
from __future__ import annotations

import anthropic
import httpx2
import pytest
from conftest_ai import (
    FakeLLMClient,
    FakeRepository,
    make_response,
    text_block,
    thinking_block,
    tool_use_block,
)

from ccf.agents.llm import FALLBACK_BETA, REFUSAL_ANSWER, LLMAgentLoop, LLMError
from ccf.agents.orchestrator import Orchestrator
from ccf.config import Settings
from ccf.domain.models import ChatRequest
from ccf.rag.retriever import KnowledgeBase

_REQ = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def _status_error(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    return cls("error", response=httpx2.Response(code, request=_REQ), body=None)


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase(Settings().knowledge_base_dir)


@pytest.fixture
def settings() -> Settings:
    return Settings(agent_max_steps=4)


def _orch(script, kb, settings) -> tuple[Orchestrator, FakeLLMClient]:
    client = FakeLLMClient(script)
    return Orchestrator(FakeRepository(), kb, settings, client=client), client


def test_tool_use_tool_result_end_turn(kb, settings) -> None:
    thinking = thinking_block()
    first = make_response("tool_use", [
        thinking,
        tool_use_block("get_train", {"train": "3150"}, "toolu_a"),
        tool_use_block("search_procedures", {"query": "umbrales de retraso", "k": 2}, "toolu_b"),
    ])
    final = make_response("end_turn", [text_block(
        "El tren 3150 lleva 42 min; se recomienda informar al viajero [PROT-RETRASOS §Umbrales de retraso].")])
    orch, client = _orch([first, final], kb, settings)

    r = orch.chat(ChatRequest(message="¿Cómo va el tren 3150 y qué hago?", session_id="x"))

    assert r.mode == "llm" and not r.blocked
    assert "42 min" in r.answer and "validación" in r.answer
    assert r.tools_used == ["get_train", "search_procedures"]
    assert r.citations and r.citations[0].doc_id == "PROT-RETRASOS"

    # Parámetros de la petición según las reglas del API.
    call = client.calls[0]
    assert call["model"] == settings.llm_model
    assert call["output_config"] == {"effort": settings.llm_effort}
    assert call["betas"] == [FALLBACK_BETA] and call["fallbacks"] == "default"
    assert "thinking" not in call and "temperature" not in call and "tool_choice" not in call
    assert call["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "Hora actual" not in call["system"][0]["text"]
    assert "Hora actual" in call["messages"][-1]["content"]
    assert all(t["strict"] for t in call["tools"])

    # Segunda llamada: assistant TAL CUAL (con thinking) + todos los tool_result en UN mensaje user.
    msgs = client.calls[1]["messages"]
    assert msgs[-2]["role"] == "assistant" and msgs[-2]["content"] is first.content
    assert msgs[-2]["content"][0] is thinking
    assert msgs[-1]["role"] == "user"
    ids = [b["tool_use_id"] for b in msgs[-1]["content"]]
    assert ids == ["toolu_a", "toolu_b"]
    assert all(b["type"] == "tool_result" and "is_error" not in b for b in msgs[-1]["content"])

    # Memoria: la siguiente vuelta incluye el historial previo.
    orch.loop.client.script.append(make_response("end_turn", [text_block("Sin cambios.")]))
    orch.chat(ChatRequest(message="¿Y ahora?", session_id="x"))
    hist = client.calls[-1]["messages"]
    assert hist[0]["content"].startswith("¿Cómo va el tren") and hist[1]["role"] == "assistant"


def test_error_de_herramienta_se_marca_is_error(kb, settings) -> None:
    first = make_response("tool_use", [tool_use_block("list_trains", {"service_type": "TALGO", "min_delay": None,
                                                                      "limit": None})])
    final = make_response("end_turn", [text_block("No hay datos de ese servicio.")])
    orch, client = _orch([first, final], kb, settings)
    orch.chat(ChatRequest(message="Retrasos de trenes TALGO"))
    result = client.calls[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True


def test_refusal_respuesta_controlada(kb, settings) -> None:
    orch, _ = _orch([make_response("refusal", [])], kb, settings)
    r = orch.chat(ChatRequest(message="¿Estado de la red?"))
    assert r.answer == REFUSAL_ANSWER and r.blocked and r.guardrail_reason == "refusal_modelo"


def test_pause_turn_reenvia(kb, settings) -> None:
    paused = make_response("pause_turn", [text_block("")])
    final = make_response("end_turn", [text_block("Todo normal en la red.")])
    orch, client = _orch([paused, final], kb, settings)
    r = orch.chat(ChatRequest(message="¿Estado de la red?"))
    assert r.answer == "Todo normal en la red." and len(client.calls) == 2
    assert client.calls[1]["messages"][-1]["role"] == "assistant"


def test_max_tokens_avisa(kb, settings) -> None:
    orch, _ = _orch([make_response("max_tokens", [text_block("Respuesta parcial")])], kb, settings)
    r = orch.chat(ChatRequest(message="Resumen de la red"))
    assert "Respuesta parcial" in r.answer and "cortado" in r.answer


def test_limite_de_pasos(kb, settings) -> None:
    loop_resp = make_response("tool_use", [tool_use_block("list_alerts", {})])
    orch, client = _orch([loop_resp] * 10, kb, settings)
    r = orch.chat(ChatRequest(message="Alertas activas"))
    assert len(client.calls) == settings.agent_max_steps
    assert "límite de pasos" in r.answer


@pytest.mark.parametrize(("error", "kind"), [
    (_status_error(anthropic.RateLimitError, 429), "rate_limit"),
    (_status_error(anthropic.InternalServerError, 500), "api_status"),
    (anthropic.APIConnectionError(request=_REQ), "connection"),
])
def test_error_api_lanza_llmerror(error, kind, settings) -> None:
    loop = LLMAgentLoop(FakeLLMClient([error]), settings)
    with pytest.raises(LLMError) as info:
        loop.run("consulta", "sys", [{"role": "user", "content": "hola"}], lambda n, i: None)
    assert info.value.kind == kind


def test_error_api_degrada_a_offline(kb, settings) -> None:
    orch, _ = _orch([_status_error(anthropic.InternalServerError, 503)], kb, settings)
    r = orch.chat(ChatRequest(message="¿Estado general de la red?"))
    assert r.mode == "offline" and "no está disponible" in r.answer and "3 trenes" in r.answer


def test_metricas_llm(kb, settings) -> None:
    from ccf.observability.metrics import LLM_REQUESTS, LLM_TOKENS

    ok0 = LLM_REQUESTS.labels(agent="consulta", outcome="ok")._value.get()
    cache0 = LLM_TOKENS.labels(agent="consulta", kind="cache_read")._value.get()
    orch, _ = _orch([make_response("end_turn", [text_block("Normal.")])], kb, settings)
    orch.chat(ChatRequest(message="Estado de la red"))
    assert LLM_REQUESTS.labels(agent="consulta", outcome="ok")._value.get() == ok0 + 1
    assert LLM_TOKENS.labels(agent="consulta", kind="cache_read")._value.get() == cache0 + 50


def test_monitor_llm_json(kb, settings) -> None:
    def respuesta_monitor(i: int):
        return [
            make_response("tool_use", [tool_use_block("search_procedures",
                                                      {"query": "incidencia multiservicio", "k": 2}, f"t{i}")]),
            make_response("end_turn", [text_block(
                '{"explanation": "Tres servicios afectados.", "recommended_actions": '
                '["Avisar al supervisor [PROT-ESCALADO §Niveles de severidad]"], '
                '"citations": ["[PROT-ESCALADO §Niveles de severidad]"]}')]),
        ]
    orch, client = _orch(respuesta_monitor(1) + respuesta_monitor(2), kb, settings)
    items = orch.analyze_alerts()
    assert len(items) == 2 and all(i["mode"] == "llm" for i in items)
    assert items[0]["alert_id"] == "AL-1"
    assert items[0]["recommended_actions"] == ["Avisar al supervisor [PROT-ESCALADO §Niveles de severidad]"]
    assert items[0]["citations"] and "doc_id" in items[0]["citations"][0]
    assert "<alerta>" in client.calls[0]["messages"][0]["content"]


def test_monitor_json_invalido_cae_a_offline(kb, settings) -> None:
    orch, _ = _orch([make_response("end_turn", [text_block("no es json")])] * 2, kb, settings)
    items = orch.analyze_alerts()
    assert all(i["mode"] == "offline" and i["recommended_actions"] for i in items)


def _bad_request(message: str) -> anthropic.BadRequestError:
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return anthropic.BadRequestError(message, response=httpx2.Response(400, request=_REQ), body=body)


def test_error_400_muestra_mensaje_real(settings) -> None:
    settings = settings.model_copy(update={"llm_fallbacks": False})
    loop = LLMAgentLoop(FakeLLMClient([_bad_request("Your credit balance is too low")]), settings)
    with pytest.raises(LLMError) as info:
        loop.run("consulta", "sys", [{"role": "user", "content": "hola"}], lambda n, i: None)
    assert info.value.status_code == 400
    assert "invalid_request_error: Your credit balance is too low" in str(info.value)


def test_error_400_reintenta_sin_fallbacks(settings) -> None:
    final = make_response("end_turn", [text_block("Todo en orden.")])
    client = FakeLLMClient([_bad_request("beta not enabled"), final, final])
    loop = LLMAgentLoop(client, settings)
    run = loop.run("consulta", "sys", [{"role": "user", "content": "hola"}], lambda n, i: None)
    assert run.text == "Todo en orden."
    assert client.calls[0]["fallbacks"] == "default" and FALLBACK_BETA in client.calls[0]["betas"]
    assert "fallbacks" not in client.calls[1] and "betas" not in client.calls[1]
    assert loop.use_fallbacks is False
    loop.run("consulta", "sys", [{"role": "user", "content": "otra"}], lambda n, i: None)
    assert "fallbacks" not in client.calls[2]


def test_error_400_persistente_mantiene_fallbacks(settings) -> None:
    client = FakeLLMClient([_bad_request("Your credit balance is too low")] * 2)
    loop = LLMAgentLoop(client, settings)
    with pytest.raises(LLMError) as info:
        loop.run("consulta", "sys", [{"role": "user", "content": "hola"}], lambda n, i: None)
    assert "credit balance" in str(info.value)
    assert len(client.calls) == 2 and loop.use_fallbacks is True


def test_error_api_degrada_a_offline_con_detalle(kb, settings) -> None:
    settings = settings.model_copy(update={"llm_fallbacks": False})
    orch, _ = _orch([_bad_request("Your credit balance is too low")], kb, settings)
    r = orch.chat(ChatRequest(message="¿Cuántos trenes circulan?"))
    assert "modo offline" in r.answer
    assert "credit balance is too low" in r.answer
