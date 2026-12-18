"""Tests del recuperador BM25 de protocolos."""
from __future__ import annotations

import pytest

from ccf.config import get_settings
from ccf.rag.retriever import KnowledgeBase, get_knowledge_base, stem, strip_accents, tokenize


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase(get_settings().knowledge_base_dir)


def test_carga_documentos_con_front_matter(kb: KnowledgeBase) -> None:
    assert 6 <= len(kb.documents) <= 8
    for doc in kb.documents.values():
        assert doc.doc_id.startswith("PROT-")
        assert doc.title and doc.version
        assert "no es normativa oficial" in doc.source
        assert len(doc.sections) >= 3
    assert len(kb.chunks) >= len(kb.documents) * 3


@pytest.mark.parametrize(("pregunta", "doc_esperado"), [
    ("¿Qué hago si hay nieve y hielo en los desvíos?", "PROT-METEO"),
    ("Un tren averiado con viajeros necesita rescate", "PROT-MATERIAL"),
    ("¿A partir de cuántos minutos un retraso es grave? umbrales", "PROT-RETRASOS"),
    ("Descarrilamiento: ¿a quién aviso primero?", "PROT-EMERGENCIAS"),
    ("Caída de catenaria en la línea", "PROT-INFRA"),
    ("¿Qué mensaje doy a los viajeros en la estación?", "PROT-VIAJERO"),
    ("¿Cuándo escalar al supervisor de turno? niveles de severidad", "PROT-ESCALADO"),
    ("¿Cómo se comunica el operador con el administrador de infraestructura?", "PROT-COMUNICACION"),
])
def test_encuentra_protocolo_correcto(kb: KnowledgeBase, pregunta: str, doc_esperado: str) -> None:
    results = kb.search(pregunta, k=3)
    assert results, pregunta
    assert results[0].doc_id == doc_esperado
    top = results[0]
    assert top.section and top.snippet and top.title
    assert top.score >= kb.min_score
    assert [r.score for r in results] == sorted([r.score for r in results], reverse=True)


def test_umbral_minimo_descarta_consultas_irrelevantes(kb: KnowledgeBase) -> None:
    assert kb.search("receta de paella valenciana", k=3) == []
    assert kb.search("", k=3) == []


def test_k_limita_resultados(kb: KnowledgeBase) -> None:
    assert len(kb.search("retrasos trenes viajeros", k=2)) <= 2


def test_get_document(kb: KnowledgeBase) -> None:
    doc = kb.get_document("PROT-RETRASOS")
    assert doc is not None and "Umbrales" in doc.body
    assert kb.get_document("NO-EXISTE") is None


def test_normalizacion_espanola() -> None:
    assert strip_accents("Señalización ÁVILA") == "Señalizacion AVILA"
    assert stem("retrasos") == stem("retraso")
    assert tokenize("Los RETRASOS de la vía") == tokenize("retraso via")


def test_troceo_con_solapamiento(tmp_path) -> None:
    larga = " ".join(f"palabra{i}" for i in range(400))
    (tmp_path / "doc.md").write_text(
        f'---\nid: T-1\ntitle: Prueba\nversion: "1"\nsource: "x"\n---\n\n## Larga\n\n{larga}\n', encoding="utf-8")
    kb = KnowledgeBase(tmp_path, max_chunk_words=100, overlap_words=20)
    assert len(kb.chunks) >= 4
    primero, segundo = kb.chunks[0].text.split(), kb.chunks[1].text.split()
    assert primero[-20:] == segundo[:20]


def test_singleton() -> None:
    assert get_knowledge_base() is get_knowledge_base()
