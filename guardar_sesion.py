"""Script auxiliar para iniciar sesión en Flashscore y exportar state.json."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

FLASHSCORE_URL = "https://www.flashscore.co/"
STATE_PATH = "state.json"


def main() -> None:
    """Abre Firefox visible para autenticar la cuenta y guardar cookies/storage en state.json."""
    with sync_playwright() as p:
        browser = p.firefox.launch(headless=False)
        context = browser.new_context(
            locale="es-CO",
            timezone_id="America/Bogota",
            viewport={"width": 1920, "height": 1080},
        )
        page = context.new_page()
        page.goto(FLASHSCORE_URL, wait_until="domcontentloaded", timeout=60000)

        print("\n" + "=" * 72)
        print("INSTRUCCIONES PARA EXPORTAR TU SESIÓN DE FLASHSCORE")
        print("=" * 72)
        print("1. En la ventana de Firefox abierta, acepta las cookies si aparecen.")
        print("2. Inicia sesión con tu cuenta de Flashscore.")
        print("3. Ingresa a la sección FAVORITOS y verifica tus equipos/partidos.")
        print("4. Abre el menú AJUSTES y verifica esta configuración exacta:")
        print("   - Ordenar por deporte  -> ACTIVADO (ON)")
        print("   - Oculta Mis Equipos   -> ACTIVADO (ON)")
        print("   - Clasificar en grupos -> DESACTIVADO (OFF)")
        print("   (Luego pulsa 'Cerrar' en el menú AJUSTES).")
        print("5. Cuando todo esté listo, vuelve a esta terminal y presiona Enter...")
        print("=" * 72)
        input()

        context.storage_state(path=STATE_PATH)
        print(f"Sesión exportada correctamente en '{STATE_PATH}'.")

        context.close()
        browser.close()


if __name__ == "__main__":
    main()
