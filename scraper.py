"""Módulo de extracción con Playwright (Firefox persistente) para Flashscore.co."""

from __future__ import annotations

import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Route,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from database import EstadisticaHistorica, PartidoObjetivo, ResultadoExtraccion

BASE_URL = "https://www.flashscore.co"
FAVORITES_URL = f"{BASE_URL}/favoritos/"
DEFAULT_PROFILE_DIR = Path("firefox_profile")
DEFAULT_LOGS_DIR = Path("logs")
DEFAULT_STATE_FILE = Path("state.json")
BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}

LOGIN_CTA_TEXTS = {"CONECTAR", "INICIAR SESIÓN", "INICIAR SESION", "LOG IN", "LOGIN", "SIGN IN"}

logger = logging.getLogger(__name__)


def normalizar_url(href: str) -> str:
    """Convierte una ruta relativa de Flashscore en URL absoluta."""
    if not href:
        return ""
    if href.startswith(("http://", "https://")):
        return href
    return urljoin(BASE_URL, href)


def limpiar_url_partido(url: str) -> str:
    """Normaliza la URL base de un partido conservando el parámetro mid si existe."""
    abs_url = normalizar_url(url)
    if not abs_url:
        return ""
    parsed = urlsplit(abs_url)
    path = re.sub(r"/resumen/.*$", "/", parsed.path)
    if not path.endswith("/"):
        path += "/"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def construir_urls_estadisticas(url_partido: str) -> list[str]:
    """Genera las URLs candidatas para la vista de estadísticas de partido completo."""
    base = limpiar_url_partido(url_partido)
    if not base:
        return []
    parsed = urlsplit(base)
    base_path = parsed.path.rstrip("/")
    candidatos = [
        urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}/resumen/estadisticas/general/", parsed.query, "")),
        urlunsplit((parsed.scheme, parsed.netloc, f"{base_path}/resumen/estadisticas/0/", parsed.query, "")),
    ]
    return candidatos


def extraer_id_equipo(url_equipo: str) -> str:
    """Extrae el identificador único de equipo desde /equipo/<nombre>/<id>/."""
    match = re.search(r"/equipo/[^/]+/([^/?#]+)/?", url_equipo or "")
    return match.group(1) if match else ""


def limpiar_url_equipo(href: str) -> str:
    """Normaliza la URL base de un equipo (/equipo/<nombre>/<id>/)."""
    abs_url = normalizar_url(href)
    if not abs_url:
        return ""
    parsed = urlsplit(abs_url)
    match = re.match(r"^(/equipo/[^/]+/[^/]+)", parsed.path)
    path = f"{match.group(1)}/" if match else parsed.path
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def parsear_marcador(texto_marcador: str) -> tuple[int | None, int | None]:
    """Extrae goles local y visitante desde el texto del marcador."""
    match = re.search(r"(\d+)\s*[-–:]\s*(\d+)", texto_marcador or "")
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


