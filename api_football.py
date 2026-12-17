"""Extractor de partidos y estadísticas históricas usando la API REST de API-Football v3."""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from database import (
    DEFAULT_DB_PATH,
    EstadisticaHistorica,
    PartidoObjetivo,
    ResultadoExtraccion,
    get_connection,
    init_db,
)

API_BASE_URL = "https://v3.football.api-sports.io"
BOGOTA_TZ = ZoneInfo("America/Bogota")
DEFAULT_FAVORITES_PATH = Path("config") / "favoritos.json"
DEFAULT_STATE_PATH = Path("state.json")
MIN_REMAINING_QUOTA = 5
SIMILITUD_MINIMA_EQUIPO = 0.72
MARGEN_AMBIGUEDAD = 0.02

DEFAULT_STARTER_FAVORITES = [
    "Real Madrid",
    "Barcelona",
    "Bayern Múnich",
    "Manchester City",
    "Liverpool",
    "Arsenal",
    "Inter",
    "PSG",
    "Atlético Nacional",
    "Millonarios",
]

# Mapeo de nombres de métricas de API-Football v3 al esquema en español de SQLite.
STAT_NAME_MAP: dict[str, str] = {
    "Ball Possession": "Posesión",
    "Total Shots": "Remates totales",
    "Shots on Goal": "Remates a puerta",
    "Shots off Goal": "Remates fuera",
    "Blocked Shots": "Remates rechazados",
    "Shots insidebox": "Remates dentro del área",
    "Shots outsidebox": "Remates fuera del área",
    "Corner Kicks": "Córneres",
    "Offsides": "Fueras de juego",
    "Fouls": "Faltas",
    "Yellow Cards": "Tarjetas amarillas",
    "Red Cards": "Tarjetas rojas",
    "Goalkeeper Saves": "Paradas",
    "Total passes": "Pases",
    "Passes accurate": "Pases acertados",
    "Passes %": "Precisión de pases",
    "expected_goals": "Goles esperados (xG)",
    "goals_prevented": "Goles evitados",
}

# Grupos de equivalencias entre nombres de Flashscore (es-CO) y API-Football (inglés/oficial).
ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("bayern munich", "bayern munchen", "fc bayern munich", "fc bayern munchen"),
    ("manchester utd", "manchester united"),
    ("psg", "paris saint germain", "paris sg"),
    ("oporto", "porto", "fc porto"),
    ("napoles", "napoli", "ssc napoli"),
    ("marsella", "marseille", "olympique marseille", "olympique de marseille"),
    ("monaco", "as monaco"),
    ("club brujas", "club brugge", "club brugge kv"),
    ("atletico de madrid", "atletico madrid"),
    ("atletico mg", "atletico mineiro", "atletico-mg"),
    ("atl nacional", "atletico nacional"),
    ("ind santa fe", "santa fe", "independiente santa fe"),
    ("dep tachira", "deportivo tachira"),
    ("boca jrs", "boca juniors"),
    ("inter", "inter milan", "internazionale", "fc internazionale milano"),
    ("roma", "as roma"),
    ("stade rennais", "rennes", "stade rennais fc"),
    ("nijmegen", "nec nijmegen"),
    ("shakhtar", "shakhtar donetsk"),
    ("al nassr riyadh", "al nassr", "al-nassr"),
    ("al hilal", "al-hilal", "al hilal saudi fc"),
    ("los angeles galaxy", "la galaxy"),
    ("inter bogota", "internacional de bogota"),
    ("ee uu", "usa", "united states"),
    ("paises bajos", "netherlands", "holland"),
    ("inglaterra", "england"),
    ("alemania", "germany"),
    ("francia", "france"),
    ("espana", "spain"),
    ("italia", "italy"),
    ("belgica", "belgium"),
    ("dinamarca", "denmark"),
    ("turquia", "turkey", "turkiye"),
    ("croacia", "croatia"),
    ("japon", "japan"),
    ("egipto", "egypt"),
    ("marruecos", "morocco"),
    ("brasil", "brazil"),
    ("noruega", "norway"),
    ("escocia", "scotland"),
    ("suiza", "switzerland"),
    ("grecia", "greece"),
    ("polonia", "poland"),
    ("rusia", "russia"),
    ("ucrania", "ukraine"),
    ("arabia saudi", "saudi arabia", "saudi-arabia"),
    ("republica checa", "czech republic", "czechia"),
    ("corea del sur", "south korea"),
    ("suecia", "sweden"),
    ("venezuela f", "venezuela w"),
    ("colombia f", "colombia w"),
)

# Prefijos de competiciones internacionales en Flashscore (sin país único).
COMPETICIONES_INTERNACIONALES = {
    "europa",
    "mundial",
    "sudamerica",
    "norte y centroamerica",
    "asia",
    "africa",
    "oceania",
    "world",
}

