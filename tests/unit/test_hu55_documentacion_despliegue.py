"""HU-55 esc. 4: la documentación entregable del despliegue no se contradice.

En producción (panel de Railway observado el 29 y 30/11/2026) el servicio
construye con `infra-local/backend/Dockerfile` y corre `alembic upgrade head`
como pre-deploy: lo mismo que fija `railway.json`. Estas pruebas evitan que
vuelva a aparecer la versión anterior («producción construye con Railpack y
no aplica railway.json») y que la guía y `railway.json` se separen."""

import json
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
GUIA = RAIZ / "docs" / "operacion" / "HU-55_despliegue_railway.md"
ENTREGABLES = [
    RAIZ / "README.md",
    GUIA,
    RAIZ / "infra-local" / "backend" / "Dockerfile",
    RAIZ / "scripts" / "arrancar_api.py",
    RAIZ / "tests" / "unit" / "test_hu55_arranque.py",
    RAIZ / "docs" / "operacion" / "RESPALDO_RAILWAY.md",
]
AFIRMACIONES_OBSOLETAS = [
    r"producción\s+(se\s+)?construye\s+con\s+Railpack",
    r"tampoco\s+(se\s+)?aplic\w*\s+`?railway\.json",
    # Con el panel en Railpack, Railway aplicaba igual `railway.json` (log de build).
    r"dependía\s+de\s+lo\s+que\s+se\s+escribiera\s+a\s+mano\s+en\s+el\s+panel",
    # El 15/11 se cargó el panel del Backend y la observación del 29 y 30/11 lo muestra.
    r"Servicio\s+Backend\W+\s*hoy\s+también\s+toma\s+su\s+configuración\s+del\s+`?railway\.json",
    # Evidencia HU-29 del 15/11: builder, programa y reinicio del cron ya están en su panel.
    r"respaldo-postgres`?\)?\s+también\s+depende\s+de\s+config-as-code",
]


def _seccion(texto: str, titulo: str) -> str:
    inicio = texto.index(titulo)
    siguiente = texto.find("\n## ", inicio + len(titulo))
    return texto[inicio : siguiente if siguiente != -1 else len(texto)]


def test_ningun_entregable_dice_que_produccion_construye_con_railpack():
    contradicciones = [
        f"{ruta.relative_to(RAIZ)}: {patron}"
        for ruta in ENTREGABLES
        for patron in AFIRMACIONES_OBSOLETAS
        if re.search(patron, " ".join(ruta.read_text(encoding="utf-8").split()), re.IGNORECASE)
    ]
    assert contradicciones == []


def test_la_tabla_del_panel_de_la_guia_coincide_con_railway_json():
    config = json.loads((RAIZ / "railway.json").read_text(encoding="utf-8"))
    build, deploy = config["build"], config["deploy"]
    assert build["builder"] == "DOCKERFILE"
    panel = _seccion(GUIA.read_text(encoding="utf-8"), "## Configuración del panel")
    filas = {
        "Builder": "Dockerfile",
        "Dockerfile Path": f"`{build['dockerfilePath']}`",
        "Pre-deploy Command": f"`{deploy['preDeployCommand'][0]}`",
        "Custom Start Command": f"`{deploy['startCommand']}`",
        "Healthcheck Path / Timeout": f"`{deploy['healthcheckPath']}` / {deploy['healthcheckTimeout']} s",
        "Restart Policy": f"On Failure, {deploy['restartPolicyMaxRetries']} reintentos",
        "Replicas": str(deploy["numReplicas"]),
    }
    for campo, valor in filas.items():
        assert re.search(rf"\|[^|\n]*{re.escape(campo)}[^|\n]*\|\s*{re.escape(valor)}\s*\|", panel), campo
    assert deploy["restartPolicyType"] == "ON_FAILURE"
    assert deploy["sleepApplication"] is False and "Serverless | desactivado" in panel


def test_la_guia_recomienda_las_variables_de_produccion_pendientes():
    """Recomendaciones, no cambios aplicados: la guía dice qué falta definir."""
    pendientes = _seccion(GUIA.read_text(encoding="utf-8"), "## Variables de producción recomendadas")
    assert "`FORWARDED_ALLOW_IPS`" in pendientes and "`100.64.0.0/10`" in pendientes
    assert "`RAILWAY_DEPLOYMENT_DRAINING_SECONDS`" in pendientes and "`30`" in pendientes
    assert "`TRAZABILIDAD_V3_DESDE`" in pendientes
    assert "sin aplicar" in pendientes


def test_cada_fila_de_las_variables_recomendadas_tiene_sus_cuatro_celdas():
    """Variable, valor recomendado, situación observada y por qué, sin remitir
    a la misma sección."""
    pendientes = _seccion(GUIA.read_text(encoding="utf-8"), "## Variables de producción recomendadas")
    filas = [linea for linea in pendientes.splitlines() if linea.startswith("| `")]
    assert len(filas) == 3
    for fila in filas:
        celdas = [c.strip() for c in fila.strip().strip("|").split("|")]
        assert len(celdas) == 4 and all(celdas), fila
        assert "Variables de producción recomendadas" not in fila, fila
