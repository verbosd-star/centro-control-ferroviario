"""Recuperación de protocolos (RAG) sobre la base de conocimiento en Markdown.

Decisión de diseño: BM25 (``rank-bm25``) en lugar de embeddings.
  * Sin dependencias pesadas (ni modelos de embeddings ni base vectorial): arranca en milisegundos.
  * Explicable: la puntuación depende de términos que coinciden, fácil de justificar en una auditoría.
  * Funciona offline y es determinista (tests reproducibles).
  * Con 6-8 protocolos y vocabulario técnico muy específico ("catenaria", "rescate", "nieve"),
    la coincidencia léxica con normalización española da buena precisión.

La interfaz ``Retriever`` permite sustituir BM25 por un índice de embeddings más adelante sin
cambiar a los consumidores (agentes, API): basta con implementar ``search(query, k)``.
"""
from __future__ import annotations

import re
import threading
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from rank_bm25 import BM25Okapi

from ccf.config import get_settings
from ccf.domain.models import Citation
from ccf.observability.metrics import RAG_QUERIES, RAG_TOP_SCORE

# ---------------------------------------------------------------------------
# Normalización de texto en español
# ---------------------------------------------------------------------------

_STOPWORDS_TEXT = """
    a al algo algun alguna algunas alguno algunos ante antes como con contra cual cuales cuando de del
    desde donde dos durante e el ella ellas ellos en entre era es esa esas ese eso esos esta estan estas
    este esto estos fue fueron ha han hay hasta la las le les lo los mas me mi mis mucho muy no nos o
    otra otro para pero poco por porque que quien se sea segun ser si sin sobre su sus tambien tiene
    tienen todo todos tu un una unas uno unos y ya yo debo debe deben hacer hago hace qué cómo cual
    the of and to in is what how
"""
_STOPWORDS = frozenset(_STOPWORDS_TEXT.split())

# Sufijos ordenados de más largo a más corto: stemming ligero (no es Snowball, pero agrupa
# plurales y derivaciones habituales: "retrasos"->"retras", "averías"->"averi").
_SUFFIXES = (
    "amientos", "imientos", "aciones", "uciones", "amiento", "imiento", "adoras", "adores",
    "ancias", "encias", "mente", "acion", "ucion", "adora", "ador", "ante", "ancia", "encia",
    "ables", "ibles", "istas", "able", "ible", "ista", "osos", "osas", "ivos", "ivas",
    "oso", "osa", "ivo", "iva", "idad", "ados", "idos", "adas", "idas", "ado", "ido", "ada", "ida",
    "ar", "er", "ir", "es", "os", "as", "s", "a", "o", "e",
)
_TOKEN_RE = re.compile(r"[a-z0-9ñ]+")


def strip_accents(text: str) -> str:
    """Quita tildes y diéresis conservando la ñ."""
    text = text.replace("ñ", "\0").replace("Ñ", "\1")
    nfkd = unicodedata.normalize("NFKD", text)
    out = "".join(c for c in nfkd if not unicodedata.combining(c))
    return out.replace("\0", "ñ").replace("\1", "Ñ")


def stem(token: str) -> str:
    """Stemming ligero por sufijos; nunca deja raíces de menos de 4 letras."""
    for suf in _SUFFIXES:
        if token.endswith(suf) and len(token) - len(suf) >= 4:
            return token[: -len(suf)]
    return token


def tokenize(text: str) -> list[str]:
    """Minúsculas, sin tildes, sin stopwords y con stemming ligero."""
    norm = strip_accents(text.lower())
    return [stem(t) for t in _TOKEN_RE.findall(norm) if t not in _STOPWORDS and len(t) > 1]


# ---------------------------------------------------------------------------
# Documentos y fragmentos
# ---------------------------------------------------------------------------

@dataclass
class Document:
    doc_id: str
    title: str
    version: str
    source: str
    body: str
    path: Path
    sections: list[tuple[str, str]] = field(default_factory=list)  # (título de sección, texto)


@dataclass
class Chunk:
    doc_id: str
    title: str
    section: str
    text: str


class Retriever(Protocol):
    """Interfaz mínima de un recuperador (BM25 hoy, embeddings mañana)."""

    def search(self, query: str, k: int = 4) -> list[Citation]: ...


def _parse_front_matter(raw: str) -> tuple[dict[str, str], str]:
    """Front-matter YAML muy simple (clave: valor) sin depender de PyYAML."""
    meta: dict[str, str] = {}
    if raw.startswith("---"):
        end = raw.find("\n---", 3)
        if end != -1:
            for line in raw[3:end].strip().splitlines():
                if ":" in line:
                    key, val = line.split(":", 1)
                    meta[key.strip()] = val.strip().strip('"').strip("'")
            raw = raw[end + 4:]
    return meta, raw.lstrip("\n")