GENERIC_CLUB_TOKENS = {
    "fc",
    "sc",
    "cf",
    "ac",
    "as",
    "cd",
    "rc",
    "rcd",
    "afc",
    "kv",
    "sk",
    "fk",
    "nk",
    "bk",
    "ik",
    "if",
    "sv",
    "tsg",
    "vfb",
    "vfl",
    "fsv",
    "bsc",
    "ssc",
    "us",
    "ud",
    "sd",
    "ca",
    "ec",
    "de",
    "del",
    "la",
}

CHAR_TRANSLATIONS = str.maketrans(
    {
        "ı": "i",
        "İ": "i",
        "ø": "o",
        "Ø": "o",
        "ß": "ss",
        "æ": "ae",
        "Æ": "ae",
        "œ": "oe",
        "Œ": "oe",
        "ł": "l",
        "Ł": "l",
        "đ": "d",
        "Đ": "d",
    }
)

logger = logging.getLogger(__name__)


@dataclass
class EmparejamientoHibrido:
    """Resultado de emparejar un partido de Flashscore con API-Football."""

    partido_flashscore: PartidoObjetivo
    partido_api: PartidoObjetivo | None = None
    fixture_id: int | None = None
    home_id: int | None = None
    away_id: int | None = None
    pais_liga_api: str = ""
    estado: str = "EMPAREJADO"  # EMPAREJADO, INVERTIDO, SIN MATCH, AMBIGUO
    motivo: str = ""
    puntaje: float = 0.0


@dataclass
class ResultadoHibrido(ResultadoExtraccion):
    """Extiende ResultadoExtraccion con métricas del emparejamiento híbrido."""

    partidos_detectados: int = 0
    partidos_emparejados: int = 0
    partidos_omitidos: int = 0
    peticiones_restantes: int | None = None
    emparejamientos: list[EmparejamientoHibrido] = field(default_factory=list)


class QuotaLowError(RuntimeError):
    """Se lanza cuando la cuota diaria restante de API-Football cae por debajo del umbral seguro."""


def normalizar_nombre_equipo(nombre: str) -> str:
    """Normaliza un nombre de equipo eliminando tildes, puntuación y abreviaturas comunes."""
    if not nombre:
        return ""
    translit = nombre.translate(CHAR_TRANSLATIONS)
    sin_tildes = "".join(
        ch for ch in unicodedata.normalize("NFKD", translit) if not unicodedata.combining(ch)
    )
    limpio = sin_tildes.lower()
    limpio = re.sub(r"[-./'’]+", " ", limpio)
    limpio = re.sub(r"\butd\b", "united", limpio)
    limpio = re.sub(r"\bdep\b", "deportivo", limpio)
    limpio = re.sub(r"\batl\b", "atletico", limpio)
    limpio = re.sub(r"\bind\b", "independiente", limpio)
    limpio = re.sub(r"\bjrs\b", "juniors", limpio)
    limpio = re.sub(r"\bmunchen\b", "munich", limpio)
    limpio = re.sub(r"\bnapoles\b", "napoli", limpio)
    limpio = re.sub(r"\bsub\s*(\d+)\b", r"u\1", limpio)
    limpio = re.sub(r"\bol\b", "olympic", limpio)
    limpio = re.sub(r"\s+", " ", limpio).strip()
    return limpio


def _construir_indice_aliases() -> dict[str, set[str]]:
    indice: dict[str, set[str]] = {}
    for grupo in ALIAS_GROUPS:
        norm_grupo = {normalizar_nombre_equipo(item) for item in grupo}
        for clave in norm_grupo:
            indice.setdefault(clave, set()).update(norm_grupo)
    return indice


ALIAS_INDEX = _construir_indice_aliases()


def expandir_claves_equipo(nombre: str) -> set[str]:
    """Devuelve todas las claves normalizadas equivalentes para comparar un equipo."""
    base = normalizar_nombre_equipo(nombre)
    if not base:
        return set()
    claves = {base}
    if base in ALIAS_INDEX:
        claves.update(ALIAS_INDEX[base])

    sin_prefijos = " ".join(
        tok for tok in base.split() if tok not in {"fc", "cf", "sc", "ac", "as", "cd", "ssc", "kv"}
    ).strip()
    if sin_prefijos and sin_prefijos != base:
        claves.add(sin_prefijos)
        if sin_prefijos in ALIAS_INDEX:
            claves.update(ALIAS_INDEX[sin_prefijos])
    return claves


def _marcador_categoria(norm_nombre: str) -> str:
    """Detecta categoría juvenil/femenina/filial para evitar falsos cruces."""
    tokens = norm_nombre.split()
    for tok in tokens:
        if re.fullmatch(r"u\d{2}", tok):
            return tok
    if tokens and tokens[-1] in {"w", "f", "women", "femenino", "femenina"}:
        return "women"
    if tokens and tokens[-1] in {"b", "ii"}:
        return f"reserve_{tokens[-1]}"
    return "senior"


