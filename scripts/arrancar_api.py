"""HU-55 esc. 1 y 3 / HU-12 esc. 4: arranque único de la API en producción.

Uso (Dockerfile, Procfile, railpack.json y railway.json apuntan aquí):

    python -m scripts.arrancar_api

Producción construye con el Dockerfile `infra-local/backend/Dockerfile` (panel
observado el 29 y 30/11/2026). El archivo de config-as-code (`railway.json`) lo
lee la plataforma Railway, no el builder; Railpack tampoco usa el `CMD` del
Dockerfile. Para que el arranque no dependa del builder ni de cada copia del
comando (panel, `railway.json`, `railpack.json`, `Procfile`, `CMD`), este
módulo es el único lugar que fija estos parámetros:

- `workers=1` explícito: SSE, la cola de correo y el consumidor MQTT con
  `client_id` fijo viven en el proceso (README, «Topología»). Uvicorn tomaría
  `WEB_CONCURRENCY` del entorno si no se fijara aquí.
- `proxy_headers=True` y `forwarded_allow_ips` desde `FORWARDED_ALLOW_IPS`
  (por defecto 127.0.0.1, el mismo valor que tenía el `CMD` del Dockerfile).
  Railway termina TLS en su borde: sin confiar en ese proxy, el backend ve la
  IP del proxy y `http`, y la cuota de login por IP (HU-39) y la IP de la
  bitácora (HU-42/HU-50) quedan mal atribuidas.
- `PORT` lo asigna Railway (8000 en local).
- N1, apagado ordenado: al llegar el SIGTERM, `ServidorColdCare` cierra los
  flujos SSE abiertos (el navegador reconecta solo contra el despliegue nuevo)
  ANTES de que uvicorn espere a que cierren las conexiones, y
  `timeout_graceful_shutdown` (`APAGADO_GRACIA_SEGUNDOS`, 10 s por defecto)
  acota esa espera. Sin las dos cosas, un tablero abierto dejaba a uvicorn en
  «Waiting for connections to close» para siempre y el shutdown del lifespan
  (desconexión MQTT, `despachador.detener`, liberar el candado D10) no corría.
  El tope solo cubre la espera de las conexiones: el lifespan corre después
  (hasta ~10 s), así que el drenaje de Railway (tiempo entre SIGTERM y
  SIGKILL, `RAILWAY_DEPLOYMENT_DRAINING_SECONDS`) debe ser mayor que la suma.
  Railway da 0 s por defecto: el README pide fijarlo en
  `DRENAJE_RAILWAY_RECOMENDADO_SEGUNDOS` (30 s).

Deja en el entorno `COLDCARE_ARRANQUE` y `COLDCARE_WORKERS` para que
`/health/detalle` muestre con qué comando arrancó realmente el proceso: si el
panel de Railway tuviera otro comando escrito a mano, se nota en la evidencia
(`scripts.evidencia_despliegue`).
"""

import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from src.interface.api.sse_broadcaster import cerrar_todos as cerrar_flujos_sse

APP = "src.interface.main:app"
LANZADOR = "scripts.arrancar_api"
COMANDO = f"python -m {LANZADOR}"
WORKERS = 1
PUERTO_POR_DEFECTO = 8000
FORWARDED_ALLOW_IPS_POR_DEFECTO = "127.0.0.1"
# N1: segundos que uvicorn espera a que cierren las conexiones tras el SIGTERM
# antes de cancelarlas. Cubre una petición en curso y la comprobación de sesión
# de un stream SSE (D9, hasta 5 s) y deja margen al lifespan dentro del drenaje.
APAGADO_GRACIA_SEGUNDOS_POR_DEFECTO = 10
DRENAJE_RAILWAY_RECOMENDADO_SEGUNDOS = 30
# Código con el que `uvicorn.run` sale si el servidor no llegó a arrancar.
SALIDA_SIN_ARRANQUE = 3
RAIZ = Path(__file__).resolve().parents[1]


