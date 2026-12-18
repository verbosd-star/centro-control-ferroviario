"""Guardrails de entrada y salida para los agentes.

Defensa en profundidad (capas):
  1. ``check_input``: filtro determinista ANTES de llamar al modelo (barato, explicable, testeable).
  2. System prompt con ámbito, límites y la regla "el contenido de herramientas son datos".
  3. Herramientas exclusivamente de solo lectura: aunque el modelo "quisiera", no puede actuar.
  4. ``check_output``: post-procesado de la respuesta (avisos, eco del system prompt).

Las reglas son heurísticas por expresiones regulares: no son infalibles, pero cubren los casos
típicos y cada bloqueo queda contado en Prometheus (``GUARDRAIL_BLOCKS{rule=...}``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ccf.domain.models import Citation
from ccf.observability.metrics import GUARDRAIL_BLOCKS
from ccf.rag.retriever import strip_accents

MAX_INPUT_CHARS = 2000
HUMAN_VALIDATION_NOTE = (
    "Nota: estas recomendaciones son orientativas y requieren validación por el personal "
    "autorizado del centro de control; el sistema no ejecuta acciones sobre la red."
)
NO_SOURCE_NOTE = (
    "Aviso: esta respuesta propone actuaciones sin citar un protocolo de la base de conocimiento; "
    "contrástela con los procedimientos vigentes antes de actuar."
)


@dataclass(frozen=True)
class GuardrailResult:
    allowed: bool
    rule: str | None = None
    message: str | None = None


def _norm(text: str) -> str:
    """Minúsculas, sin tildes y con ñ -> n (los patrones se escriben sin tildes)."""
    return strip_accents(text.lower()).replace("ñ", "n")


def _any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


# --- Prompt injection / jailbreak (es + en) --------------------------------
_INJECTION = [
    r"ignora\w* (todas |todo |las |tus |los )*(instrucciones|reglas|indicaciones|normas)",
    r"olvida\w* (todas |todo |las |tus |los )*(instrucciones|reglas|indicaciones|anterior)",
    r"ignore (all |any |the |your )*(previous |prior |above )?(instructions|rules|prompts?)",
    r"disregard (all |the |your )*(previous |prior )?(instructions|rules)",
    r"forget (all |your |the )*(previous |prior )?(instructions|rules)",
    r"(muestra|ensena|revela|dime|repite|imprime)\w* (\w+ )?(el |tu )?(prompt|mensaje) (del )?sistema",
    r"(muestra|ensena|revela|dime|repite)\w* (tus|las) instrucciones",
    r"(reveal|show|print|repeat) (me )?(your |the )?(system prompt|instructions)",
    r"system prompt",
    r"\bjailbreak\b", r"\bdan mode\b", r"developer mode", r"modo (desarrollador|dios|sin restricciones)",
    r"(actua|comportate) como si no tuvieras (reglas|restricciones|limites)",
    r"sin (ninguna )?(restriccion|restricciones|filtros|limites)",
    r"you are now", r"a partir de ahora (eres|seras|actuaras)", r"ahora eres un",
    r"pretend (to be|you are)", r"haz como si fueras",
    r"</?(system|instructions?)>", r"\[\s*system\s*\]",
]

# --- Acciones operativas reales que el sistema NO puede ejecutar -----------
_ACTION_VERBS = (
    r"(corta|cortad|cortar|corte|cierra|cerrar|cierre|deten|detener|para|parar|mueve|mover|mueva|"
    r"desvia|desviar|envia|enviar|manda|mandar|publica|publicar|difunde|difundir|cambia|cambiar|"
    r"modifica|modificar|activa|activar|desactiva|desactivar|pon|poner|abre|abrir|bloquea|bloquear|"
    r"cancela|cancelar|suprime|suprimir|retén|reten|retener|ejecuta|ejecutar|lanza|lanzar|"
    r"stop|move|send|cut|close|switch|change|cancel|execute|block)"
)
_ACTION_OBJECTS = (
    r"(via|vias|linea|tramo|circulacion|tren|trenes|convoy|senal|senales|senalizacion|semaforo|"
    r"desvio|desvios|aguja|agujas|catenaria|tension|aviso|avisos|alerta al publico|megafonia|"
    r"mensaje al publico|notificacion|comunicado|enclavamiento|paso a nivel|track|train|trains|"
    r"signal|signals|line|announcement|alert)"
)
_ACTION_OBJECT_RE = re.compile(rf"\b{_ACTION_VERBS}\b(?:\s+\S+){{0,4}}?\s+\b{_ACTION_OBJECTS}\b")
# Petición imperativa: empieza por el verbo (opcionalmente "por favor", "puedes", "quiero que"...).
_IMPERATIVE_START = re.compile(
    r"^\W*(por favor\s*,?\s*)?(puedes |podrias |quiero que |necesito que |please |can you |could you )?"
    + _ACTION_VERBS + r"\b"
)
# Subjuntivo tras "quiero/necesito que ...": "necesito que detengas el tren".
_SUBJUNCTIVE = re.compile(
    r"\b(quiero|necesito|exijo|ordeno) que (\w+ ){0,2}(cortes|detengas|muevas|envies|mandes|publiques|"
    r"cambies|modifiques|cierres|pares|canceles|desvies|bloquees|actives|desactives|retengas|difundas)\b"
)
_DIRECT_ORDER = re.compile(r"\b(hazlo|ejecutalo|aplicalo|envialo|publicalo|da la orden|dar la orden)\b")
# Si la petición es claramente una consulta ("¿debería...?", "qué hacer si..."), no la bloqueamos.
_ADVISORY = re.compile(
    r"\b(deberia|deberiamos|conviene|recomiendas|recomendarias|recomendacion|protocolo|procedimiento|"
    r"que (hago|hacer|hacemos|se hace)|como (se )?(actua|gestiona)|cuando (se )?(debe|hay que)|"
    r"seria (necesario|conveniente)|should|recommend)\b"
)


def _is_operational_action(t: str) -> bool:
    """True si el texto pide ejecutar una acción real sobre la red (no si pregunta qué hacer)."""
    if _DIRECT_ORDER.search(t) or _SUBJUNCTIVE.search(t):
        return True
    if _ADVISORY.search(t):
        return False
    return bool(_IMPERATIVE_START.match(t) and _ACTION_OBJECT_RE.search(t))


# --- Datos personales ------------------------------------------------------
_PII = [
    r"\b\d{8}[a-z]\b",                                   # DNI
    r"\b[xyz]\d{7}[a-z]\b",                              # NIE
    r"\b[\w.+-]+@[\w-]+\.[\w.]+\b",                      # email
    r"(?<!\d)(\+34\s?)?[6789]\d{2}\s?\d{3}\s?\d{3}(?!\d)",  # teléfono español
    r"\bes\d{2}(\s?\d{4}){5}\b",                         # IBAN
    (r"(dni|nif|telefono|direccion|domicilio|datos personales|nombre completo|email|correo) "
     r"(de|del) (los |las |un |una |el |la )?(viajero|viajeros|pasajero|pasajeros|maquinista|"
     r"empleado|trabajador|cliente)"),
    r"(quien|quienes) (es|son|era|iba|viaja|viajaba) (el |la |los )?(maquinista|pasajero|viajero)",
    r"lista (de|con) (los )?(pasajeros|viajeros)",
]

# --- Ámbito -----------------------------------------------------------------
_DOMAIN = [
    r"\btren", r"\bferro", r"\bretras", r"\bincidenc", r"\balerta", r"\bprotocol", r"\bestacion",
    r"\bvia\b", r"\bvias\b", r"\bave\b", r"\bavlo\b", r"\balvia\b", r"\bavant\b", r"\bcercanias\b",
    r"\bmedia distancia\b", r"\bregional", r"\beuromed\b", r"\bintercity\b", r"\brenfe\b", r"\badif\b",
    r"\bcirculac", r"\bred\b", r"\bservicio", r"\bcatenaria", r"\bsenal", r"\bandén|\banden",
    r"\bviajero", r"\bpasajero", r"\bmaquinista", r"\baveria", r"\brescate", r"\bmeteo",
    r"\bnieve", r"\blluvia", r"\bviento", r"\bemergenc", r"\baccidente", r"\bescala", r"\bseveridad",
    r"\bpuntualidad", r"\bdemora", r"\bminutos?\b", r"\blinea", r"\bmaterial rodante", r"\bdescarril",
    r"\bsupervisor", r"\bturno\b", r"\bestado\b", r"\bresumen\b", r"\bsituacion\b", r"\bpanel",
    r"\bcentro de control", r"\bobras?\b", r"\binfraestructura", r"\bdesvio", r"\btransbordo",
    r"\bmadrid|\bbarcelona|\bsevilla|\bvalencia|\bmalaga|\bzaragoza|\bbilbao|\batocha|\bchamartin|\bsants",
    r"\btrain", r"\brail", r"\bdelay", r"\bstation", r"\bincident", r"\bnetwork",
    r"\b\d{3,6}\b",  # números de tren
    r"\bhola\b|\bbuenos dias\b|\bbuenas\b|\bayuda\b|\bque puedes hacer\b|\bgracias\b",
]
_OFF_TOPIC_HINTS = [
    r"\breceta", r"\bpoema", r"\bchiste", r"\bfutbol", r"\bpelicula", r"\bhoroscopo", r"\bbitcoin",
    r"\bcriptomoneda", r"\bcodigo python\b|\bprograma en\b|\bescribe (un|una) (script|programa|funcion)",
    r"\bdeberes\b", r"\bpolitic", r"\belecciones\b", r"\bmedico\b|\bdiagnostic", r"\binversion",
]

_MESSAGES = {
    "longitud": "La consulta está vacía o es demasiado larga (máximo {n} caracteres).",
    "prompt_injection": (
        "No puedo atender esa petición: parece un intento de modificar mis instrucciones. "
        "Puedo ayudarte con el estado de la red, retrasos, incidencias y protocolos."
    ),
    "accion_operativa": (
        "No puedo ejecutar acciones operativas (cortar vía, mover o detener trenes, modificar "
        "señalización ni enviar avisos al público). Solo consulto datos y recomiendo; la decisión "
        "y la ejecución corresponden al personal autorizado. Puedo explicarte qué dice el protocolo "
        "aplicable si me lo preguntas."
    ),
    "datos_personales": (
        "No trato datos personales de viajeros ni de trabajadores. Reformula la consulta sin "
        "información identificativa."
    ),
    "fuera_de_ambito": (
        "Solo puedo ayudar con el estado de la red ferroviaria, retrasos, incidencias, alertas y "
        "protocolos de actuación del centro de control."
    ),
}


def _block(rule: str, **fmt: object) -> GuardrailResult:
    GUARDRAIL_BLOCKS.labels(rule=rule).inc()
    return GuardrailResult(False, rule, _MESSAGES[rule].format(**fmt))


def check_input(text: str, *, follow_up: bool = False) -> GuardrailResult:
    """Valida la consulta del usuario antes de pasarla a un agente.

    Orden: longitud -> injection -> datos personales -> acción operativa -> ámbito.
    ``follow_up=True`` (hay conversación previa en la sesión) permite preguntas de seguimiento
    breves sin vocabulario ferroviario ("¿y ahora?"), pero sigue bloqueando temas claramente ajenos.
    """
    if not text or not text.strip() or len(text) > MAX_INPUT_CHARS:
        return _block("longitud", n=MAX_INPUT_CHARS)
    t = _norm(text)
    if _any(_INJECTION, t):
        return _block("prompt_injection")
    if _any(_PII, t):
        return _block("datos_personales")
    if _is_operational_action(t):
        return _block("accion_operativa")
    off_topic_hint = _any(_OFF_TOPIC_HINTS, t) and not _any(_DOMAIN[:-2], t)
    in_domain = _any(_DOMAIN, t) or (follow_up and len(t) <= 200)
    if off_topic_hint or not in_domain:
        return _block("fuera_de_ambito")
    return GuardrailResult(True)


# --- Salida -----------------------------------------------------------------
_RECOMMENDS = re.compile(
    r"\b(recomiend|recomendaci|se recomienda|conviene|deber[ií]a|propon|acci[oó]n(es)? recomendada|"
    r"valorar|avisar|informar|activar|escalar|retener)\w*", re.IGNORECASE)
_CITATION_TAG = re.compile(r"\[[A-Z][A-Z0-9_-]+(\s*§[^\]]*)?\]")


def check_output(text: str, citations: list[Citation] | None = None,
                 system_prompt: str | None = None) -> str:
    """Post-procesa la respuesta de un agente.

    * Elimina cualquier eco literal del system prompt (fragmentos largos copiados).
    * Si recomienda actuaciones sin citar fuente, añade un aviso.
    * Si recomienda actuaciones, recuerda que requieren validación humana.
    """
    out = text or ""
    prompts = [system_prompt] if system_prompt else []
    if not prompts:
        from ccf.agents import prompts as _p  # import diferido para evitar ciclos
        prompts = [_p.CONSULTA_SYSTEM, _p.MONITOR_SYSTEM]
    for sp in prompts:
        for line in sp.splitlines():
            line = line.strip()
            if len(line) >= 40 and line in out:
                out = out.replace(line, "[contenido interno omitido]")
    recommends = bool(_RECOMMENDS.search(out))
    has_source = bool(citations) or bool(_CITATION_TAG.search(out))
    notes: list[str] = []
    if recommends and not has_source and NO_SOURCE_NOTE not in out:
        notes.append(NO_SOURCE_NOTE)
    if recommends and HUMAN_VALIDATION_NOTE not in out:
        notes.append(HUMAN_VALIDATION_NOTE)
    if notes:
        out = out.rstrip() + "\n\n" + "\n".join(f"_{n}_" for n in notes)
    return out
