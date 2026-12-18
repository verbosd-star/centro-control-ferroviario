"""Generador sintético, realista y DETERMINISTA de la red ferroviaria española (modo offline/demo).

Mismo ``seed`` + mismo instante => mismos datos. El modelo:

- ~45 estaciones reales con coordenadas aproximadas correctas (códigos de estilo Adif,
  orientativos).
- Rutas plausibles por tipo de servicio (AVE, Avlo, Avant, Alvia, Euromed, Intercity, media
  distancia, regional) en ambos sentidos, con frecuencia fija y horarios calculados a partir
  de la distancia y la velocidad comercial de cada producto. Para que la demo tenga trenes a
  cualquier hora, de madrugada circula uno de cada tres servicios (concesión de la demo).
- Cada circulación tiene un retraso base de cola larga (la mayoría puntual, unos pocos muy
  retrasados) que crece a lo largo del recorrido.
- Cada bloque de 4 h hay 2-4 incidencias activas (infraestructura, meteorología, material,
  obras) sobre estaciones concretas: los trenes que pasan por ellas acumulan retraso extra a
  partir de ese punto, lo que produce retrasos correlacionados por zona, propagación entre
  estaciones consecutivas e incidencias multiservicio que la analítica debe detectar.
- Se generan posiciones (interpoladas entre estaciones), ``DelayRecord`` por estación y un
  histórico de las últimas horas (``history_min``) que sirve de base para los z-scores.
"""
from __future__ import annotations

import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import pairwise

from ccf.data.sources._parse import MADRID
from ccf.data.sources.base import SourceBatch
from ccf.domain.models import DelayRecord, Incident, ServiceType, Severity, Station, TrainPosition

SOURCE = "sample"
NIGHT_START_H = 0      # franja de madrugada con servicio reducido (hora local)
NIGHT_END_H = 6
INCIDENT_BLOCK_H = 4
HISTORY_MIN = 180
ROUTE_FACTOR = 1.15    # trazado real ~15 % más largo que la línea recta
DWELL_MIN = 2.0



# --------------------------------------------------------------------------- catálogo de estaciones

