"""Tests de definiciones y ejecución de herramientas."""
from __future__ import annotations

import json

import pytest
from conftest_ai import FakeRepository

from ccf.agents.tools import MAX_RESULT_CHARS, TOOLS, execute_tool, run_tool
from ccf.config import get_settings
from ccf.rag.retriever import KnowledgeBase


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase(get_settings().knowledge_base_dir)


@pytest.fixture
def repo() -> FakeRepository:
    return FakeRepository()


def test_schemas_strict_validos() -> None:
    nombres = {t["name"] for t in TOOLS}
    assert nombres == {"get_network_snapshot", "list_trains", "get_train", "get_delays", "list_incidents",
                       "list_alerts", "search_procedures"}
    for tool in TOOLS:
        assert tool["strict"] is True
        assert tool["description"]
        schema = tool["input_schema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
        json.dumps(tool)  # serializable


def test_opcionales_son_nulables() -> None:
    props = next(t for t in TOOLS if t["name"] == "list_trains")["input_schema"]["properties"]
    for name in ("min_delay", "limit"):
        assert "null" in props[name]["type"]
    variants = props["service_type"]["anyOf"]
    assert {"type": "null"} in variants
    assert "AVE" in next(v for v in variants if v["type"] == "string")["enum"]


def test_enum_no_se_mezcla_con_tipo_lista() -> None:
    """El API rechaza un ``enum`` en una propiedad cuyo ``type`` es una lista (400 Invalid schema)."""
    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "enum" in node:
                assert isinstance(node.get("type"), str), node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    for tool in TOOLS:
        walk(tool["input_schema"])


def test_snapshot(repo, kb) -> None:
    out, err = execute_tool("get_network_snapshot", {}, repo, kb)
    assert not err and json.loads(out)["trains_running"] == 3


def test_list_trains_filtra_y_ordena(repo, kb) -> None:
    out, err = execute_tool("list_trains", {"service_type": None, "min_delay": 5, "limit": None}, repo, kb)
    data = json.loads(out)
    assert not err and data["count"] == 2
    assert data["trains"][0]["number"] == "03150"
    out, _ = execute_tool("list_trains", {"service_type": "AVE", "min_delay": None, "limit": 1}, repo, kb)
    assert [t["service"] for t in json.loads(out)["trains"]] == ["AVE"]


def test_list_trains_service_invalido_es_error(repo, kb) -> None:
    out, err = execute_tool("list_trains", {"service_type": "TALGO", "min_delay": None, "limit": None}, repo, kb)
    assert err and "service_type" in json.loads(out)["error"]


def test_get_train(repo, kb) -> None:
    data = json.loads(execute_tool("get_train", {"train": "3150"}, repo, kb)[0])
    assert data["found"] and data["train"]["delay_min"] == 42.0 and data["recent_delays"]
    data = json.loads(execute_tool("get_train", {"train": "99999"}, repo, kb)[0])
    assert data["found"] is False


def test_get_delays(repo, kb) -> None:
    data = json.loads(execute_tool("get_delays", {"train_id": None, "station": "zaragoza",
                                                  "since_minutes": None}, repo, kb)[0])
    assert data["summary"]["observations"] == 1 and data["since_minutes"] == 180


def test_incidencias_y_alertas(repo, kb) -> None:
    inc = json.loads(execute_tool("list_incidents", {"active_only": None}, repo, kb)[0])
    assert inc["count"] == 1
    al = json.loads(execute_tool("list_alerts", {}, repo, kb)[0])
    assert al["alerts"][0]["severity"] == "alta"  # ordenadas por severidad


def test_search_procedures_devuelve_citas(repo, kb) -> None:
    outcome = run_tool("search_procedures", {"query": "caída de catenaria", "k": 2}, repo, kb)
    assert not outcome.is_error and outcome.citations
    data = json.loads(outcome.content)
    assert data["results"][0]["cite_as"].startswith("[PROT-INFRA §")


def test_herramienta_desconocida_y_fallo_repo(repo, kb) -> None:
    out, err = execute_tool("borrar_via", {}, repo, kb)
    assert err and "desconocida" in out

    class Roto(FakeRepository):
        def get_snapshot(self):
            raise RuntimeError("db caída")

    out, err = execute_tool("get_network_snapshot", {}, Roto(), kb)
    assert err and "RuntimeError" in out


def test_resultados_compactos(repo, kb) -> None:
    repo.trains = repo.trains * 200
    out, err = execute_tool("list_trains", {"service_type": None, "min_delay": None, "limit": 50}, repo, kb)
    assert not err and len(out) <= MAX_RESULT_CHARS
    json.loads(out)


def test_metricas_tool_calls(repo, kb) -> None:
    from ccf.observability.metrics import AGENT_TOOL_CALLS

    antes = AGENT_TOOL_CALLS.labels(tool="list_alerts", outcome="ok")._value.get()
    execute_tool("list_alerts", {}, repo, kb)
    assert AGENT_TOOL_CALLS.labels(tool="list_alerts", outcome="ok")._value.get() == antes + 1