def _split_sections(body: str) -> list[tuple[str, str]]:
    """Divide el cuerpo por encabezados ``##``. El texto previo va a la sección 'Introducción'."""
    sections: list[tuple[str, str]] = []
    current_title = "Introducción"
    current: list[str] = []
    for line in body.splitlines():
        if line.startswith("## "):
            if "".join(current).strip():
                sections.append((current_title, "\n".join(current).strip()))
            current_title, current = line[3:].strip(), []
        elif line.startswith("# "):
            continue  # el título del documento ya está en el front-matter
        else:
            current.append(line)
    if "".join(current).strip():
        sections.append((current_title, "\n".join(current).strip()))
    return sections


def _window(text: str, max_words: int, overlap: int) -> list[str]:
    """Trocea un texto largo en ventanas de palabras con solapamiento."""
    words = text.split()
    if len(words) <= max_words:
        return [text]
    step = max(1, max_words - overlap)
    return [" ".join(words[i:i + max_words]) for i in range(0, max(1, len(words) - overlap), step)]


def _snippet(text: str, query_tokens: set[str], max_chars: int = 320) -> str:
    """Extrae la frase más relevante (con más términos de la consulta) como fragmento citado."""
    sentences = [s.strip() for s in re.split(r"(?<=[.:;])\s+|\n+", text) if s.strip()]
    if not sentences:
        return text[:max_chars]
    best = max(sentences, key=lambda s: len(query_tokens & set(tokenize(s))))
    idx = sentences.index(best)
    out = best
    for extra in sentences[idx + 1:]:
        if len(out) + len(extra) + 1 > max_chars:
            break
        out += " " + extra
    return out if len(out) <= max_chars else out[: max_chars - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Base de conocimiento BM25
# ---------------------------------------------------------------------------

class KnowledgeBase:
    """Base de conocimiento de protocolos con índice BM25 por secciones."""

    def __init__(self, directory: Path | str | None = None, *, max_chunk_words: int = 180,
                 overlap_words: int = 40, min_score: float = 0.5) -> None:
        self.directory = Path(directory) if directory else get_settings().knowledge_base_dir
        self.max_chunk_words = max_chunk_words
        self.overlap_words = overlap_words
        self.min_score = min_score  # por debajo, el fragmento se considera irrelevante
        self.documents: dict[str, Document] = {}
        self.chunks: list[Chunk] = []
        self._bm25: BM25Okapi | None = None
        self._load()

    # -- carga ---------------------------------------------------------------
    def _load(self) -> None:
        for path in sorted(self.directory.glob("*.md")):
            meta, body = _parse_front_matter(path.read_text(encoding="utf-8"))
            doc = Document(
                doc_id=meta.get("id", path.stem),
                title=meta.get("title", path.stem),
                version=meta.get("version", ""),
                source=meta.get("source", ""),
                body=body,
                path=path,
                sections=_split_sections(body),
            )
            self.documents[doc.doc_id] = doc
            for section, text in doc.sections:
                for piece in _window(text, self.max_chunk_words, self.overlap_words):
                    self.chunks.append(Chunk(doc.doc_id, doc.title, section, piece))
        if self.chunks:
            # El título del documento y de la sección se indexan junto al texto (más peso semántico).
            corpus = [tokenize(f"{c.title} {c.section} {c.section} {c.text}") for c in self.chunks]
            self._bm25 = BM25Okapi(corpus)

    # -- consulta ------------------------------------------------------------
    def search(self, query: str, k: int = 4) -> list[Citation]:
        """Devuelve hasta ``k`` citas (como mucho una por sección) con puntuación >= ``min_score``."""
        RAG_QUERIES.inc()
        q_tokens = tokenize(query or "")
        if not q_tokens or self._bm25 is None:
            RAG_TOP_SCORE.observe(0.0)
            return []
        scores = self._bm25.get_scores(q_tokens)
        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        RAG_TOP_SCORE.observe(float(scores[order[0]]) if order else 0.0)
        results: list[Citation] = []
        seen: set[tuple[str, str]] = set()
        qset = set(q_tokens)
        for i in order:
            if scores[i] < self.min_score or len(results) >= max(1, k):
                break
            c = self.chunks[i]
            if (c.doc_id, c.section) in seen:
                continue
            seen.add((c.doc_id, c.section))
            results.append(Citation(doc_id=c.doc_id, title=c.title, section=c.section,
                                    snippet=_snippet(c.text, qset), score=round(float(scores[i]), 3)))
        return results

    def get_document(self, doc_id: str) -> Document | None:
        """Documento completo por identificador (``None`` si no existe)."""
        return self.documents.get(doc_id)

    def list_documents(self) -> list[dict[str, str]]:
        return [{"doc_id": d.doc_id, "title": d.title, "version": d.version, "source": d.source}
                for d in self.documents.values()]


_lock = threading.Lock()


@lru_cache(maxsize=1)
def _build_default() -> KnowledgeBase:
    return KnowledgeBase(get_settings().knowledge_base_dir)


def get_knowledge_base() -> KnowledgeBase:
    """Singleton perezoso de la base de conocimiento (seguro para hilos)."""
    with _lock:
        return _build_default()