_ST: dict[str, tuple[str, str, float, float]] = {
    # clave: (código, nombre, lat, lon)
    "ATO": ("60000", "Madrid-Puerta de Atocha", 40.4066, -3.6892),
    "CHA": ("17000", "Madrid-Chamartín", 40.4722, -3.6826),
    "BCN": ("71801", "Barcelona-Sants", 41.3792, 2.1404),
    "SEV": ("51003", "Sevilla-Santa Justa", 37.3917, -5.9754),
    "VLC": ("03216", "Valencia-Joaquín Sorolla", 39.4593, -0.3832),
    "ZAR": ("04040", "Zaragoza-Delicias", 41.6582, -0.9116),
    "MAL": ("54413", "Málaga-María Zambrano", 36.7118, -4.4329),
    "COR": ("50500", "Córdoba", 37.8885, -4.7893),
    "CRE": ("37200", "Ciudad Real", 38.9861, -3.9180),
    "PUE": ("37300", "Puertollano", 38.6923, -4.1043),
    "TOL": ("92102", "Toledo", 39.8628, -4.0130),
    "SEG": ("12100", "Segovia-Guiomar", 40.9286, -4.0946),
    "VLL": ("10600", "Valladolid-Campo Grande", 41.6431, -4.7320),
    "PAL": ("14100", "Palencia", 42.0095, -4.5318),
    "LEO": ("15100", "León", 42.5961, -5.5799),
    "BUR": ("11014", "Burgos-Rosa Manzano", 42.3707, -3.6584),
    "VIT": ("11208", "Vitoria-Gasteiz", 42.8417, -2.6733),
    "BIL": ("13200", "Bilbao-Abando", 43.2617, -2.9270),
    "STD": ("14223", "Santander", 43.4593, -3.8105),
    "OVI": ("15211", "Oviedo", 43.3667, -5.8566),
    "GIJ": ("15410", "Gijón", 43.5365, -5.6772),
    "ZAM": ("30100", "Zamora", 41.5126, -5.7404),
    "OUR": ("22100", "Ourense", 42.3528, -7.8697),
    "SCQ": ("31400", "Santiago de Compostela", 42.8710, -8.5446),
    "LCG": ("31412", "A Coruña", 43.3549, -8.4096),
    "VGO": ("22308", "Vigo-Urzáiz", 42.2338, -8.7128),
    "SAL": ("30200", "Salamanca", 40.9706, -5.6527),
    "CAC": ("35400", "Cáceres", 39.4592, -6.3870),
    "MER": ("37500", "Mérida", 38.9206, -6.3509),
    "BJZ": ("37606", "Badajoz", 38.8862, -6.9853),
    "CUE": ("03208", "Cuenca-Fernando Zóbel", 40.0440, -2.1434),
    "ALB": ("60600", "Albacete-Los Llanos", 38.9978, -1.8487),
    "ALC": ("60911", "Alicante-Terminal", 38.3448, -0.4950),
    "MUR": ("61200", "Murcia del Carmen", 37.9757, -1.1293),
    "CTA": ("04104", "Camp de Tarragona", 41.1915, 1.2716),
    "TAR": ("71400", "Tarragona", 41.1110, 1.2525),
    "LLE": ("78400", "Lleida-Pirineus", 41.6206, 0.6327),
    "GIR": ("79300", "Girona", 41.9790, 2.8165),
    "FIG": ("79315", "Figueres-Vilafant", 42.2650, 2.9430),
    "GRA": ("05000", "Granada", 37.1840, -3.6091),
    "ANT": ("02003", "Antequera-Santa Ana", 37.0187, -4.5623),
    "CAS": ("65300", "Castelló de la Plana", 39.9878, -0.0516),
    "JER": ("51405", "Jerez de la Frontera", 36.6900, -6.1287),
    "CAD": ("51400", "Cádiz", 36.5286, -6.2885),
    "HUE": ("43019", "Huelva", 37.2525, -6.9475),
    "HSC": ("74200", "Huesca", 42.1339, -0.4105),
    "PAM": ("80100", "Pamplona/Iruña", 42.8239, -1.6588),
    "ALM": ("56312", "Almería", 36.8346, -2.4560),
}


def stations() -> list[Station]:
    """Catálogo de estaciones del generador."""
    return [Station(code=c, name=n, lat=la, lon=lo) for c, n, la, lo in _ST.values()]


def station_by_name(name: str) -> Station | None:
    return next((s for s in stations() if s.name == name), None)


# --------------------------------------------------------------------------- rutas

@dataclass(frozen=True)
class RouteDef:
    service: ServiceType
    stops: tuple[str, ...]
    headway_min: int
    first_dep_min: int      # primera salida (minutos desde medianoche local)
    number_base: int
    speed_kmh: float
    line: str


