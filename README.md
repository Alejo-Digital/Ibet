# Flashscore Favorites Scraper (Últimos 5 Partidos)

Proyecto modular en Python con **Playwright (Firefox)** y **SQLite** para extraer las estadísticas históricas de los últimos 5 partidos finalizados de cada equipo que juega **mañana** en tu sección de **Favoritos** de [Flashscore Colombia](https://www.flashscore.co/).

## Estructura del proyecto

- `main.py`: Orquesta el flujo completo, guarda los resultados en SQLite e imprime el resumen en consola.
- `scraper.py`: Implementa la navegación con `playwright.firefox.launch_persistent_context`, espera explícita de selectores, pausas aleatorias (1.5 a 3 s), cierre automático del banner de cookies (`#onetrust-accept-btn-handler`) y capturas de error en `logs/`.
- `database.py`: Crea y gestiona `data/flashscore_stats.db` con las tablas `partidos_objetivo` y `estadisticas_ultimos_5`.
- `requirements.txt`: Dependencias (`playwright`, `pandas`).
- `firefox_profile/`: Perfil persistente de Firefox donde se conserva tu sesión de Flashscore (se crea automáticamente).
- `data/flashscore_stats.db`: Base de datos SQLite generada al ejecutar el script.
- `logs/`: Registro de ejecución (`scraper.log`) y capturas PNG en caso de errores.

## Instalación

1. Activa o verifica el entorno virtual `.venv`:

```bash
source .venv/bin/activate
```

Si necesitas recrearlo desde cero:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install firefox
```

## Primer inicio de sesión y ejecución

1. Ejecuta el script principal con el entorno virtual activo:

```bash
python main.py
```

2. Se abrirá una ventana de **Firefox** controlada por Playwright apuntando a `https://www.flashscore.co/favoritos/` usando el perfil `./firefox_profile`.
3. **Primera vez:** Si no tienes sesión iniciada, el programa se pausará en consola con el mensaje para que inicies sesión en la ventana de Firefox. Inicia sesión con tu cuenta de Flashscore, verifica que aparezcan tus favoritos y presiona **Enter** en la terminal para continuar.
4. **Siguientes ejecuciones:** Tu sesión quedará guardada en `./firefox_profile`, por lo que no tendrás que volver a autenticarte salvo que cierres sesión o caduque tu cookie.

## Consultar los datos con pandas

```python
import sqlite3
import pandas as pd

with sqlite3.connect("data/flashscore_stats.db") as conn:
    partidos = pd.read_sql_query("SELECT * FROM partidos_objetivo", conn)
    stats = pd.read_sql_query("SELECT * FROM estadisticas_ultimos_5", conn)

print(partidos.head())
print(stats.head())
```