class FlashscoreScraper:
    """Scraper modular de Flashscore usando Playwright Firefox persistente."""

    def __init__(
        self,
        profile_dir: str | Path = DEFAULT_PROFILE_DIR,
        logs_dir: str | Path = DEFAULT_LOGS_DIR,
        state_file: str | Path = DEFAULT_STATE_FILE,
        headless: bool | None = None,
        min_delay: float = 1.5,
        max_delay: float = 3.0,
        timeout_ms: int = 20000,
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.logs_dir = Path(logs_dir)
        self.state_file = Path(state_file)
        self.is_github_actions = os.getenv("GITHUB_ACTIONS") == "true"
        self._headless_explicit = headless
        self.headless = True if self.is_github_actions else (False if headless is None else headless)
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout_ms = timeout_ms

    @staticmethod
    def _configurar_bloqueo_recursos(page: Page) -> None:
        """Aborta imágenes, media y fuentes para acelerar la carga y reducir RAM/CPU."""

        def _manejar_ruta(route: Route) -> None:
            try:
                if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                    route.abort()
                else:
                    route.continue_()
            except PlaywrightError:
                pass

        page.route("**/*", _manejar_ruta)

    def _pausa_aleatoria(self) -> None:
        espera = random.uniform(self.min_delay, self.max_delay)
        time.sleep(espera)

    def _capturar_error(self, page: Page, etiqueta: str) -> Path | None:
        """Guarda una captura de pantalla en logs/ ante un fallo de navegación o parsing."""
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", etiqueta).strip("_")[:50] or "error"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        destino = self.logs_dir / f"error_{ts}_{slug}.png"
        try:
            page.screenshot(path=str(destino), full_page=False)
            logger.info("Captura de error guardada en %s", destino)
            return destino
        except PlaywrightError as exc:
            logger.warning("No se pudo guardar captura de error (%s): %s", destino, exc)
            return None

    def _cerrar_cookies(self, page: Page) -> None:
        """Cierra el banner de cookies OneTrust si está visible."""
        selectores = [
            "#onetrust-accept-btn-handler",
            "button#onetrust-accept-btn-handler",
            "button:has-text('Aceptar todas')",
            "button:has-text('Aceptar')",
        ]
        for selector in selectores:
            try:
                boton = page.locator(selector).first
                if boton.count() > 0 and boton.is_visible():
                    boton.click(timeout=3000)
                    page.wait_for_timeout(400)
                    logger.debug("Banner de cookies cerrado con selector: %s", selector)
                    return
            except PlaywrightError:
                continue

    def _navegar(
        self,
        page: Page,
        url: str,
        wait_selector: str | None = None,
    ) -> int | None:
        """Navega a una URL con pausa aleatoria, manejo de cookies y espera explícita."""
        self._pausa_aleatoria()
        response = page.goto(url, wait_until="commit", timeout=max(self.timeout_ms, 45000))
        if wait_selector:
            page.wait_for_selector(wait_selector, state="visible", timeout=self.timeout_ms)
        else:
            page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
        self._cerrar_cookies(page)
        return response.status if response else None

    def _verificar_sesion_favoritos(
        self,
        page: Page,
        *,
        allow_interactive_login: bool = True,
    ) -> None:
        """Comprueba si hay sesión iniciada en Flashscore; pausa o falla si expiró."""
        fav_timeout = max(self.timeout_ms, 60000)
        page.goto(FAVORITES_URL, wait_until="commit", timeout=fav_timeout)
        try:
            page.wait_for_selector(
                "#user-menu, .event.myfs, [data-testid='wcl-emptyState']",
                timeout=fav_timeout,
            )
        except PlaywrightTimeoutError:
            pass
        self._cerrar_cookies(page)

        if self._necesita_login(page):
            if self.is_github_actions or not allow_interactive_login:
                self._capturar_error(page, "favoritos_sin_sesion")
                raise RuntimeError(
                    "La sesión de Flashscore no está iniciada o expiró. "
                    "Regenera state.json con guardar_sesion.py (o inicia sesión en firefox_profile)."
                )
            print("\n" + "=" * 70)
            print("No se detectó una sesión iniciada en Flashscore.")
            print("Inicia sesión con tu cuenta en la ventana de Firefox abierta.")
            print("Cuando termines y veas tus favoritos cargados, presiona Enter aquí...")
            print("=" * 70)
            input()
            page.goto(FAVORITES_URL, wait_until="commit", timeout=fav_timeout)
            page.wait_for_selector(
                ".event.myfs, [data-testid='wcl-emptyState'], #live-table",
                timeout=fav_timeout,
            )
            self._cerrar_cookies(page)
            if self._necesita_login(page):
                logger.warning(
                    "El botón de usuario aún muestra estado sin sesión; se intentará continuar con el contenido visible."
                )

    def _necesita_login(self, page: Page) -> bool:
        """Detecta si el botón de usuario muestra 'CONECTAR' / login pendiente."""
        try:
            user_btn = page.locator("#user-menu").first
            if user_btn.count() > 0:
                texto = (user_btn.inner_text() or "").strip().upper()
                if any(cta in texto for cta in LOGIN_CTA_TEXTS):
                    return True
                if texto:
                    return False
        except PlaywrightError:
            pass
        return False

    def configurar_ajustes_favoritos(self, page: Page) -> dict[str, bool]:
        """Valida y ajusta el menú AJUSTES en /favoritos/ antes de leer los partidos."""
        fav_timeout = max(self.timeout_ms, 60000)
        objetivo_ajustes: dict[str, bool] = {
            "Ordenar por deporte": True,
            "Oculta Mis Equipos": True,
            "Clasificar en grupos": False,
        }

        try:
            page.wait_for_selector(
                "#myFsSettings .filters__settingsButton, [data-testid='wcl-emptyState']",
                state="visible",
                timeout=fav_timeout,
            )
            if (
                page.locator("#myFsSettings .filters__settingsButton").count() == 0
                and page.locator("[data-testid='wcl-emptyState']").count() > 0
            ):
                logger.info("La sección de Favoritos está vacía; no hay menú AJUSTES que configurar.")
                return {}
            # Esperar a que termine la hidratación inicial de eventos/skeleton si está presente.
            page.wait_for_selector(
                ".event.myfs, [data-testid='wcl-emptyState']",
                state="visible",
                timeout=fav_timeout,
            )
        except PlaywrightTimeoutError as exc:
            self._capturar_error(page, "favoritos_sin_ajustes")
            raise RuntimeError("No apareció el botón AJUSTES en /favoritos/.") from exc

        # Abrir el desplegable de AJUSTES (JS click evita intercepciones de anuncios/overlays).
        abierto = page.evaluate(
            """() => {
                const container = document.querySelector("#myFsSettings");
                if (!container) return false;
                if (container.classList.contains("filters__settings--open")) return true;
                const btn = container.querySelector(".filters__settingsButton");
                if (!btn) return false;
                btn.click();
                return true;
            }"""
        )
        if not abierto:
            self._capturar_error(page, "ajustes_no_abierto")
            raise RuntimeError("No se pudo abrir el menú AJUSTES en /favoritos/.")

        page.wait_for_selector(
            "#myFsSettings .filters__settingsWindow",
            state="visible",
            timeout=self.timeout_ms,
        )

        def _leer_estados() -> dict[str, bool]:
            return page.evaluate(
                """(etiquetas) => {
                    const estados = {};
                    const opciones = Array.from(
                        document.querySelectorAll("#myFsSettings .filters__settingsOption")
                    );
                    for (const etiqueta of etiquetas) {
                        const opt = opciones.find(o => (o.innerText || "").includes(etiqueta));
                        if (!opt) continue;
                        const toggle = opt.querySelector(".filters__settingsToggle");
                        const input = opt.querySelector("input[type='checkbox']");
                        if (toggle) {
                            estados[etiqueta] =
                                toggle.classList.contains("filters__settingsToggle--on") ||
                                toggle.getAttribute("aria-checked") === "true";
                        } else if (input) {
                            estados[etiqueta] = Boolean(input.checked);
                        }
                    }
                    return estados;
                }""",
                list(objetivo_ajustes.keys()),
            )

        estados_actuales = _leer_estados()
        hubo_cambios = False

        for etiqueta, deseado in objetivo_ajustes.items():
            actual = estados_actuales.get(etiqueta)
            if actual is None:
                logger.warning("No se encontró la opción '%s' dentro de AJUSTES.", etiqueta)
                continue
            if actual != deseado:
                logger.info(
                    "Cambiando ajuste '%s': %s -> %s",
                    etiqueta,
                    "ON" if actual else "OFF",
                    "ON" if deseado else "OFF",
                )
                page.evaluate(
                    """(lbl) => {
                        const opt = Array.from(
                            document.querySelectorAll("#myFsSettings .filters__settingsOption")
                        ).find(o => (o.innerText || "").includes(lbl));
                        if (!opt) return;
                        const target = opt.querySelector(".filters__settingsToggle") || opt;
                        target.click();
                    }""",
                    etiqueta,
                )
                page.wait_for_timeout(600)
                hubo_cambios = True
            else:
                logger.info(
                    "Ajuste '%s' ya coincide (%s).",
                    etiqueta,
                    "ON" if deseado else "OFF",
                )

        estados_finales = _leer_estados()

        # Cerrar el menú desplegable haciendo clic en "Cerrar".
        page.evaluate(
            """() => {
                const closeBtn = document.querySelector("#myFsSettings .filters__settingsClose");
                if (closeBtn) closeBtn.click();
            }"""
        )
        try:
            page.wait_for_selector(
                "#myFsSettings.filters__settings--closed",
                state="attached",
                timeout=self.timeout_ms,
            )
        except PlaywrightTimeoutError:
            pass

        if hubo_cambios:
            page.wait_for_timeout(1200)
            try:
                page.wait_for_selector(".sk--myfs", state="hidden", timeout=fav_timeout)
            except PlaywrightTimeoutError:
                pass
            page.wait_for_selector(
                ".event.myfs, [data-testid='wcl-emptyState']",
                state="visible",
                timeout=fav_timeout,
            )
            page.wait_for_timeout(800)

        return estados_finales

    def _extraer_partidos_manana(self, page: Page) -> list[PartidoObjetivo]:
        """Recorre en orden DOM /favoritos/ los partidos de FÚTBOL dentro del bloque 'Mañana'."""
        fav_timeout = max(self.timeout_ms, 45000)
        try:
            page.wait_for_selector(
                ".event.myfs, [data-testid='wcl-emptyState']",
                state="visible",
                timeout=fav_timeout,
            )
            page.wait_for_timeout(800)
        except PlaywrightTimeoutError as exc:
            self._capturar_error(page, "favoritos_sin_contenedor")
            raise RuntimeError("No se cargó el contenedor de eventos en /favoritos/.") from exc

        if page.locator(".event.myfs").count() == 0:
            logger.info("La sección de Favoritos está vacía; no hay partidos registrados.")
            return []

        datos = page.evaluate(
            """() => {
                const root = document.querySelector(".event.myfs");
                if (!root) return [];

                const nodos = root.querySelectorAll(
                    ".myFs__dateInfo, .sportHeader, .headerLeague__wrapper, .event__match"
                );
                let enManana = false;
                let enFutbol = false;
                let tieneSeparadorDeporte = false;
                let competicionActual = "";
                const resultados = [];

                for (const el of nodos) {
                    if (el.classList.contains("myFs__dateInfo")) {
                        const txt = (el.innerText || "").trim().toLowerCase();
                        if (txt.startsWith("mañana")) {
                            enManana = true;
                            enFutbol = false;
                            tieneSeparadorDeporte = false;
                            competicionActual = "";
                            continue;
                        }
                        if (enManana) {
                            break;
                        }
                        continue;
                    }

                    if (!enManana) continue;

                    if (el.classList.contains("sportHeader")) {
                        tieneSeparadorDeporte = true;
                        const sportTxt = (
                            el.querySelector(".sportHeader__name")?.innerText ||
                            el.innerText ||
                            ""
                        ).trim().toUpperCase();
                        const esFutbol =
                            sportTxt === "FÚTBOL" ||
                            sportTxt === "FUTBOL" ||
                            el.classList.contains("soccer");

                        if (esFutbol) {
                            enFutbol = true;
                            competicionActual = "";
                        } else if (enFutbol) {
                            break;
                        } else {
                            enFutbol = false;
                        }
                        continue;
                    }

                    if (tieneSeparadorDeporte && !enFutbol) continue;

                    if (el.classList.contains("headerLeague__wrapper")) {
                        const cat = el.querySelector(".headerLeague__category-text")?.innerText?.trim() || "";
                        const title = el.querySelector(".headerLeague__title-text, .headerLeague__title")?.innerText?.trim() || "";
                        competicionActual = [cat, title].filter(Boolean).join(": ");
                        continue;
                    }

                    if (el.classList.contains("event__match")) {
                        const sportContainer = el.closest(".sportName");
                        if (sportContainer && !sportContainer.classList.contains("soccer")) {
                            continue;
                        }

                        const linkEl = el.querySelector('a.eventRowLink, a[href*="/partido/"]');
                        const href = linkEl ? linkEl.getAttribute("href") : "";
                        if (!href) continue;

                        const hora = el.querySelector(".event__time")?.innerText?.trim() || "";
                        const local = el.querySelector(".event__homeParticipant [data-testid='wcl-scores-simple-text-01'], .event__homeParticipant, [class*='homeParticipant']")?.innerText?.trim() || "";
                        const visitante = el.querySelector(".event__awayParticipant [data-testid='wcl-scores-simple-text-01'], .event__awayParticipant, [class*='awayParticipant']")?.innerText?.trim() || "";

                        resultados.push({
                            competicion: competicionActual,
                            hora_partido: hora,
                            equipo_local: local.replace(/\\s+/g, " "),
                            equipo_visitante: visitante.replace(/\\s+/g, " "),
                            href: href
                        });
                    }
                }
                return resultados;
            }"""
        )

        partidos: list[PartidoObjetivo] = []
        vistos: set[str] = set()
        for item in datos:
            url_partido = limpiar_url_partido(item.get("href", ""))
            if not url_partido or url_partido in vistos:
                continue
            vistos.add(url_partido)
            partidos.append(
                PartidoObjetivo(
                    competicion=item.get("competicion", ""),
                    hora_partido=item.get("hora_partido", ""),
                    equipo_local=item.get("equipo_local", ""),
                    equipo_visitante=item.get("equipo_visitante", ""),
                    url_partido=url_partido,
                )
            )
        return partidos

    def _completar_urls_equipos(self, page: Page, partido: PartidoObjetivo) -> None:
        """Entra a la ficha del partido objetivo para obtener las URLs de local y visitante."""
        try:
            self._navegar(page, partido.url_partido, wait_selector=".duelParticipant__home")
            page.wait_for_selector(
                ".duelParticipant__home a[href*='/equipo/']",
                state="attached",
                timeout=self.timeout_ms,
            )
            page.wait_for_selector(
                ".duelParticipant__away a[href*='/equipo/']",
                state="attached",
                timeout=self.timeout_ms,
            )
        except PlaywrightError as exc:
            self._capturar_error(page, f"partido_objetivo_{partido.equipo_local}")
            logger.error("Error abriendo partido objetivo %s: %s", partido.url_partido, exc)
            return

        info = page.evaluate(
            """() => {
                const homeEl = document.querySelector(".duelParticipant__home a[href*='/equipo/']");
                const awayEl = document.querySelector(".duelParticipant__away a[href*='/equipo/']");
                const homeName = document.querySelector(".duelParticipant__home .participant__participantName")?.innerText?.trim() || "";
                const awayName = document.querySelector(".duelParticipant__away .participant__participantName")?.innerText?.trim() || "";
                const startTime = document.querySelector(".duelParticipant__startTime")?.innerText?.trim() || "";
                return {
                    homeHref: homeEl ? homeEl.getAttribute("href") : "",
                    awayHref: awayEl ? awayEl.getAttribute("href") : "",
                    homeName,
                    awayName,
                    startTime,
                };
            }"""
        )

        if info.get("homeName"):
            partido.equipo_local = info["homeName"]
        if info.get("awayName"):
            partido.equipo_visitante = info["awayName"]
        if not partido.hora_partido and info.get("startTime"):
            partido.hora_partido = info["startTime"]

        partido.url_equipo_local = limpiar_url_equipo(info.get("homeHref", ""))
        partido.url_equipo_visitante = limpiar_url_equipo(info.get("awayHref", ""))
        partido.id_equipo_local = extraer_id_equipo(partido.url_equipo_local)
        partido.id_equipo_visitante = extraer_id_equipo(partido.url_equipo_visitante)

    def _obtener_ultimos_5_partidos(self, page: Page, url_equipo: str, nombre_equipo: str) -> list[str]:
        """Navega a <url_equipo>/resultados/ y devuelve las URLs de los primeros 5 finalizados."""
        if not url_equipo:
            return []
        url_resultados = url_equipo.rstrip("/") + "/resultados/"
        try:
            self._navegar(page, url_resultados, wait_selector=".event__match")
        except PlaywrightError as exc:
            self._capturar_error(page, f"resultados_{nombre_equipo}")
            logger.error("Error cargando resultados de %s (%s): %s", nombre_equipo, url_resultados, exc)
            return []

        enlaces = page.evaluate(
            """() => {
                const matches = Array.from(document.querySelectorAll(".event__match"));
                const urls = [];
                for (const m of matches) {
                    if (m.classList.contains("event__match--scheduled")) continue;
                    const stage = (m.querySelector(".event__stage--block")?.innerText || "").trim();
                    if (/aplaz|cancel|susp|wo/i.test(stage)) continue;

                    const homeScore = (m.querySelector(".event__score--home")?.innerText || "").trim();
                    const awayScore = (m.querySelector(".event__score--away")?.innerText || "").trim();
                    if (!/^\\d+$/.test(homeScore) || !/^\\d+$/.test(awayScore)) continue;

                    const link = m.querySelector('a.eventRowLink, a[href*="/partido/"]');
                    const href = link ? link.getAttribute("href") : "";
                    if (href) urls.push(href);
                    if (urls.length >= 5) break;
                }
                return urls;
            }"""
        )
        return [limpiar_url_partido(u) for u in enlaces if u][:5]

    def _abrir_vista_estadisticas(self, page: Page, url_partido_hist: str) -> bool:
        """Abre la vista de estadísticas del partido completo con fallback entre rutas nuevas y /0/."""
        for candidato in construir_urls_estadisticas(url_partido_hist):
            try:
                status = self._navegar(page, candidato)
                if status and status >= 400:
                    continue
                page.wait_for_selector(".duelParticipant__home", state="visible", timeout=self.timeout_ms)
                try:
                    page.wait_for_selector('[data-testid="wcl-statistics"], .stat__row', state="visible", timeout=7000)
                except PlaywrightTimeoutError:
                    # El partido puede ser válido pero no tener estadísticas registradas.
                    pass
                return True
            except PlaywrightError:
                continue

        # Último fallback: abrir ficha del partido y pulsar la pestaña Estadísticas.
        try:
            self._navegar(page, url_partido_hist, wait_selector=".duelParticipant__home")
            tab = page.locator('a[href*="estadisticas"]').first
            if tab.count() > 0:
                tab.click()
                page.wait_for_timeout(1500)
                return True
        except PlaywrightError as exc:
            self._capturar_error(page, "estadisticas_fallback")
            logger.warning("No se pudo abrir vista de estadísticas para %s: %s", url_partido_hist, exc)
        return False

    def _extraer_estadisticas_partido(
        self,
        page: Page,
        equipo_analizado: str,
        id_equipo_analizado: str,
        url_partido_hist: str,
    ) -> list[EstadisticaHistorica]:
        """Extrae marcador, fecha, condición y todas las métricas del partido completo."""
        if not self._abrir_vista_estadisticas(page, url_partido_hist):
            self._capturar_error(page, f"stats_{equipo_analizado}")
            return []

        datos = page.evaluate(
            """() => {
                const homeName = document.querySelector(".duelParticipant__home .participant__participantName")?.innerText?.trim() || "";
                const awayName = document.querySelector(".duelParticipant__away .participant__participantName")?.innerText?.trim() || "";
                const homeHref = document.querySelector(".duelParticipant__home a[href*='/equipo/']")?.getAttribute("href") || "";
                const awayHref = document.querySelector(".duelParticipant__away a[href*='/equipo/']")?.getAttribute("href") || "";
                const scoreText = (document.querySelector(".detailScore__wrapper")?.innerText || "").replace(/\\s+/g, " ").trim();
                const fechaJugado = (document.querySelector(".duelParticipant__startTime")?.innerText || "").trim();

                const stats = [];
                const seen = new Set();

                for (const row of document.querySelectorAll('[data-testid="wcl-statistics"]')) {
                    const labelRow = row.firstElementChild;
                    if (!labelRow || labelRow.children.length < 3) continue;
                    const kids = labelRow.children;
                    const homeVal = (kids[0].innerText || "").replace(/\\s+/g, " ").trim();
                    const nameEl = kids[1].querySelector('[data-testid="wcl-simple-text-01"]') || kids[1];
                    const statName = (nameEl.innerText || "").replace(/\\s+/g, " ").trim();
                    const awayVal = (kids[2].innerText || "").replace(/\\s+/g, " ").trim();
                    if (!statName || seen.has(statName)) continue;
                    seen.add(statName);
                    stats.push({ name: statName, homeVal, awayVal });
                }

                if (stats.length === 0) {
                    for (const row of document.querySelectorAll(".stat__row")) {
                        const homeVal = (row.querySelector(".stat__homeValue")?.innerText || "").trim();
                        const statName = (row.querySelector(".stat__categoryName")?.innerText || "").trim();
                        const awayVal = (row.querySelector(".stat__awayValue")?.innerText || "").trim();
                        if (!statName || seen.has(statName)) continue;
                        seen.add(statName);
                        stats.push({ name: statName, homeVal, awayVal });
                    }
                }

                return { homeName, awayName, homeHref, awayHref, scoreText, fechaJugado, stats };
            }"""
        )

        home_name = datos.get("homeName", "")
        away_name = datos.get("awayName", "")
        home_id = extraer_id_equipo(datos.get("homeHref", ""))
        away_id = extraer_id_equipo(datos.get("awayHref", ""))
        goles_local, goles_visitante = parsear_marcador(datos.get("scoreText", ""))
        fecha_jugado = datos.get("fechaJugado", "")

        es_local = self._determinar_condicion_local(
            equipo_analizado=equipo_analizado,
            id_equipo_analizado=id_equipo_analizado,
            home_name=home_name,
            away_name=away_name,
            home_id=home_id,
            away_id=away_id,
        )
        if es_local is None:
            logger.warning(
                "No se pudo identificar si '%s' (%s) fue local o visitante en %s (%s vs %s).",
                equipo_analizado,
                id_equipo_analizado,
                url_partido_hist,
                home_name,
                away_name,
            )
            return []

        if es_local:
            condicion = "Local"
            equipo_rival = away_name
            goles_favor, goles_contra = goles_local, goles_visitante
        else:
            condicion = "Visitante"
            equipo_rival = home_name
            goles_favor, goles_contra = goles_visitante, goles_local

        registros: list[EstadisticaHistorica] = []
        for st in datos.get("stats", []):
            valor_equipo = st["homeVal"] if es_local else st["awayVal"]
            valor_rival = st["awayVal"] if es_local else st["homeVal"]
            registros.append(
                EstadisticaHistorica(
                    equipo_analizado=equipo_analizado,
                    equipo_rival=equipo_rival,
                    condicion=condicion,
                    fecha_jugado=fecha_jugado,
                    goles_favor=goles_favor,
                    goles_contra=goles_contra,
                    nombre_estadistica=st["name"],
                    valor_equipo=valor_equipo,
                    valor_rival=valor_rival,
                    url_partido_historico=url_partido_hist,
                )
            )
        return registros

    @staticmethod
    def _determinar_condicion_local(
        *,
        equipo_analizado: str,
        id_equipo_analizado: str,
        home_name: str,
        away_name: str,
        home_id: str,
        away_id: str,
    ) -> bool | None:
        """Determina si el equipo analizado jugó de Local usando su ID o nombre normalizado."""
        if id_equipo_analizado:
            if id_equipo_analizado == home_id:
                return True
            if id_equipo_analizado == away_id:
                return False

        objetivo = equipo_analizado.strip().lower()
        local_norm = home_name.strip().lower()
        visit_norm = away_name.strip().lower()
        if objetivo and objetivo == local_norm:
            return True
        if objetivo and objetivo == visit_norm:
            return False
        if objetivo and objetivo in local_norm:
            return True
        if objetivo and objetivo in visit_norm:
            return False
        return None

    def _abrir_contexto_firefox(
        self,
        playwright: Any,
        *,
        headless: bool,
    ) -> tuple[Browser | None, BrowserContext, Page]:
        """Crea el navegador/contexto Firefox (state.json o perfil persistente) con bloqueo."""
        browser: Browser | None = None
        if self.state_file.exists():
            logger.info(
                "Iniciando Firefox con storage_state=%s (headless=%s)",
                self.state_file,
                headless,
            )
            browser = playwright.firefox.launch(headless=headless)
            context = browser.new_context(
                storage_state=str(self.state_file),
                locale="es-CO",
                timezone_id="America/Bogota",
                viewport={"width": 1920, "height": 1080},
            )
            page = context.new_page()
        elif self.is_github_actions:
            logger.warning(
                "No se encontró %s en GitHub Actions; iniciando contexto limpio.",
                self.state_file,
            )
            browser = playwright.firefox.launch(headless=headless)
            context = browser.new_context(
                locale="es-CO",
                timezone_id="America/Bogota",
                viewport={"width": 1920, "height": 1080},
            )
            page = context.new_page()
        else:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            logger.info(
                "Iniciando Firefox con perfil persistente=%s (headless=%s)",
                self.profile_dir,
                headless,
            )
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=headless,
                locale="es-CO",
                timezone_id="America/Bogota",
                viewport={"width": 1920, "height": 1080},
            )
            page = context.pages[0] if context.pages else context.new_page()

        self._configurar_bloqueo_recursos(page)
        return browser, context, page

    def obtener_partidos_manana_favoritos(self, headless: bool | None = None) -> list[PartidoObjetivo]:
        """Extrae únicamente los partidos de mañana en 'Mis partidos' desde /favoritos/."""
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        if self.is_github_actions:
            use_headless = True
        elif headless is not None:
            use_headless = headless
        elif self._headless_explicit is not None:
            use_headless = self._headless_explicit
        else:
            use_headless = True

        with sync_playwright() as p:
            browser, context, page = self._abrir_contexto_firefox(p, headless=use_headless)
            try:
                logger.info("Modo híbrido: abriendo favoritos de Flashscore: %s", FAVORITES_URL)
                self._verificar_sesion_favoritos(page, allow_interactive_login=False)

                # Esperar brevemente a que Flashscore sincronice los eventos de la cuenta.
                try:
                    page.wait_for_selector(".sk--myfs", state="hidden", timeout=max(self.timeout_ms, 45000))
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(1200)

                estados = self.configurar_ajustes_favoritos(page)
                if estados:
                    esperado = {
                        "Ordenar por deporte": True,
                        "Oculta Mis Equipos": True,
                        "Clasificar en grupos": False,
                    }
                    if any(estados.get(k) != v for k, v in esperado.items()):
                        self._capturar_error(page, "ajustes_no_aplicados")
                        raise RuntimeError(
                            f"No se pudo verificar la configuración exacta de AJUSTES: {estados}"
                        )

                partidos = self._extraer_partidos_manana(page)
                logger.info("Partidos de mañana detectados en 'Mis partidos': %d", len(partidos))
                return partidos
            finally:
                context.close()
                if browser is not None:
                    browser.close()

    def ejecutar(self) -> ResultadoExtraccion:
        """Ejecuta el flujo completo de extracción usando state.json o perfil persistente."""
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        resultado = ResultadoExtraccion()
        cache_equipos: dict[str, list[EstadisticaHistorica]] = {}

        with sync_playwright() as p:
            browser, context, page = self._abrir_contexto_firefox(p, headless=self.headless)
            try:
                logger.info("Abriendo favoritos de Flashscore: %s", FAVORITES_URL)
                self._verificar_sesion_favoritos(page)
                self.configurar_ajustes_favoritos(page)

                partidos = self._extraer_partidos_manana(page)
                resultado.partidos_manana = partidos
                logger.info("Partidos detectados para mañana en Favoritos: %d", len(partidos))

                for partido in partidos:
                    self._completar_urls_equipos(page, partido)
                    metricas_partido: list[EstadisticaHistorica] = []

                    equipos = [
                        (partido.equipo_local, partido.url_equipo_local, partido.id_equipo_local),
                        (partido.equipo_visitante, partido.url_equipo_visitante, partido.id_equipo_visitante),
                    ]
                    for nombre_eq, url_eq, id_eq in equipos:
                        if not url_eq:
                            logger.warning("Sin URL de equipo para %s en %s", nombre_eq, partido.url_partido)
                            continue

                        cache_key = id_eq or url_eq
                        if cache_key in cache_equipos:
                            metricas_partido.extend(cache_equipos[cache_key])
                            continue

                        logger.info("Extrayendo últimos 5 partidos de %s (%s)", nombre_eq, url_eq)
                        resultado.equipos_procesados += 1
                        urls_hist = self._obtener_ultimos_5_partidos(page, url_eq, nombre_eq)
                        stats_equipo: list[EstadisticaHistorica] = []

                        for url_hist in urls_hist:
                            stats_hist = self._extraer_estadisticas_partido(
                                page=page,
                                equipo_analizado=nombre_eq,
                                id_equipo_analizado=id_eq,
                                url_partido_hist=url_hist,
                            )
                            stats_equipo.extend(stats_hist)

                        cache_equipos[cache_key] = stats_equipo
                        metricas_partido.extend(stats_equipo)

                    resultado.metricas_por_partido[partido.url_partido] = metricas_partido
            finally:
                context.close()
                if browser is not None:
                    browser.close()

        return resultado
