"""Punto de entrada principal para extraer y almacenar estadísticas de fútbol."""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from api_football import ApiFootballExtractor, ResultadoHibrido
from database import (
    DEFAULT_DB_PATH,
    ResultadoExtraccion,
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Analiza los argumentos CLI para elegir el flujo híbrido, API o Web."""
    parser = argparse.ArgumentParser(
        description="Extrae partidos de mañana y estadísticas de los últimos 5 partidos."
    )
    parser.add_argument(
        "--source",
        choices=("hybrid", "api", "web"),
        default="hybrid",
        help="Fuente de extracción: 'hybrid' (Flashscore + API-Football, por defecto), 'api' o 'web'.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Solo valida los emparejamientos del flujo híbrido gastando 1 petición y sin escribir en SQLite.",
    )
    parser.add_argument(
        "--visible",
        action="store_true",
        help="Abre Firefox visible para depurar AJUSTES o sesión de Flashscore.",
    )
    return parser.parse_args(argv)


def _imprimir_tabla_dry_run(resultado: ResultadoHibrido) -> None:
    """Muestra en consola el cruce de Flashscore vs API-Football en modo --dry-run."""
    print("\n" + "=" * 96)
    print("DRY-RUN HÍBRIDO: FLASHSCORE ('MIS PARTIDOS') vs API-FOOTBALL")
    print("=" * 96)
    if not resultado.emparejamientos:
        print("No se detectaron partidos de mañana en 'Mis partidos'.")
        print("=" * 96)
        return

    filas = []
    for emp in resultado.emparejamientos:
        fs = emp.partido_flashscore
        api = emp.partido_api
        filas.append(
            {
                "flashscore_comp": fs.competicion,
                "flashscore_partido": f"{fs.equipo_local} vs {fs.equipo_visitante}",
                "estado": emp.estado,
                "fixture_id": emp.fixture_id if emp.fixture_id is not None else "-",
                "api_liga": emp.pais_liga_api or "-",
                "api_partido": f"{api.equipo_local} vs {api.equipo_visitante}" if api else emp.motivo,
            }
        )
    df = pd.DataFrame(filas)
    print(df.to_string(index=False))
    print("=" * 96)


def main(argv: list[str] | None = None) -> int:
    """Orquesta la extracción (Híbrida, API o Web) y guarda los resultados en SQLite."""
    args = parse_args(argv)
    configurar_logging()
    logger = logging.getLogger(__name__)

    db_path = init_db(DEFAULT_DB_PATH)
    logger.info(
        "Base de datos inicializada en %s (fuente=%s, dry_run=%s)",
        db_path,
        args.source,
        args.dry_run,
    )

    peticiones_restantes: int | None = None
    resultado: ResultadoExtraccion

    if args.source == "hybrid":
        scraper = FlashscoreScraper(headless=not args.visible)
        partidos_fs = scraper.obtener_partidos_manana_favoritos(headless=not args.visible)

        extractor_api = ApiFootballExtractor(db_path=db_path)
        resultado_hib = extractor_api.ejecutar_hibrido(partidos_fs, dry_run=args.dry_run)
        peticiones_restantes = resultado_hib.peticiones_restantes

        if args.dry_run:
            _imprimir_tabla_dry_run(resultado_hib)
            print("\n" + "=" * 60)
            print("RESUMEN DRY-RUN (HYBRID)")
            print("=" * 60)
            print(f"Partidos en 'Mis partidos'    : {resultado_hib.partidos_detectados}")
            print(f"Emparejados en API-Football   : {resultado_hib.partidos_emparejados}")
            print(f"Omitidos                      : {resultado_hib.partidos_omitidos}")
            print(f"Métricas nuevas insertadas    : 0 (dry-run)")
            print(
                f"Peticiones diarias restantes  : "
                f"{peticiones_restantes if peticiones_restantes is not None else 'desconocido'}"
            )
            print("=" * 60)
            return 0

        resultado = resultado_hib
    elif args.source == "api":
        extractor_api = ApiFootballExtractor(db_path=db_path)
        resultado = extractor_api.ejecutar()
        peticiones_restantes = extractor_api.remaining_requests
    else:
        scraper = FlashscoreScraper(headless=False if args.visible else None)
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
    print(f"RESUMEN DE EXTRACCIÓN ({args.source.upper()})")
    print("=" * 60)
    if isinstance(resultado, ResultadoHibrido):
        print(f"Partidos en 'Mis partidos'    : {resultado.partidos_detectados}")
        print(f"Emparejados en API-Football   : {resultado.partidos_emparejados}")
        print(f"Omitidos                      : {resultado.partidos_omitidos}")
    else:
        print(f"Partidos de mañana detectados : {len(resultado.partidos_manana)}")
    print(f"Equipos procesados            : {resultado.equipos_procesados}")
    print(f"Métricas nuevas insertadas    : {total_metricas_insertadas}")
    if peticiones_restantes is not None:
        print(f"Peticiones diarias restantes  : {peticiones_restantes}")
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
