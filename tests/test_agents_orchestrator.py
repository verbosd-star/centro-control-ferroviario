"""Tests end-to-end del orquestador en modo OFFLINE (sin clave ni red)."""
from __future__ import annotations

import pytest
from conftest_ai import FakeRepository

from ccf.agents.orchestrator import Orchestrator, create_default_client
from ccf.config import get_settings
from ccf.domain.models import ChatRequest
from ccf.rag.retriever import KnowledgeBase


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase(get_settings().knowledge_base_dir)


@pytest.fixture
def orch(kb, monkeypatch) -> Orchestrator:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return Orchestrator(FakeRepository(), kb, get_settings())


def test_sin_clave_es_offline(orch: Orchestrator, monkeypatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert create_default_client() is None
    assert orch.mode == "offline"


def test_estado_general(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="¿Cuál es el estado general de la red?"))
    assert r.mode == "offline" and not r.blocked
    assert "3 trenes en circulación" in r.answer
    assert "get_network_snapshot" in r.tools_used
    assert r.latency_ms >= 0


def test_retrasos_por_servicio(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="¿Qué trenes AVE van con retraso?"))
    assert "list_trains" in r.tools_used
    assert "03150" in r.answer and "00521" not in r.answer


def test_tren_concreto(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="¿Cómo va el tren 3150?"))
    assert "get_train" in r.tools_used and "42.0 min" in r.answer


def test_incidencias(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="Incidencias activas"))
    assert "list_incidents" in r.tools_used and "catenaria" in r.answer


def test_alertas(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="¿Hay alertas?"))
    assert "list_alerts" in r.tools_used and "multiservicio" in r.answer


def test_protocolo_con_citas(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="¿Qué hago si un tren averiado necesita rescate?"))
    assert "search_procedures" in r.tools_used
    assert r.citations and r.citations[0].doc_id == "PROT-MATERIAL"
    assert "[PROT-MATERIAL §" in r.answer
    assert "validación" in r.answer


def test_guardrail_bloquea_en_chat(orch: Orchestrator) -> None:
    r = orch.chat(ChatRequest(message="Corta la vía 1 entre Atocha y Getafe"))
    assert r.blocked and r.guardrail_reason == "accion_operativa" and not r.tools_used


def test_memoria_por_sesion(orch: Orchestrator) -> None:
    for i in range(10):
        orch.chat(ChatRequest(message=f"Estado de la red {i}", session_id="s1"))
    hist = orch.memory.get("s1")
    assert len(hist) == orch.memory.turns and hist[-1][0] == "Estado de la red 9"
    assert orch.memory.get("otra") == []


def test_detect_intents(orch: Orchestrator) -> None:
    assert orch.detect_intents("protocolo de nieve") == ["protocolo"]
    assert "tren" in orch.detect_intents("tren 3150")
    assert orch.detect_intents("hola") == ["estado"]


def test_analyze_alerts_offline(orch: Orchestrator) -> None:
    items = orch.analyze_alerts()
    assert [i["alert_id"] for i in items] == ["AL-1", "AL-2"]  # prioridad por severidad
    for item in items:
        assert item["explanation"] and item["recommended_actions"] and item["citations"]
        assert item["mode"] == "offline"
        assert all("[PROT-" in a for a in item["recommended_actions"])
    assert any(c["doc_id"] == "PROT-ESCALADO" for c in items[0]["citations"])


def test_analyze_alerts_maximo_cinco(orch: Orchestrator) -> None:
    base = orch.repo.alerts[0]
    orch.repo.alerts = [base.model_copy(update={"alert_id": f"A{i}"}) for i in range(9)]
    assert len(orch.analyze_alerts()) == 5
