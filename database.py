"""Módulo de persistencia en SQLite para estadísticas de Flashscore."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

DEFAULT_DB_PATH = Path("data") / "flashscore_stats.db"


@dataclass
class PartidoObjetivo:
    """Representa un partido objetivo programado para mañana."""

    competicion: str
    hora_partido: str
    equipo_local: str
    equipo_visitante: str
    url_partido: str
    url_equipo_local: str = ""
    url_equipo_visitante: str = ""
    id_equipo_local: str = ""
    id_equipo_visitante: str = ""


@dataclass
class EstadisticaHistorica:
    """Representa una fila de estadística de un partido histórico."""

    equipo_analizado: str
    equipo_rival: str
    condicion: str
    fecha_jugado: str
    goles_favor: int | None
    goles_contra: int | None
    nombre_estadistica: str
    valor_equipo: str
    valor_rival: str
    url_partido_historico: str


@dataclass
class ResultadoExtraccion:
    """Agrupa todos los partidos, equipos y métricas obtenidas en la sesión."""

    partidos_manana: list[PartidoObjetivo] = field(default_factory=list)
    equipos_procesados: int = 0
    metricas_por_partido: dict[str, list[EstadisticaHistorica]] = field(default_factory=dict)


def utc_now_iso() -> str:
    """Devuelve la marca temporal actual en formato ISO-8601 (UTC)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def get_connection(db_path: str | Path = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Abre una conexión SQLite asegurando el directorio padre y llaves foráneas."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | Path = DEFAULT_DB_PATH) -> Path:
    """Crea la base de datos y sus tablas si aún no existen."""
    path = Path(db_path)
    with get_connection(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS partidos_objetivo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha_extraccion TEXT NOT NULL,
                competicion TEXT,
                hora_partido TEXT,
                equipo_local TEXT NOT NULL,
                equipo_visitante TEXT NOT NULL,
                url_partido TEXT NOT NULL UNIQUE
            );

            CREATE TABLE IF NOT EXISTS estadisticas_ultimos_5 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha_extraccion TEXT NOT NULL,
                partido_objetivo_id INTEGER NOT NULL,
                equipo_analizado TEXT NOT NULL,
                equipo_rival TEXT NOT NULL,
                condicion TEXT NOT NULL CHECK (condicion IN ('Local', 'Visitante')),
                fecha_jugado TEXT,
                goles_favor INTEGER,
                goles_contra INTEGER,
                nombre_estadistica TEXT NOT NULL,
                valor_equipo TEXT,
                valor_rival TEXT,
                url_partido_historico TEXT NOT NULL,
                FOREIGN KEY (partido_objetivo_id)
                    REFERENCES partidos_objetivo (id)
                    ON DELETE CASCADE,
                UNIQUE (equipo_analizado, url_partido_historico, nombre_estadistica)
            );

            CREATE INDEX IF NOT EXISTS idx_est_partido_objetivo
                ON estadisticas_ultimos_5 (partido_objetivo_id);
            """
        )
    return path


def upsert_partido_objetivo(
    conn: sqlite3.Connection,
    *,
    competicion: str | None,
    hora_partido: str | None,
    equipo_local: str,
    equipo_visitante: str,
    url_partido: str,
    fecha_extraccion: str | None = None,
) -> int:
    """Inserta o actualiza un partido objetivo por su URL y devuelve su ID."""
    timestamp = fecha_extraccion or utc_now_iso()
    conn.execute(
        """
        INSERT INTO partidos_objetivo (
            fecha_extraccion,
            competicion,
            hora_partido,
            equipo_local,
            equipo_visitante,
            url_partido
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(url_partido) DO UPDATE SET
            fecha_extraccion = excluded.fecha_extraccion,
            competicion = COALESCE(NULLIF(excluded.competicion, ''), partidos_objetivo.competicion),
            hora_partido = COALESCE(NULLIF(excluded.hora_partido, ''), partidos_objetivo.hora_partido),
            equipo_local = COALESCE(NULLIF(excluded.equipo_local, ''), partidos_objetivo.equipo_local),
            equipo_visitante = COALESCE(NULLIF(excluded.equipo_visitante, ''), partidos_objetivo.equipo_visitante);
        """,
        (
            timestamp,
            competicion or "",
            hora_partido or "",
            equipo_local,
            equipo_visitante,
            url_partido,
        ),
    )
    row = conn.execute(
        "SELECT id FROM partidos_objetivo WHERE url_partido = ?;",
        (url_partido,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"No se pudo recuperar el ID de partidos_objetivo para {url_partido}")
    return int(row["id"])


def insert_estadisticas_ultimos_5(
    conn: sqlite3.Connection,
    registros: Sequence[Mapping[str, Any]],
) -> int:
    """Inserta métricas históricas ignorando duplicados y devuelve cuántas fueron nuevas."""
    if not registros:
        return 0

    default_ts = utc_now_iso()
    rows = [
        (
            reg.get("fecha_extraccion") or default_ts,
            int(reg["partido_objetivo_id"]),
            reg["equipo_analizado"],
            reg["equipo_rival"],
            reg["condicion"],
            reg.get("fecha_jugado"),
            reg.get("goles_favor"),
            reg.get("goles_contra"),
            reg["nombre_estadistica"],
            reg.get("valor_equipo"),
            reg.get("valor_rival"),
            reg["url_partido_historico"],
        )
        for reg in registros
    ]

    before = conn.total_changes
    conn.executemany(
        """
        INSERT OR IGNORE INTO estadisticas_ultimos_5 (
            fecha_extraccion,
            partido_objetivo_id,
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
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        rows,
    )
    return conn.total_changes - before