_S = ServiceType
ROUTES: tuple[RouteDef, ...] = (
    RouteDef(_S.AVE, ("ATO", "ZAR", "LLE", "CTA", "BCN"), 60, 5 * 60 + 50, 3000, 235, "LAV Madrid-Barcelona"),
    RouteDef(_S.AVE, ("ATO", "ZAR", "BCN", "GIR", "FIG"), 240, 7 * 60 + 5, 3700, 225, "LAV Madrid-Figueres"),
    RouteDef(_S.AVE, ("ATO", "CRE", "PUE", "COR", "SEV"), 60, 6 * 60, 2100, 220, "LAV Madrid-Sevilla"),
    RouteDef(_S.AVE, ("ATO", "COR", "ANT", "MAL"), 90, 6 * 60 + 25, 2400, 215, "LAV Madrid-Málaga"),
    RouteDef(_S.AVE, ("ATO", "CUE", "VLC"), 90, 6 * 60 + 40, 5100, 225, "LAV Madrid-Valencia"),
    RouteDef(_S.AVE, ("ATO", "CUE", "ALB", "ALC"), 120, 7 * 60, 5300, 215, "LAV Madrid-Alicante"),
    RouteDef(_S.AVE, ("ATO", "COR", "ANT", "GRA"), 180, 7 * 60 + 35, 2600, 200, "LAV Madrid-Granada"),
    RouteDef(_S.AVE, ("CHA", "ZAM", "OUR", "SCQ", "LCG"), 120, 7 * 60 + 10, 5700, 205, "LAV Madrid-Galicia"),
    RouteDef(_S.AVE, ("CHA", "SEG", "VLL", "PAL", "LEO"), 120, 6 * 60 + 55, 4100, 210, "LAV Madrid-León"),
    RouteDef(_S.AVE, ("ATO", "CUE", "ALB", "MUR"), 180, 8 * 60, 5500, 195, "LAV Madrid-Murcia"),
    RouteDef(_S.AVLO, ("CHA", "ZAR", "BCN"), 120, 6 * 60 + 30, 6100, 230, "LAV Madrid-Barcelona"),
    RouteDef(_S.AVLO, ("ATO", "COR", "SEV"), 180, 7 * 60 + 15, 6200, 215, "LAV Madrid-Sevilla"),
    RouteDef(_S.AVLO, ("CHA", "CUE", "VLC"), 180, 8 * 60 + 20, 6300, 220, "LAV Madrid-Valencia"),
    RouteDef(_S.AVANT, ("ATO", "TOL"), 60, 6 * 60 + 15, 8000, 150, "LAV Madrid-Toledo"),
    RouteDef(_S.AVANT, ("ATO", "CRE", "PUE"), 90, 6 * 60 + 45, 8100, 190, "LAV Madrid-Sevilla"),
    RouteDef(_S.AVANT, ("SEV", "COR", "ANT", "MAL"), 120, 6 * 60 + 35, 8200, 180, "LAV Sevilla-Málaga"),
    RouteDef(_S.AVANT, ("CHA", "SEG", "VLL"), 90, 6 * 60 + 20, 8300, 190, "LAV Madrid-Valladolid"),
    RouteDef(_S.AVANT, ("BCN", "GIR", "FIG"), 90, 6 * 60 + 5, 8400, 170, "LAV Barcelona-Figueres"),
    RouteDef(_S.AVANT, ("OUR", "SCQ", "LCG"), 90, 6 * 60 + 50, 8500, 160, "Eje Atlántico"),
    RouteDef(_S.ALVIA, ("CHA", "VLL", "LEO", "OVI", "GIJ"), 180, 7 * 60 + 30, 4300, 140, "Madrid-Asturias"),
    RouteDef(_S.ALVIA, ("CHA", "VLL", "BUR", "VIT", "BIL"), 180, 8 * 60 + 5, 4400, 135, "Madrid-Bilbao"),
    RouteDef(_S.ALVIA, ("CHA", "VLL", "PAL", "STD"), 240, 8 * 60 + 40, 4500, 130, "Madrid-Santander"),
    RouteDef(_S.ALVIA, ("ATO", "COR", "SEV", "JER", "CAD"), 240, 9 * 60, 2200, 150, "Madrid-Cádiz"),
    RouteDef(_S.ALVIA, ("ATO", "ZAR", "PAM"), 240, 9 * 60 + 25, 3300, 150, "Madrid-Pamplona"),
    RouteDef(_S.ALVIA, ("CHA", "SAL"), 240, 8 * 60 + 15, 4600, 130, "Madrid-Salamanca"),
    RouteDef(_S.ALVIA, ("ATO", "COR", "SEV", "HUE"), 360, 10 * 60, 2300, 145, "Madrid-Huelva"),
    RouteDef(_S.EUROMED, ("BCN", "TAR", "CAS", "VLC", "ALC"), 120, 6 * 60 + 40, 1100, 140,
             "Corredor Mediterráneo"),
    RouteDef(_S.INTERCITY, ("ATO", "CAC", "MER", "BJZ"), 240, 7 * 60 + 20, 300, 115, "Madrid-Extremadura"),
    RouteDef(_S.INTERCITY, ("ZAR", "LLE", "TAR", "BCN"), 240, 7 * 60 + 50, 600, 110, "Zaragoza-Barcelona"),
    RouteDef(_S.MEDIA_DISTANCIA, ("SEV", "JER", "CAD"), 90, 6 * 60 + 10, 13000, 95, "Sevilla-Cádiz"),
    RouteDef(_S.MEDIA_DISTANCIA, ("SEV", "HUE"), 180, 7 * 60 + 5, 13200, 90, "Sevilla-Huelva"),
    RouteDef(_S.MEDIA_DISTANCIA, ("ZAR", "HSC"), 120, 6 * 60 + 55, 18300, 95, "Zaragoza-Huesca"),
    RouteDef(_S.MEDIA_DISTANCIA, ("GRA", "ALM"), 240, 7 * 60 + 45, 13600, 85, "Granada-Almería"),
    RouteDef(_S.MEDIA_DISTANCIA, ("VLL", "SAL"), 180, 7 * 60 + 25, 18100, 90, "Valladolid-Salamanca"),
    RouteDef(_S.MEDIA_DISTANCIA, ("MER", "BJZ"), 180, 7 * 60 + 35, 17400, 85, "Mérida-Badajoz"),
    RouteDef(_S.MEDIA_DISTANCIA, ("SCQ", "VGO"), 60, 6 * 60 + 25, 12500, 110, "Eje Atlántico"),
    RouteDef(_S.REGIONAL, ("BCN", "GIR", "FIG"), 60, 5 * 60 + 45, 15100, 80, "R11 Barcelona-Portbou"),
    RouteDef(_S.REGIONAL, ("LLE", "TAR"), 120, 6 * 60 + 15, 15600, 75, "R14 Lleida-Tarragona"),
    RouteDef(_S.REGIONAL, ("VLC", "CAS"), 60, 6 * 60, 18700, 80, "Valencia-Castelló"),
    RouteDef(_S.REGIONAL, ("ALC", "MUR"), 120, 6 * 60 + 30, 18900, 75, "Alicante-Murcia"),
    RouteDef(_S.REGIONAL, ("OVI", "GIJ"), 60, 6 * 60 + 5, 16300, 70, "Oviedo-Gijón"),
    RouteDef(_S.REGIONAL, ("OUR", "VGO"), 180, 7 * 60 + 40, 12700, 80, "Ourense-Vigo"),
    RouteDef(_S.REGIONAL, ("VIT", "BIL"), 180, 7 * 60 + 10, 16700, 70, "Vitoria-Bilbao"),
)