def _tokens_nucleo(norm_nombre: str) -> list[str]:
    tokens = [t for t in norm_nombre.split() if t not in GENERIC_CLUB_TOKENS]
    return tokens or norm_nombre.split()


def calcular_similitud_equipos(nombre_a: str, nombre_b: str) -> float:
    """Calcula la similitud [0, 1] entre dos nombres de equipo con normalización y aliases."""
    norm_a = normalizar_nombre_equipo(nombre_a)
    norm_b = normalizar_nombre_equipo(nombre_b)
    if not norm_a or not norm_b:
        return 0.0

    if _marcador_categoria(norm_a) != _marcador_categoria(norm_b):
        return 0.0

    if expandir_claves_equipo(nombre_a) & expandir_claves_equipo(nombre_b):
        return 1.0

    core_a = _tokens_nucleo(norm_a)
    core_b = _tokens_nucleo(norm_b)
    str_core_a = " ".join(core_a)
    str_core_b = " ".join(core_b)

    ratio_full = SequenceMatcher(None, norm_a, norm_b).ratio()
    ratio_core = SequenceMatcher(None, str_core_a, str_core_b).ratio()

    # Similitud por tokens (útil cuando cambia orden o hay un prefijo/ciudad extra).
    shorter, longer = (core_a, core_b) if len(core_a) <= len(core_b) else (core_b, core_a)
    token_scores = [
        max(SequenceMatcher(None, tok_s, tok_l).ratio() for tok_l in longer)
        for tok_s in shorter
    ]
    avg_token = sum(token_scores) / len(token_scores)
    len_penalty = len(shorter) / len(longer)
    token_combo = 0.65 * avg_token + 0.35 * len_penalty

    return max(ratio_full, ratio_core, 0.55 * ratio_core + 0.45 * token_combo)


def _extraer_pais_competicion(competicion: str) -> str:
    """Extrae el prefijo de país desde 'PAÍS: Liga' en Flashscore si no es internacional."""
    if not competicion or ":" not in competicion:
        return ""
    prefijo = normalizar_nombre_equipo(competicion.split(":", 1)[0])
    if not prefijo or prefijo in COMPETICIONES_INTERNACIONALES:
        return ""
    return prefijo


def _paises_coinciden(pais_fs: str, pais_api: str) -> bool:
    """Compara el país de Flashscore (en español) contra league.country de API-Football."""
    if not pais_fs or not pais_api:
        return False
    return bool(expandir_claves_equipo(pais_fs) & expandir_claves_equipo(pais_api))


