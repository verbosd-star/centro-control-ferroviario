"""Utilidades puras y tolerantes para extraer valores de JSON de origen desconocido.

Las APIs externas no siempre documentan bien su forma, así que todos los parsers
usan estas funciones: aceptan claves alternativas, rutas anidadas ("a.b.c"),
números como texto ("+5", "5 min"), fechas ISO, epoch (s o ms) y horas "HH:MM".
Ninguna lanza excepciones: ante un valor ilegible devuelven ``None``.
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

MADRID = ZoneInfo("Europe/Madrid")

# Claves con las que suelen envolverse las listas en respuestas JSON.
LIST_WRAPPERS: tuple[str, ...] = (
    "data", "results", "items", "records", "list", "response", "result", "payload",
)

_NUM_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")


def dig(obj: Any, path: str) -> Any:
    """Navega una ruta con puntos ("position.lat") sobre dicts y listas (índices numéricos)."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, Mapping):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
        if cur is None:
            return None
    return cur


def pick(obj: Any, *paths: str, default: Any = None) -> Any:
    """Devuelve el primer valor no vacío entre varias rutas alternativas."""
    for path in paths:
        val = dig(obj, path)
        if val is not None and val != "":
            return val
    return default


def to_float(value: Any) -> float | None:
    """Convierte números, booleanos excluidos, o textos como "+5", "5 min", "3,5" a float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        match = _NUM_RE.search(value)
        if match:
            return float(match.group(0).replace(",", "."))
    return None


def to_str(value: Any) -> str | None:
    """Texto limpio; si es un dict intenta sus claves de nombre/código habituales."""
    if value is None:
        return None
    if isinstance(value, Mapping):
        return to_str(pick(value, "name", "nombre", "desc", "description", "code", "codigo", "id"))
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


def to_bool(value: Any) -> bool | None:
    """Interpreta booleanos expresados como texto o número."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "si", "sí", "y", "s", "activa", "activo", "active"}:
            return True
        if low in {"false", "0", "no", "n", "inactiva", "inactivo", "inactive", "resuelta", "closed"}:
            return False
    return None


def to_list(value: Any) -> list[Any]:
    """Normaliza a lista: None -> [], str "a, b" -> ["a", "b"], escalar -> [escalar]."""
    if value is None:
        return []
    if isinstance(value, list | tuple | set):
        return list(value)
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[;,|]", value) if p.strip()]
    return [value]


def extract_list(payload: Any, *keys: str) -> list[dict[str, Any]]:
    """Saca la lista de objetos de una respuesta: lista directa, o envuelta en alguna clave.

    Busca primero en ``keys`` (específicas de la fuente) y después en envoltorios genéricos,
    un nivel anidado como máximo (p. ej. ``{"data": {"trains": [...]}}``).
    """
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, Mapping)]
    if not isinstance(payload, Mapping):
        return []
    for key in (*keys, *LIST_WRAPPERS):
        val = payload.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, Mapping)]
        if isinstance(val, Mapping):
            nested = extract_list(val, *keys) if key in LIST_WRAPPERS else []
            if nested:
                return nested
    return []


def parse_dt(value: Any, *, ref: datetime | None = None, naive_tz: ZoneInfo = MADRID) -> datetime | None:
    """Convierte fecha/hora heterogénea a datetime **con zona y en UTC**.

    - ``datetime``: se respeta su zona; si es ingenua se asume hora peninsular (Europe/Madrid).
    - números: epoch en segundos, o en milisegundos si es > 1e11.
    - texto ISO 8601 (admite sufijo "Z"), "dd/mm/yyyy HH:MM" o solo "HH:MM" (se combina
      con la fecha de ``ref`` en hora de Madrid).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=naive_tz)
        return dt.astimezone(UTC)
    if isinstance(value, int | float):
        return _from_epoch(float(value))
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if re.fullmatch(r"\d{9,13}(\.\d+)?", text):
        return _from_epoch(float(text))
    hhmm = _HHMM_RE.match(text)
    if hhmm:
        return _from_hhmm(hhmm, ref or datetime.now(UTC), naive_tz)
    return _from_text(text, naive_tz)


def _from_epoch(num: float) -> datetime | None:
    if num > 1e11:
        num /= 1000.0
    try:
        return datetime.fromtimestamp(num, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _from_hhmm(match: re.Match[str], ref: datetime, tz: ZoneInfo) -> datetime | None:
    hour, minute, sec = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
    if hour > 23 or minute > 59 or sec > 59:
        return None
    local_ref = ref.astimezone(tz)
    dt = datetime.combine(local_ref.date(), time(hour, minute, sec), tzinfo=tz)
    # Una hora "23:50" leída a las 00:10 pertenece al día anterior (y viceversa).
    if dt - local_ref > timedelta(hours=12):
        dt -= timedelta(days=1)
    elif local_ref - dt > timedelta(hours=12):
        dt += timedelta(days=1)
    return dt.astimezone(UTC)


def _from_text(text: str, tz: ZoneInfo) -> datetime | None:
    iso = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        dt = None
        for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%Y%m%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt).replace(tzinfo=tz)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if not dt.tzinfo:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC)


def today_tag(ref: datetime | None = None) -> str:
    """Fecha local (Madrid) en formato YYYYMMDD, usada para componer train_id."""
    day: date = (ref or datetime.now(UTC)).astimezone(MADRID).date()
    return day.strftime("%Y%m%d")


def first_text(values: Iterable[Any]) -> str | None:
    """Primer elemento convertible a texto no vacío."""
    for val in values:
        text = to_str(val)
        if text:
            return text
    return None


def stable_id(*parts: Any, length: int = 12) -> str:
    """Hash corto y estable entre procesos (a diferencia de ``hash()``)."""
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:length]