# Multiplicador de la cola de retrasos por producto (alta velocidad más puntual).
_DELAY_SCALE: dict[ServiceType, float] = {
    _S.AVE: 0.8, _S.AVLO: 0.9, _S.AVANT: 0.8, _S.ALVIA: 1.1, _S.EUROMED: 1.0, _S.INTERCITY: 1.2,
    _S.MEDIA_DISTANCIA: 1.3, _S.REGIONAL: 1.3,
}


# --------------------------------------------------------------------------- incidencias

@dataclass(frozen=True)
class IncidentDef:
    key: str
    title: str
    description: str
    category: str
    severity: Severity
    stops: tuple[str, ...]
    line: str
    magnitude_min: float


INCIDENT_CATALOG: tuple[IncidentDef, ...] = (
    IncidentDef("CAT-CRE", "Avería de catenaria entre Ciudad Real y Puertollano",
                "Fallo en la alimentación eléctrica de la catenaria. Circulación por vía única con "
                "limitación de velocidad.", "infraestructura", Severity.HIGH, ("CRE", "PUE"),
                "LAV Madrid-Sevilla", 28),
    IncidentDef("MET-NOR", "Temporal de nieve y viento en la meseta norte",
                "Rachas superiores a 80 km/h y acumulación de nieve. Marcha a la vista en varios tramos.",
                "meteorologia", Severity.MEDIUM, ("BUR", "PAL", "LEO"), "Madrid-Valladolid-León/Burgos", 22),
    IncidentDef("MAT-ZAR", "Tren averiado en las inmediaciones de Zaragoza-Delicias",
                "Avería de material rodante de un tren de alta velocidad que ocupa la vía. "
                "Se organiza el transbordo de viajeros.", "material", Severity.HIGH, ("ZAR",),
                "LAV Madrid-Barcelona", 32),
    IncidentDef("OBR-MED", "Obras de renovación de vía en el Corredor Mediterráneo",
                "Trabajos programados con limitación temporal de velocidad entre Tarragona y Castelló.",
                "obras", Severity.LOW, ("TAR", "CAS"), "Corredor Mediterráneo", 14),
    IncidentDef("ENC-BCN", "Incidencia en el enclavamiento de Barcelona-Sants",
                "Fallo en el sistema de enclavamiento que obliga a regular la entrada y salida de trenes.",
                "infraestructura", Severity.HIGH, ("BCN",), "Nodo de Barcelona", 20),
    IncidentDef("MET-VLC", "Lluvias intensas (DANA) en la Comunitat Valenciana",
                "Aviso rojo por precipitaciones. Revisión preventiva de trincheras y pasos inferiores.",
                "meteorologia", Severity.HIGH, ("VLC", "CUE"), "LAV Madrid-Valencia", 26),
    IncidentDef("SEN-OUR", "Fallo de señalización en Ourense",
                "Fallo en el sistema ERTMS. Circulación con autorización verbal del puesto de mando.",
                "infraestructura", Severity.MEDIUM, ("OUR", "SCQ"), "LAV Madrid-Galicia", 24),
    IncidentDef("OBR-ANT", "Limitación temporal de velocidad entre Córdoba y Antequera",
                "Trabajos nocturnos de mantenimiento de vía prolongados en horario diurno.",
                "obras", Severity.LOW, ("ANT",), "LAV Córdoba-Málaga", 12),
)