def extraer_equipos_desde_state(state_path: str | Path = DEFAULT_STATE_PATH) -> list[str]:
    """Extrae los nombres de equipos de fútbol desde localStorage (myTeams_participants2)."""
    path = Path(state_path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("No se pudo leer %s para migrar favoritos: %s", path, exc)
        return []

    equipos: list[str] = []
    vistos: set[str] = set()
    for origin in data.get("origins", []):
        for item in origin.get("localStorage", []):
            if item.get("name") != "myTeams_participants2":
                continue
            try:
                parsed = json.loads(item.get("value", "{}"))
            except json.JSONDecodeError:
                continue
            futbol = parsed.get("1", {})
            if not isinstance(futbol, dict):
                continue
            for info in futbol.values():
                if isinstance(info, dict) and info.get("sportId", 1) == 1:
                    nombre = (info.get("name") or "").strip()
                    if nombre and nombre not in vistos:
                        vistos.add(nombre)
                        equipos.append(nombre)
    return sorted(equipos, key=lambda s: s.casefold())


def cargar_o_migrar_favoritos(
    config_path: str | Path = DEFAULT_FAVORITES_PATH,
    state_path: str | Path = DEFAULT_STATE_PATH,
) -> list[str]:
    """Carga config/favoritos.json o lo genera automáticamente desde state.json / plantilla."""
    dest = Path(config_path)
    if dest.exists():
        raw = json.loads(dest.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        raise ValueError(f"{dest} debe contener una lista JSON de nombres de equipos.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    equipos = extraer_equipos_desde_state(state_path)
    if equipos:
        logger.info("Migrados %d equipos de fútbol desde %s a %s", len(equipos), state_path, dest)
    else:
        equipos = list(DEFAULT_STARTER_FAVORITES)
        logger.info("Creado %s con lista inicial editable (%d equipos).", dest, len(equipos))

    dest.write_text(json.dumps(equipos, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return equipos


def _formatear_fecha_bogota(iso_date: str) -> tuple[str, str]:
    """Devuelve (DD.MM.YYYY HH:MM, HH:MM) en America/Bogota a partir de fecha ISO."""
    if not iso_date:
        return "", ""
    try:
        dt = datetime.fromisoformat(iso_date.replace("Z", "+00:00")).astimezone(BOGOTA_TZ)
        return dt.strftime("%d.%m.%Y %H:%M"), dt.strftime("%H:%M")
    except ValueError:
        return iso_date, ""


class ApiFootballExtractor:
    """Cliente de API-Football v3 con caché en SQLite y control estricto de cuota diaria."""

    def __init__(
        self,
        *,
        db_path: str | Path = DEFAULT_DB_PATH,
        favorites_path: str | Path = DEFAULT_FAVORITES_PATH,
        state_path: str | Path = DEFAULT_STATE_PATH,
        min_remaining_quota: int = MIN_REMAINING_QUOTA,
        timeout_seconds: int = 30,
    ) -> None:
        load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")
        api_key = (os.getenv("API_FOOTBALL_KEY") or "").strip()
        if not api_key:
            raise RuntimeError(
                "No se encontró API_FOOTBALL_KEY en el entorno o en el archivo .env."
            )

        self.db_path = Path(db_path)
        self.favorites_path = Path(favorites_path)
        self.state_path = Path(state_path)
        self.min_remaining_quota = min_remaining_quota
        self.timeout_seconds = timeout_seconds
        self.remaining_requests: int | None = None
        self.requests_made: int = 0

        self.session = requests.Session()
        self.session.headers.update({"x-apisports-key": api_key})

    def _verificar_cuota_antes(self) -> None:
        if self.remaining_requests is not None and self.remaining_requests < self.min_remaining_quota:
            raise QuotaLowError(
                f"Cuota diaria baja ({self.remaining_requests} peticiones restantes < {self.min_remaining_quota})."
            )

    def _get(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        """Ejecuta una petición GET controlada y actualiza el conteo de cuota diaria."""
        self._verificar_cuota_antes()
        url = f"{API_BASE_URL}/{endpoint.lstrip('/')}"
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout_seconds)
            self.requests_made += 1
        except requests.RequestException as exc:
            raise RuntimeError(f"Error de red consultando {url}: {exc}") from exc

        rem_header = resp.headers.get("x-ratelimit-requests-remaining")
        if rem_header is not None:
            try:
                self.remaining_requests = int(rem_header)
                logger.info(
                    "API-Football [%s] -> peticiones restantes hoy: %d",
                    endpoint,
                    self.remaining_requests,
                )
            except ValueError:
                logger.debug("Header x-ratelimit-requests-remaining no numérico: %r", rem_header)

        if resp.status_code >= 400:
            raise RuntimeError(
                f"Error HTTP {resp.status_code} en {url}: {resp.text[:300]}"
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Respuesta no JSON desde {url}: {resp.text[:300]}") from exc

        errors = payload.get("errors")
        if errors:
            raise RuntimeError(f"API-Football devolvió error en {endpoint}: {errors}")

        return payload

    def _construir_set_favoritos(self) -> set[str]:
        equipos = cargar_o_migrar_favoritos(self.favorites_path, self.state_path)
        claves: set[str] = set()
        for nombre in equipos:
            claves.update(expandir_claves_equipo(nombre))
        logger.info("Cargados %d equipos favoritos desde %s", len(equipos), self.favorites_path)
        return claves

    @staticmethod
    def _es_favorito(nombre_equipo: str, claves_favoritas: set[str]) -> bool:
        return bool(expandir_claves_equipo(nombre_equipo) & claves_favoritas)

    def _cargar_cache_sqlite(self) -> dict[str, list[dict[str, Any]]]:
        """Carga registros previos por url_partido_historico para evitar re-consultar estadísticas."""
        init_db(self.db_path)
        cache: dict[str, list[dict[str, Any]]] = {}
        with get_connection(self.db_path) as conn:
            cur = conn.execute(
                """
                SELECT
                    equipo_analizado,
                    equipo_rival,
                    condicion,
                    fecha_jugado,
                    goles_favor,
                    goles_contra,
                    nombre_estadistica,
                    valor_equipo,
                    valor_rival,
                    url_partido_historico
                FROM estadisticas_ultimos_5
                WHERE url_partido_historico LIKE 'api-football://fixture/%';
                """
            )
            for row in cur.fetchall():
                cache.setdefault(row["url_partido_historico"], []).append(dict(row))
        return cache

    @staticmethod
    def _reconstruir_desde_cache(
        *,
        filas_cache: list[dict[str, Any]],
        equipo_analizado: str,
        equipo_rival_esperado: str,
        condicion_esperada: str,
        url_partido_hist: str,
    ) -> list[EstadisticaHistorica]:
        """Reutiliza estadísticas cacheadas en SQLite sin gastar peticiones en /fixtures/statistics."""
        claves_eq = expandir_claves_equipo(equipo_analizado)
        mismo_equipo = [
            f for f in filas_cache if expandir_claves_equipo(f["equipo_analizado"]) & claves_eq
        ]
        if mismo_equipo:
            vistos: set[str] = set()
            salida: list[EstadisticaHistorica] = []
            for f in mismo_equipo:
                nom = f["nombre_estadistica"]
                if nom in vistos:
                    continue
                vistos.add(nom)
                salida.append(
                    EstadisticaHistorica(
                        equipo_analizado=equipo_analizado,
                        equipo_rival=f["equipo_rival"],
                        condicion=f["condicion"],
                        fecha_jugado=f["fecha_jugado"] or "",
                        goles_favor=f["goles_favor"],
                        goles_contra=f["goles_contra"],
                        nombre_estadistica=nom,
                        valor_equipo=f["valor_equipo"] or "",
                        valor_rival=f["valor_rival"] or "",
                        url_partido_historico=url_partido_hist,
                    )
                )
            return salida

        vistos = set()
        salida = []
        for f in filas_cache:
            nom = f["nombre_estadistica"]
            if nom in vistos:
                continue
            vistos.add(nom)
            salida.append(
                EstadisticaHistorica(
                    equipo_analizado=equipo_analizado,
                    equipo_rival=f["equipo_analizado"] or equipo_rival_esperado,
                    condicion=condicion_esperada,
                    fecha_jugado=f["fecha_jugado"] or "",
                    goles_favor=f["goles_contra"],
                    goles_contra=f["goles_favor"],
                    nombre_estadistica=nom,
                    valor_equipo=f["valor_rival"] or "",
                    valor_rival=f["valor_equipo"] or "",
                    url_partido_historico=url_partido_hist,
                )
            )
        return salida

    @staticmethod
    def _mapear_estadisticas_api(
        *,
        stats_response: list[dict[str, Any]],
        equipo_id: int,
        equipo_analizado: str,
        equipo_rival: str,
        condicion: str,
        fecha_jugado: str,
        goles_favor: int | None,
        goles_contra: int | None,
        url_partido_hist: str,
    ) -> list[EstadisticaHistorica]:
        """Convierte la respuesta de /fixtures/statistics al formato de estadisticas_ultimos_5."""
        stats_equipo: dict[str, str | None] = {}
        stats_rival: dict[str, str | None] = {}
        orden_tipos: list[str] = []

        for bloque in stats_response:
            tid = bloque.get("team", {}).get("id")
            destino = stats_equipo if tid == equipo_id else stats_rival
            for item in bloque.get("statistics", []):
                tipo = (item.get("type") or "").strip()
                if not tipo:
                    continue
                if tipo not in orden_tipos:
                    orden_tipos.append(tipo)
                val = item.get("value")
                destino[tipo] = None if val is None else str(val).strip()

        registros: list[EstadisticaHistorica] = []
        nombres_usados: set[str] = set()

        if goles_favor is not None and goles_contra is not None:
            nombres_usados.add("Goles")
            registros.append(
                EstadisticaHistorica(
                    equipo_analizado=equipo_analizado,
                    equipo_rival=equipo_rival,
                    condicion=condicion,
                    fecha_jugado=fecha_jugado,
                    goles_favor=goles_favor,
                    goles_contra=goles_contra,
                    nombre_estadistica="Goles",
                    valor_equipo=str(goles_favor),
                    valor_rival=str(goles_contra),
                    url_partido_historico=url_partido_hist,
                )
            )

        for tipo in orden_tipos:
            val_eq = stats_equipo.get(tipo)
            val_riv = stats_rival.get(tipo)
            if val_eq is None and val_riv is None:
                continue

            nombre_es = STAT_NAME_MAP.get(tipo, tipo)
            if nombre_es in nombres_usados:
                continue
            nombres_usados.add(nombre_es)

            registros.append(
                EstadisticaHistorica(
                    equipo_analizado=equipo_analizado,
                    equipo_rival=equipo_rival,
                    condicion=condicion,
                    fecha_jugado=fecha_jugado,
                    goles_favor=goles_favor,
                    goles_contra=goles_contra,
                    nombre_estadistica=nombre_es,
                    valor_equipo=val_eq if val_eq is not None else "0",
                    valor_rival=val_riv if val_riv is not None else "0",
                    url_partido_historico=url_partido_hist,
                )
            )

        return registros

    @staticmethod
    def _fixture_a_partido_objetivo(fx: dict[str, Any]) -> tuple[PartidoObjetivo, int, int, str] | None:
        fixture = fx.get("fixture", {})
        league = fx.get("league", {})
        teams = fx.get("teams", {})
        home = teams.get("home", {})
        away = teams.get("away", {})

        fixture_id = fixture.get("id")
        home_id = home.get("id")
        away_id = away.get("id")
        home_name = (home.get("name") or "").strip()
        away_name = (away.get("name") or "").strip()
        if not fixture_id or not home_id or not away_id or not home_name or not away_name:
            return None

        _, hora_partido = _formatear_fecha_bogota(fixture.get("date", ""))
        pais = (league.get("country") or "").strip()
        liga = (league.get("name") or "").strip()
        competicion = f"{pais.upper()}: {liga}" if pais and liga else (liga or pais)

        partido = PartidoObjetivo(
            competicion=competicion,
            hora_partido=hora_partido,
            equipo_local=home_name,
            equipo_visitante=away_name,
            url_partido=f"api-football://fixture/{fixture_id}",
            id_equipo_local=str(home_id),
            id_equipo_visitante=str(away_id),
        )
        return partido, int(home_id), int(away_id), pais

    def _emparejar_partido_flashscore(
        self,
        partido_fs: PartidoObjetivo,
        fixtures_api: list[dict[str, Any]],
    ) -> EmparejamientoHibrido:
        """Empareja un partido de Flashscore por cruce completo (ambos equipos) + país."""
        pais_fs = _extraer_pais_competicion(partido_fs.competicion)
        candidatos: list[dict[str, Any]] = []

        for fx in fixtures_api:
            parsed = self._fixture_a_partido_objetivo(fx)
            if parsed is None:
                continue
            partido_api, home_id, away_id, pais_api = parsed

            s_dir_h = calcular_similitud_equipos(partido_fs.equipo_local, partido_api.equipo_local)
            s_dir_a = calcular_similitud_equipos(partido_fs.equipo_visitante, partido_api.equipo_visitante)
            dir_ok = s_dir_h >= SIMILITUD_MINIMA_EQUIPO and s_dir_a >= SIMILITUD_MINIMA_EQUIPO
            dir_score = (s_dir_h + s_dir_a) / 2.0

            s_inv_h = calcular_similitud_equipos(partido_fs.equipo_local, partido_api.equipo_visitante)
            s_inv_a = calcular_similitud_equipos(partido_fs.equipo_visitante, partido_api.equipo_local)
            inv_ok = s_inv_h >= SIMILITUD_MINIMA_EQUIPO and s_inv_a >= SIMILITUD_MINIMA_EQUIPO
            inv_score = (s_inv_h + s_inv_a) / 2.0

            if not dir_ok and not inv_ok:
                continue

            if dir_ok and (not inv_ok or dir_score >= inv_score):
                invertido = False
                base_score = dir_score
            else:
                invertido = True
                base_score = inv_score

            pais_match = _paises_coinciden(pais_fs, pais_api)
            candidatos.append(
                {
                    "partido_api": partido_api,
                    "fixture_id": int(partido_api.url_partido.rsplit("/", 1)[-1]),
                    "home_id": home_id,
                    "away_id": away_id,
                    "pais_api": pais_api,
                    "pais_match": pais_match,
                    "invertido": invertido,
                    "base_score": base_score,
                }
            )

        if not candidatos:
            logger.warning(
                "SIN MATCH en API-Football: [%s] %s vs %s",
                partido_fs.competicion,
                partido_fs.equipo_local,
                partido_fs.equipo_visitante,
            )
            return EmparejamientoHibrido(
                partido_flashscore=partido_fs,
                estado="SIN MATCH",
                motivo="Ningún fixture de mañana coincide con ambos equipos.",
            )

        # Desempate por país si hay >1 candidato y alguno coincide con el país de Flashscore.
        if pais_fs and len(candidatos) > 1:
            con_pais = [c for c in candidatos if c["pais_match"]]
            if con_pais:
                candidatos = con_pais

        candidatos.sort(
            key=lambda c: (c["base_score"] + (0.05 if c["pais_match"] else 0.0)),
            reverse=True,
        )

        if len(candidatos) > 1:
            mejor = candidatos[0]
            segundo = candidatos[1]
            diff = (mejor["base_score"] + (0.05 if mejor["pais_match"] else 0.0)) - (
                segundo["base_score"] + (0.05 if segundo["pais_match"] else 0.0)
            )
            if diff < MARGEN_AMBIGUEDAD:
                logger.warning(
                    "AMBIGUO en API-Football para [%s] %s vs %s: candidatos (%s, %s)",
                    partido_fs.competicion,
                    partido_fs.equipo_local,
                    partido_fs.equipo_visitante,
                    mejor["partido_api"].url_partido,
                    segundo["partido_api"].url_partido,
                )
                return EmparejamientoHibrido(
                    partido_flashscore=partido_fs,
                    estado="AMBIGUO",
                    motivo=f"Múltiples candidatos con puntaje similar ({len(candidatos)}).",
                )

        elegido = candidatos[0]
        p_api: PartidoObjetivo = elegido["partido_api"]
        estado = "INVERTIDO" if elegido["invertido"] else "EMPAREJADO"
        if elegido["invertido"]:
            logger.warning(
                "Orden local/visitante invertido entre Flashscore (%s vs %s) y API-Football (%s vs %s, fixture=%d).",
                partido_fs.equipo_local,
                partido_fs.equipo_visitante,
                p_api.equipo_local,
                p_api.equipo_visitante,
                elegido["fixture_id"],
            )

        return EmparejamientoHibrido(
            partido_flashscore=partido_fs,
            partido_api=p_api,
            fixture_id=elegido["fixture_id"],
            home_id=elegido["home_id"],
            away_id=elegido["away_id"],
            pais_liga_api=p_api.competicion,
            estado=estado,
            puntaje=round(elegido["base_score"], 3),
        )

    def _procesar_equipos_de_partidos(
        self,
        partidos_filtrados: list[tuple[PartidoObjetivo, int, int]],
        resultado: ResultadoExtraccion,
        cache_sqlite: dict[str, list[dict[str, Any]]],
    ) -> None:
        """Ejecuta Paso B (últimos 5 FT) y Paso C (estadísticas con caché SQLite)."""
        cache_equipo_run: dict[int, list[EstadisticaHistorica]] = {}
        cache_stats_api_run: dict[int, list[dict[str, Any]]] = {}
        cuota_agotada = False

        for partido, home_id, away_id in partidos_filtrados:
            metricas_partido: list[EstadisticaHistorica] = []

            for nombre_eq, eq_id in (
                (partido.equipo_local, home_id),
                (partido.equipo_visitante, away_id),
            ):
                if eq_id in cache_equipo_run:
                    metricas_partido.extend(cache_equipo_run[eq_id])
                    continue

                if cuota_agotada:
                    break

                try:
                    self._verificar_cuota_antes()
                    logger.info("Paso B: consultando últimos 5 partidos FT de %s (id=%d)", nombre_eq, eq_id)
                    resp_last5 = self._get(
                        "fixtures",
                        {
                            "team": eq_id,
                            "last": 5,
                            "status": "FT",
                            "timezone": "America/Bogota",
                        },
                    )
                    resultado.equipos_procesados += 1
                except QuotaLowError as exc:
                    logger.warning("Detención limpia en Paso B: %s", exc)
                    cuota_agotada = True
                    break
                except RuntimeError as exc:
                    logger.error("Error consultando últimos 5 partidos de %s: %s", nombre_eq, exc)
                    continue

                stats_equipo: list[EstadisticaHistorica] = []
                for hist_fx in resp_last5.get("response", [])[:5]:
                    h_fix = hist_fx.get("fixture", {})
                    h_teams = hist_fx.get("teams", {})
                    h_goals = hist_fx.get("goals", {})
                    h_fix_id = h_fix.get("id")
                    if not h_fix_id:
                        continue

                    url_hist = f"api-football://fixture/{h_fix_id}"
                    h_home = h_teams.get("home", {})
                    h_away = h_teams.get("away", {})
                    es_local = h_home.get("id") == eq_id

                    condicion = "Local" if es_local else "Visitante"
                    equipo_rival = (h_away.get("name") if es_local else h_home.get("name")) or ""
                    goles_favor = h_goals.get("home") if es_local else h_goals.get("away")
                    goles_contra = h_goals.get("away") if es_local else h_goals.get("home")
                    fecha_jugado, _ = _formatear_fecha_bogota(h_fix.get("date", ""))

                    if url_hist in cache_sqlite:
                        logger.debug("Caché SQLite hit para %s (%s)", url_hist, nombre_eq)
                        stats_equipo.extend(
                            self._reconstruir_desde_cache(
                                filas_cache=cache_sqlite[url_hist],
                                equipo_analizado=nombre_eq,
                                equipo_rival_esperado=equipo_rival,
                                condicion_esperada=condicion,
                                url_partido_hist=url_hist,
                            )
                        )
                        continue

                    if int(h_fix_id) in cache_stats_api_run:
                        stats_raw = cache_stats_api_run[int(h_fix_id)]
                    else:
                        try:
                            self._verificar_cuota_antes()
                            logger.info("Paso C: descargando estadísticas de %s", url_hist)
                            resp_stats = self._get(
                                "fixtures/statistics",
                                {"fixture": int(h_fix_id)},
                            )
                            stats_raw = resp_stats.get("response", [])
                            cache_stats_api_run[int(h_fix_id)] = stats_raw
                        except QuotaLowError as exc:
                            logger.warning("Detención limpia en Paso C: %s", exc)
                            cuota_agotada = True
                            break
                        except RuntimeError as exc:
                            logger.error("Error consultando estadísticas de %s: %s", url_hist, exc)
                            continue

                    stats_equipo.extend(
                        self._mapear_estadisticas_api(
                            stats_response=stats_raw,
                            equipo_id=eq_id,
                            equipo_analizado=nombre_eq,
                            equipo_rival=equipo_rival,
                            condicion=condicion,
                            fecha_jugado=fecha_jugado,
                            goles_favor=goles_favor,
                            goles_contra=goles_contra,
                            url_partido_hist=url_hist,
                        )
                    )

                cache_equipo_run[eq_id] = stats_equipo
                metricas_partido.extend(stats_equipo)

            resultado.metricas_por_partido[partido.url_partido] = metricas_partido
            if cuota_agotada:
                break

    def ejecutar_hibrido(
        self,
        partidos_flashscore: list[PartidoObjetivo],
        *,
        dry_run: bool = False,
    ) -> ResultadoHibrido:
        """Empareja los partidos de 'Mis partidos' con API-Football y extrae estadísticas."""
        resultado = ResultadoHibrido(partidos_detectados=len(partidos_flashscore))
        fecha_manana = (datetime.now(BOGOTA_TZ).date() + timedelta(days=1)).isoformat()

        logger.info(
            "Modo híbrido: consultando GET /fixtures?date=%s&timezone=America/Bogota (dry_run=%s)...",
            fecha_manana,
            dry_run,
        )
        try:
            resp_manana = self._get(
                "fixtures",
                {"date": fecha_manana, "timezone": "America/Bogota"},
            )
        except QuotaLowError as exc:
            logger.warning("%s", exc)
            resultado.peticiones_restantes = self.remaining_requests
            return resultado

        fixtures_api = resp_manana.get("response", [])
        logger.info("Total fixtures globales API-Football para %s: %d", fecha_manana, len(fixtures_api))

        partidos_filtrados: list[tuple[PartidoObjetivo, int, int]] = []
        for partido_fs in partidos_flashscore:
            emp = self._emparejar_partido_flashscore(partido_fs, fixtures_api)
            resultado.emparejamientos.append(emp)
            if emp.partido_api is not None and emp.home_id is not None and emp.away_id is not None:
                resultado.partidos_manana.append(emp.partido_api)
                partidos_filtrados.append((emp.partido_api, emp.home_id, emp.away_id))
            else:
                resultado.partidos_omitidos += 1

        resultado.partidos_emparejados = len(partidos_filtrados)

        if dry_run:
            resultado.peticiones_restantes = self.remaining_requests
            return resultado

        if partidos_filtrados:
            cache_sqlite = self._cargar_cache_sqlite()
            self._procesar_equipos_de_partidos(partidos_filtrados, resultado, cache_sqlite)

        resultado.peticiones_restantes = self.remaining_requests
        logger.info(
            "Modo híbrido finalizado: %d peticiones realizadas, restantes hoy: %s",
            self.requests_made,
            self.remaining_requests if self.remaining_requests is not None else "desconocido",
        )
        return resultado

    def ejecutar(self) -> ResultadoExtraccion:
        """Ejecuta los pasos A, B y C usando config/favoritos.json, caché SQLite y cuota diaria."""
        claves_favoritas = self._construir_set_favoritos()
        cache_sqlite = self._cargar_cache_sqlite()
        resultado = ResultadoExtraccion()

        fecha_manana = (datetime.now(BOGOTA_TZ).date() + timedelta(days=1)).isoformat()
        logger.info("Paso A: consultando partidos de mañana (%s, America/Bogota)...", fecha_manana)

        try:
            resp_manana = self._get(
                "fixtures",
                {"date": fecha_manana, "timezone": "America/Bogota"},
            )
        except QuotaLowError as exc:
            logger.warning("%s", exc)
            return resultado

        fixtures_manana = resp_manana.get("response", [])
        logger.info("Total partidos globales recibidos para %s: %d", fecha_manana, len(fixtures_manana))

        partidos_filtrados: list[tuple[PartidoObjetivo, int, int]] = []
        for fx in fixtures_manana:
            parsed = self._fixture_a_partido_objetivo(fx)
            if parsed is None:
                continue
            partido, home_id, away_id, _ = parsed
            if not (
                self._es_favorito(partido.equipo_local, claves_favoritas)
                or self._es_favorito(partido.equipo_visitante, claves_favoritas)
            ):
                continue

            resultado.partidos_manana.append(partido)
            partidos_filtrados.append((partido, home_id, away_id))

        logger.info("Partidos de mañana filtrados por favoritos: %d", len(partidos_filtrados))
        self._procesar_equipos_de_partidos(partidos_filtrados, resultado, cache_sqlite)

        logger.info(
            "API-Football finalizado: %d peticiones realizadas, restantes hoy: %s",
            self.requests_made,
            self.remaining_requests if self.remaining_requests is not None else "desconocido",
        )
        return resultado


def sincronizar_partidos_hibrido(
    partidos_flashscore: list[PartidoObjetivo],
    *,
    dry_run: bool = False,
    db_path: str | Path = DEFAULT_DB_PATH,
) -> ResultadoHibrido:
    """Función de conveniencia para cruzar partidos de Flashscore con API-Football."""
    extractor = ApiFootballExtractor(db_path=db_path)
    return extractor.ejecutar_hibrido(partidos_flashscore, dry_run=dry_run)