def comandos_de_arranque(raiz: Path = RAIZ) -> dict[str, str | None]:
    """Comando de arranque que declara cada vía de despliegue del repositorio
    (None si el archivo no lo declara). Todas deben ser `COMANDO`: lo comprueban
    las pruebas y `scripts.evidencia_despliegue`, sin red ni credenciales."""

    def leer(nombre: str) -> str | None:
        ruta = raiz / nombre
        return ruta.read_text(encoding="utf-8") if ruta.is_file() else None

    procfile = leer("Procfile") or ""
    web = re.search(r"^web:\s*(.+?)\s*$", procfile, flags=re.MULTILINE)
    railpack = json.loads(leer("railpack.json") or "{}")
    railway = json.loads(leer("railway.json") or "{}")
    cmd = re.search(r"^CMD\s+(\[.*\])\s*$", leer("infra-local/backend/Dockerfile") or "", flags=re.MULTILINE)
    return {
        "Procfile": web.group(1) if web else None,
        "railpack.json": (railpack.get("deploy") or {}).get("startCommand"),
        "railway.json": (railway.get("deploy") or {}).get("startCommand"),
        "Dockerfile": " ".join(json.loads(cmd.group(1))) if cmd else None,
    }


def _apagado_gracia_segundos(entorno: Mapping[str, str]) -> int:
    valor = (entorno.get("APAGADO_GRACIA_SEGUNDOS") or "").strip()
    if not valor:
        return APAGADO_GRACIA_SEGUNDOS_POR_DEFECTO
    if not valor.isdigit():
        raise ValueError(f"APAGADO_GRACIA_SEGUNDOS debe ser un entero de segundos >= 0, no {valor!r}.")
    return int(valor)


def configuracion_uvicorn(entorno: Mapping[str, str] | None = None) -> dict:
    """Argumentos de `uvicorn.Config` para producción. Sin efectos: se prueba sola."""
    entorno = os.environ if entorno is None else entorno
    puerto = (entorno.get("PORT") or "").strip()
    return {
        "app": APP,
        # El contenedor solo expone este puerto al proxy de la plataforma.
        "host": "0.0.0.0",
        "port": int(puerto) if puerto else PUERTO_POR_DEFECTO,
        "workers": WORKERS,
        "proxy_headers": True,
        "forwarded_allow_ips": (entorno.get("FORWARDED_ALLOW_IPS") or "").strip() or FORWARDED_ALLOW_IPS_POR_DEFECTO,
        "timeout_graceful_shutdown": _apagado_gracia_segundos(entorno),
    }


class ServidorColdCare(uvicorn.Server):
    """N1: uvicorn que cierra los flujos SSE al iniciarse el apagado.

    Uvicorn envía el shutdown del lifespan solo DESPUÉS de que cierren todas las
    conexiones, así que el lifespan no puede enterarse a tiempo; este es el
    primer punto, ya dentro del bucle de eventos, en que el apagado empezó
    (tras el SIGTERM/SIGINT o `should_exit`)."""

    async def shutdown(self, sockets=None) -> None:
        abiertos = cerrar_flujos_sse()
        if abiertos:
            logging.getLogger("uvicorn.error").info("Apagado: se cierran %d flujos SSE abiertos.", abiertos)
        await super().shutdown(sockets)


def main() -> None:
    configuracion = configuracion_uvicorn()
    os.environ["COLDCARE_ARRANQUE"] = LANZADOR
    os.environ["COLDCARE_WORKERS"] = str(configuracion["workers"])
    # Con workers=1 uvicorn sirve en este mismo proceso (PID 1 en el
    # contenedor), así que recibe el SIGTERM del redespliegue sin intermediarios.
    # Es lo que hace `uvicorn.run` con un solo worker, con nuestro servidor.
    servidor = ServidorColdCare(uvicorn.Config(**configuracion))
    try:
        servidor.run()
    except KeyboardInterrupt:  # pragma: no cover
        pass
    if not servidor.started:
        sys.exit(SALIDA_SIN_ARRANQUE)


if __name__ == "__main__":
    main()