# --------------------------------------------------------------------------- utilidades


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def _coords(key: str) -> tuple[float, float]:
    return _ST[key][2], _ST[key][3]


@cache
def stop_offsets(stops: tuple[str, ...], speed_kmh: float) -> tuple[tuple[float, float], ...]:
    """(llegada, salida) en minutos desde la salida de origen, para cada parada."""
    out: list[tuple[float, float]] = [(0.0, 0.0)]
    for prev, cur in pairwise(stops):
        run = haversine_km(_coords(prev), _coords(cur)) * ROUTE_FACTOR / speed_kmh * 60.0
        arr = out[-1][1] + max(run, 6.0)
        out.append((arr, arr + DWELL_MIN))
    last_arr = out[-1][0]
    out[-1] = (last_arr, last_arr)
    return tuple(out)


def _long_tail_delay(rng: random.Random, scale: float) -> float:
    """Retraso final de cola larga: ~2/3 puntual, ~1 % muy retrasado (45-120 min)."""
    u = rng.random()
    if u < 0.66:
        base = rng.uniform(-1.0, 2.0)
    elif u < 0.88:
        base = rng.uniform(2.0, 6.0)
    elif u < 0.96:
        base = rng.uniform(6.0, 13.0)
    elif u < 0.988:
        base = rng.uniform(15.0, 35.0)
    else:
        base = rng.uniform(45.0, 120.0)
    return base * scale if base > 0 else base


# --------------------------------------------------------------------------- modelo de circulación

