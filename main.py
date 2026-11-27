"""Punto de entrada principal para extraer y almacenar estadísticas de Flashscore."""

from __future__ import annotations

import logging
import sys
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from database import (
    DEFAULT_DB_PATH,
    get_connection,
    init_db,
    insert_estadisticas_ultimos_5,
    upsert_partido_objetivo,
    utc_now_iso,
)
from scraper import DEFAULT_LOGS_DIR, FlashscoreScraper

LOG_FILE = DEFAULT_LOGS_DIR / "scraper.log"


def configurar_logging() -> None:
    """Configura la salida de logs hacia consola y archivo en logs/."""
    DEFAULT_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
        ],
    )


def main() -> int:
    """Orquesta el scraping en Flashscore y guarda los resultados en SQLite."""
    configurar_logging()
    logger = logging.getLogger(__name__)

    db_path = init_db(DEFAULT_DB_PATH)
    logger.info("Base de datos inicializada en %s", db_path)

    scraper = FlashscoreScraper()
    resultado = scraper.ejecutar()

    fecha_extraccion = utc_now_iso()
    total_metricas_insertadas = 0

    with get_connection(db_path) as conn:
        for partido in resultado.partidos_manana:
            partido_id = upsert_partido_objetivo(
                conn,
                competicion=partido.competicion,
                hora_partido=partido.hora_partido,
                equipo_local=partido.equipo_local,
                equipo_visitante=partido.equipo_visitante,
                url_partido=partido.url_partido,
                fecha_extraccion=fecha_extraccion,
            )

            metricas = resultado.metricas_por_partido.get(partido.url_partido, [])
            filas = [
                {
                    **asdict(m),
                    "partido_objetivo_id": partido_id,
                    "fecha_extraccion": fecha_extraccion,
                }
                for m in metricas
            ]
            total_metricas_insertadas += insert_estadisticas_ultimos_5(conn, filas)

        resumen_df = pd.read_sql_query(
            """
            SELECT
                equipo_analizado,
                COUNT(DISTINCT url_partido_historico) AS partidos_hist,
                COUNT(*) AS metricas_totales
            FROM estadisticas_ultimos_5
            GROUP BY equipo_analizado
            ORDER BY equipo_analizado;
            """,
            conn,
        )

    print("\n" + "=" * 60)
    print("RESUMEN DE EXTRACCIÓN - FLASHSCORE")
    print("=" * 60)
    print(f"Partidos de mañana detectados : {len(resultado.partidos_manana)}")
    print(f"Equipos procesados            : {resultado.equipos_procesados}")
    print(f"Métricas nuevas insertadas    : {total_metricas_insertadas}")
    print(f"Base de datos                 : {Path(db_path).resolve()}")
    if not resumen_df.empty:
        print("\nDetalle acumulado por equipo en SQLite:")
        print(resumen_df.to_string(index=False))
    print("=" * 60)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nEjecución cancelada por el usuario.")
        raise SystemExit(130)