@dataclass(frozen=True)
class ActiveIncident:
    definition: IncidentDef
    incident_id: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Journey:
    route: RouteDef
    stops: tuple[str, ...]
    number: str
    train_id: str
    departure: datetime          # UTC
    offsets: tuple[tuple[float, float], ...]

    @property
    def total_min(self) -> float:
        return self.offsets[-1][0]

    def scheduled_at(self, idx: int) -> datetime:
        arr = self.offsets[idx][0] if idx > 0 else self.offsets[0][1]
        return self.departure + timedelta(minutes=arr)


class SampleGenerator:
    """Genera un lote de datos para un instante dado. Sin estado: todo deriva de (seed, now)."""

    def __init__(self, seed: int = 42, history_min: int = HISTORY_MIN) -> None:
        self.seed = seed
        self.history_min = history_min

    # ---- incidencias --------------------------------------------------------------------
    def _block(self, now: datetime, shift: int = 0) -> tuple[datetime, str]:
        local = now.astimezone(MADRID)
        start_h = (local.hour // INCIDENT_BLOCK_H) * INCIDENT_BLOCK_H
        start = local.replace(hour=start_h, minute=0, second=0, microsecond=0)
        start = start + timedelta(hours=INCIDENT_BLOCK_H * shift)
        return start.astimezone(UTC), start.strftime("%Y%m%d%H")

    def incidents_for_block(self, now: datetime, shift: int = 0) -> list[ActiveIncident]:
        start, key = self._block(now, shift)
        rng = random.Random(f"{self.seed}|inc|{key}")
        chosen = rng.sample(INCIDENT_CATALOG, rng.randint(2, 4))
        end = start + timedelta(hours=INCIDENT_BLOCK_H, minutes=30)
        return [ActiveIncident(inc, f"SMP-{key}-{inc.key}", start - timedelta(minutes=rng.randint(20, 100)),
                               end) for inc in chosen]

    # ---- horarios -----------------------------------------------------------------------
    def journeys(self, start: datetime, end: datetime) -> list[Journey]:
        """Circulaciones cuya salida programada cae en [start, end] (UTC)."""
        out: list[Journey] = []
        day0 = start.astimezone(MADRID).date() - timedelta(days=1)
        days = (end.astimezone(MADRID).date() - day0).days + 1
        for d in range(days):
            day = day0 + timedelta(days=d)
            midnight = datetime(day.year, day.month, day.day, tzinfo=MADRID)
            for route in ROUTES:
                for direction in (0, 1):
                    out.extend(self._route_journeys(route, direction, midnight, start, end))
        return out

    def _route_journeys(self, route: RouteDef, direction: int, midnight: datetime,
                        start: datetime, end: datetime) -> list[Journey]:
        stops = route.stops if direction == 0 else tuple(reversed(route.stops))
        offsets = stop_offsets(stops, route.speed_kmh)
        first = route.first_dep_min % route.headway_min + (7 if direction else 0)
        out = []
        for k, minute in enumerate(range(first, 24 * 60, route.headway_min)):
            hour = minute // 60
            if NIGHT_START_H <= hour < NIGHT_END_H and k % 3:
                continue        # madrugada: solo uno de cada tres
            dep = (midnight + timedelta(minutes=minute)).astimezone(UTC)
            if not (start <= dep <= end):
                continue
            number = f"{route.number_base + 2 * k + direction:05d}"
            tag = midnight.strftime("%Y%m%d")
            out.append(Journey(route, stops, number, f"{number}-{tag}", dep, offsets))
        return out

    # ---- retrasos -----------------------------------------------------------------------
    def _base_delay(self, j: Journey) -> float:
        rng = random.Random(f"{self.seed}|{j.train_id}")
        return _long_tail_delay(rng, _DELAY_SCALE.get(j.route.service, 1.0))

    def _incident_hits(self, j: Journey, incidents: list[ActiveIncident]) -> list[tuple[float, float, str]]:
        """(progreso del punto de la incidencia, magnitud, incident_id) para cada incidencia en ruta."""
        hits = []
        for inc in incidents:
            idxs = [i for i, s in enumerate(j.stops) if s in inc.definition.stops]
            if not idxs:
                continue
            idx = idxs[0]
            when = j.scheduled_at(idx)
            if not (inc.start - timedelta(minutes=30) <= when <= inc.end):
                continue
            rng = random.Random(f"{self.seed}|{j.train_id}|{inc.incident_id}")
            mag = inc.definition.magnitude_min * rng.uniform(0.5, 1.2)
            progress = j.offsets[idx][0] / j.total_min if j.total_min else 0.0
            hits.append((progress, mag, inc.incident_id))
        return hits

    def incident_contrib(self, j: Journey, progress: float, incidents: list[ActiveIncident]
                         ) -> dict[str, float]:
        """Minutos de retraso que aporta cada incidencia al tren en ``progress``.

        El efecto empieza poco antes del punto afectado (trenes retenidos) y es completo
        desde ese punto en adelante (el retraso ya no se recupera).
        """
        out: dict[str, float] = {}
        for p_inc, mag, inc_id in self._incident_hits(j, incidents):
            ramp = min(1.0, max(0.0, (progress - p_inc) / 0.08 + 1.0))
            if ramp > 0:
                out[inc_id] = mag * ramp
        return out

    def delay_at(self, j: Journey, progress: float, incidents: list[ActiveIncident]) -> float:
        """Retraso (min) del tren al alcanzar ``progress`` (fracción del tiempo de viaje)."""
        base = self._base_delay(j)
        delay = base * (0.25 + 0.75 * progress) if base > 0 else base
        return round(delay + sum(self.incident_contrib(j, progress, incidents).values()), 1)

    # ---- posición -----------------------------------------------------------------------
    def position(self, j: Journey, eff_min: float) -> tuple[float, float, str | None]:
        """(lat, lon, siguiente estación) a ``eff_min`` minutos de recorrido efectivo."""
        for i in range(len(j.stops) - 1):
            dep_i = j.offsets[i][1]
            arr_next = j.offsets[i + 1][0]
            if eff_min < dep_i or (i == 0 and eff_min <= 0):
                lat, lon = _coords(j.stops[i])
                return lat, lon, _ST[j.stops[i + 1]][1]
            if eff_min < arr_next:
                frac = (eff_min - dep_i) / max(arr_next - dep_i, 1e-6)
                (la1, lo1), (la2, lo2) = _coords(j.stops[i]), _coords(j.stops[i + 1])
                return la1 + (la2 - la1) * frac, lo1 + (lo2 - lo1) * frac, _ST[j.stops[i + 1]][1]
        lat, lon = _coords(j.stops[-1])
        return lat, lon, None

    def progress(self, j: Journey, now: datetime, incidents: list[ActiveIncident]
                 ) -> tuple[float, float] | None:
        """(minutos efectivos recorridos, retraso actual) o None si no está en circulación."""
        elapsed = (now - j.departure).total_seconds() / 60.0
        if elapsed < 0 or not j.total_min:
            return None
        eff = elapsed - max(self.delay_at(j, min(elapsed / j.total_min, 1.0), incidents), 0.0)
        if eff > j.total_min:
            return None
        if eff <= 0:   # aún retenido en origen: lleva al menos ``elapsed`` minutos de retraso
            return 0.0, max(elapsed, self.delay_at(j, 0.0, incidents))
        return eff, self.delay_at(j, eff / j.total_min, incidents)

    def _train(self, j: Journey, now: datetime, incidents: list[ActiveIncident]) -> TrainPosition | None:
        state = self.progress(j, now, incidents)
        if state is None:
            return None
        eff, delay = state
        lat, lon, nxt = self.position(j, eff)
        return TrainPosition(
            train_id=j.train_id, train_number=j.number, service_type=j.route.service, operator="Renfe",
            origin=_ST[j.stops[0]][1], destination=_ST[j.stops[-1]][1], lat=round(lat, 5),
            lon=round(lon, 5), next_station=nxt, delay_min=round(delay, 1), updated_at=now, source=SOURCE,
        )

    def _delay_records(self, j: Journey, now: datetime, since: datetime,
                       incidents: list[ActiveIncident]) -> list[DelayRecord]:
        out = []
        for idx, key in enumerate(j.stops):
            progress = j.offsets[idx][0] / j.total_min if j.total_min else 0.0
            delay = self.delay_at(j, progress, incidents)
            scheduled = j.scheduled_at(idx)
            observed = scheduled + timedelta(minutes=max(delay, 0.0) if idx == 0 else delay)
            if observed > now or observed < since:
                continue
            code, name, _, _ = _ST[key]
            out.append(DelayRecord(
                train_id=j.train_id, train_number=j.number, service_type=j.route.service,
                station_code=code, station_name=name, scheduled=scheduled,
                delay_min=max(delay, 0.0) if idx == 0 else delay, observed_at=observed, source=SOURCE,
            ))
        return out

    # ---- lote completo ------------------------------------------------------------------
    def generate(self, now: datetime | None = None) -> SourceBatch:
        now = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
        incidents = self.incidents_for_block(now)
        since = now - timedelta(minutes=self.history_min)
        journeys = self.journeys(since - timedelta(hours=8), now)
        batch = SourceBatch(source=SOURCE, stations=stations())
        affected: dict[str, set[str]] = {i.incident_id: set() for i in incidents}
        for j in journeys:
            train = self._train(j, now, incidents)
            if train is not None:
                batch.trains.append(train)
                state = self.progress(j, now, incidents)
                eff = state[0] if state else 0.0
                for inc_id, minutes in self.incident_contrib(j, eff / j.total_min, incidents).items():
                    if minutes >= 3.0:
                        affected[inc_id].add(j.number)
            batch.delays.extend(self._delay_records(j, now, since, incidents))
        batch.incidents = self._incidents(now, incidents, affected)
        batch.meta = {"seed": self.seed, "generated_at": now.isoformat()}
        return batch

    def _incidents(self, now: datetime, active: list[ActiveIncident],
                   affected: dict[str, set[str]]) -> list[Incident]:
        out = [self._to_incident(inc, sorted(affected.get(inc.incident_id, set())), True) for inc in active]
        current_keys = {i.definition.key for i in active}
        block_start, _ = self._block(now)
        for prev in self.incidents_for_block(now, shift=-1):
            if prev.definition.key not in current_keys:
                resolved = ActiveIncident(prev.definition, prev.incident_id, prev.start, block_start)
                out.append(self._to_incident(resolved, [], False))
        return out

    @staticmethod
    def _to_incident(inc: ActiveIncident, services: list[str], active: bool) -> Incident:
        d = inc.definition
        return Incident(
            incident_id=inc.incident_id, title=d.title, description=d.description, category=d.category,
            severity=d.severity, line=d.line, stations=[_ST[s][1] for s in d.stops],
            affected_services=services, start=inc.start, end=inc.end, active=active, source=SOURCE,
        )


class SampleSource:
    """Adaptador con la misma interfaz que las fuentes HTTP (``name`` + ``fetch()``)."""

    name = SOURCE

    def __init__(self, seed: int = 42, clock: Callable[[], datetime] | None = None) -> None:
        self.generator = SampleGenerator(seed)
        self.clock = clock or (lambda: datetime.now(UTC))

    def fetch(self) -> SourceBatch:
        return self.generator.generate(self.clock())


def generate(now: datetime | None = None, seed: int = 42) -> SourceBatch:
    """Atajo funcional: lote sintético para ``now`` con la semilla dada."""
    return SampleGenerator(seed).generate(now)
