"""HU-38: resumen COMPLETO del periodo de un reporte BPA.

Lo comparten el JSON de /api/reportes/bpa (resumen en pantalla) y el PDF. Todas
las cifras salen de agregados SQL (COUNT/MIN/MAX/AVG, GROUP BY por equipo e
intervalo, LEAD para el tiempo en rango) sobre TODAS las lecturas del periodo:
a 10 s de cadencia un mes son ~268 000 lecturas, y ninguna de estas cifras
depende del tope de filas de los listados de detalle."""

import math
from datetime import datetime, timezone

from src.application.use_cases.consultar_serie_termica import detectar_brechas
from src.application.use_cases.verificar_integridad_registro import (
    ALCANCE_CORTE_V3,
    ALCANCE_DEGRADACION_LIMITADA,
    ProteccionDegradacion,
)
from src.application.use_cases.vigilar_sin_datos import N_INTERVALOS_SIN_DATOS, umbral_sin_datos
from src.domain.repositories.i_accion_correctiva_repository import IAccionCorrectivaRepository
from src.domain.repositories.i_alerta_repository import IAlertaRepository
from src.domain.repositories.i_estado_nodo_repository import IEstadoNodoRepository
from src.domain.repositories.i_incidente_repository import IIncidenteRepository
from src.domain.repositories.i_lectura_repository import ILecturaRepository
from src.domain.repositories.i_trazabilidad_repository import ITrazabilidadRepository
from src.domain.value_objects.rango_termico import RANGO_TERMICO_BPA

TEMP_MIN_RANGO = RANGO_TERMICO_BPA.minimo_celsius
TEMP_MAX_RANGO = RANGO_TERMICO_BPA.maximo_celsius
VERIFICACIONES_POR_PAGINA = 200

# Curva del resumen: como mucho ~120 puntos por equipo, con intervalos
# "redondos" (5 min … 1 semana) alineados a la época UNIX.
TRAMOS_CURVA = 120
_INTERVALOS_CURVA = (300, 600, 900, 1800, 3600, 7200, 10_800, 21_600, 43_200, 86_400, 172_800, 604_800)
UN_DIA = 86_400


def como_utc(valor: datetime) -> datetime:
    return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)


def intervalo_curva(desde: datetime, hasta: datetime, tramos: int = TRAMOS_CURVA) -> int:
    """Primer intervalo redondo con el que el periodo cabe en `tramos` puntos."""
    segundos = max(1.0, (como_utc(hasta) - como_utc(desde)).total_seconds())
    crudo = math.ceil(segundos / tramos)
    return next((i for i in _INTERVALOS_CURVA if i >= crudo), _INTERVALOS_CURVA[-1])


def _solapa(payload: dict, desde: datetime, hasta: datetime) -> bool:
    try:
        inicio = como_utc(datetime.fromisoformat(str(payload.get("desde"))))
        fin = como_utc(datetime.fromisoformat(str(payload.get("hasta"))))
    except ValueError:
        return False
    return inicio <= hasta and fin >= desde


def _alcance_degradacion_constancia(payload: dict) -> str | None:
    """D3: el límite frente a la degradación de versión que declaró la
    verificación citada. None si no lo hubo o si la constancia es anterior."""
    proteccion = payload.get("proteccion_degradacion")
    if proteccion == ProteccionDegradacion.LIMITADA:
        return ALCANCE_DEGRADACION_LIMITADA
    if proteccion == ProteccionDegradacion.CORTE_EXTERNO and payload.get("trazabilidad_v3_desde"):
        return ALCANCE_CORTE_V3.format(corte=payload["trazabilidad_v3_desde"])
    return None


async def ultima_verificacion(
    trazabilidad: ITrazabilidadRepository, device_id: str | None, desde: datetime, hasta: datetime
) -> dict | None:
    """HU-38 esc. 2: la verificación HU-37 más reciente cuyo periodo
    verificado se solapa con el del reporte (del dispositivo, si lo hay)."""
    desde, hasta = como_utc(desde), como_utc(hasta)
    offset = 0
    while True:
        eventos = await trazabilidad.listar(
            tipo_evento="VERIFICACION_INTEGRIDAD", device_id=device_id,
            limite=VERIFICACIONES_POR_PAGINA, offset=offset,
        )
        for evento in eventos:  # más reciente primero
            if not _solapa(evento.payload, desde, hasta):
                continue
            payload = evento.payload
            return {
                "realizada_en": como_utc(evento.timestamp).strftime("%Y-%m-%d %H:%M UTC"),
                "device_id": payload.get("device_id"),
                "desde": payload.get("desde"),
                "hasta": payload.get("hasta"),
                "resultado": payload.get("resultado") or ("integra" if payload.get("integra") else "corrupta"),
                "total_bloques_verificados": payload.get("total_bloques_verificados"),
                "hash_eslabon": evento.hash_actual,
                # D3: ausentes en las constancias anteriores (None).
                "proteccion_degradacion": payload.get("proteccion_degradacion"),
                "trazabilidad_v3_desde": payload.get("trazabilidad_v3_desde"),
                "alcance_degradacion": _alcance_degradacion_constancia(payload),
            }
        if len(eventos) < VERIFICACIONES_POR_PAGINA:
            return None
        offset += len(eventos)


def dispositivos_del_reporte(device_id: str | None, equipos: list[dict]) -> list[dict]:
    """Equipos sobre los que se calculan brechas y buffer: el pedido o el catálogo."""
    if device_id:
        return [next((e for e in equipos if e.get("id") == device_id), {"id": device_id})]
    return equipos


def tramo_util(equipo: dict, desde: datetime, hasta: datetime) -> datetime:
    """HU-43: tras la baja el nodo calla a propósito; ese silencio no es una
    brecha. El tramo útil del equipo termina en su baja."""
    baja = como_utc(equipo["dado_de_baja_en"]) if equipo.get("dado_de_baja_en") else None
    return min(hasta, baja) if baja else hasta


async def brechas_de_equipos(
    lecturas: ILecturaRepository,
    dispositivos: list[dict],
    desde: datetime,
    hasta: datetime,
    *,
    n_intervalos_sin_datos: int,
    ahora: datetime,
    episodios_por_equipo: dict[str, list] | None = None,
) -> list[dict]:
    """HU-31/HU-48/HU-38 esc. 3: TODAS las brechas de la serie de cada equipo
    (sin tope), el mismo cálculo que la curva de Historial. Un equipo sin
    ninguna lectura en el periodo es la brecha más larga."""
    desde, hasta = como_utc(desde), como_utc(hasta)
    brechas: list[dict] = []
    for d in dispositivos:
        hasta_equipo = tramo_util(d, desde, hasta)
        if hasta_equipo <= desde:
            continue
        umbral = umbral_sin_datos(d.get("intervalo_reporte_segundos"), n_intervalos_sin_datos)
        del_equipo, _ = await detectar_brechas(
            lecturas, d["id"], desde, hasta_equipo,
            umbral_segundos=umbral,
            resumen=await lecturas.resumir_periodo(d["id"], desde, hasta_equipo),
            ahora=ahora,
            registrado_en=como_utc(d["created_at"]) if d.get("created_at") else None,
            episodios=(episodios_por_equipo or {}).get(d["id"], []),
            max_brechas=None,
            sin_telemetria_es_brecha=True,
        )
        brechas.extend(
            {
                "device_id": d["id"],
                "desde": b.desde,
                "hasta": b.hasta,
                "causa": b.causa,
                "perdidas": b.perdidas,
                "abierta": b.abierta,
                "umbral_segundos": umbral,
            }
            for b in del_equipo
        )
    return sorted(brechas, key=lambda b: (b["desde"], b["device_id"]))


def _tiempo(desde: datetime, hasta: datetime, en_rango: float, fuera: float, equipos: int = 1) -> dict:
    total = max(0.0, (hasta - desde).total_seconds()) * equipos
    en_rango, fuera = min(en_rango, total), min(fuera, max(0.0, total - en_rango))
    return {
        "desde": desde,
        "hasta": hasta,
        "en_rango_segundos": round(en_rango, 3),
        "fuera_segundos": round(fuera, 3),
        "sin_datos_segundos": round(max(0.0, total - en_rango - fuera), 3),
    }


async def resumen_del_periodo(
    *,
    lecturas: ILecturaRepository,
    alertas: IAlertaRepository,
    trazabilidad: ITrazabilidadRepository,
    device_id: str | None,
    desde: datetime,
    hasta: datetime,
    equipos: list[dict],
    catalogo_disponible: bool,
    acciones: IAccionCorrectivaRepository | None = None,
    incidentes: IIncidenteRepository | None = None,
    estado_nodo: IEstadoNodoRepository | None = None,
    n_intervalos_sin_datos: int = N_INTERVALOS_SIN_DATOS,
    ahora: datetime | None = None,
) -> dict | None:
    """Resumen del periodo completo, o None si el repositorio de lecturas no
    ofrece los agregados (doble de pruebas): el llamador lo declara parcial."""
    desde, hasta = como_utc(desde), como_utc(hasta)
    ahora = ahora or datetime.now(tz=timezone.utc)
    agregados = await lecturas.estadisticas_periodo(device_id, desde, hasta, TEMP_MIN_RANGO, TEMP_MAX_RANGO)
    por_equipo = await lecturas.estadisticas_por_equipo(device_id, desde, hasta, TEMP_MIN_RANGO, TEMP_MAX_RANGO)
    if agregados is None or por_equipo is None:
        return None

    # Tiempo en rango por equipo con lecturas: cada lectura cubre hasta la
    # siguiente, como mucho el umbral de silencio de SIN_DATOS del equipo.
    catalogo = {e.get("id"): e for e in equipos}
    fin_periodo = min(hasta, ahora)
    tiempo_total = {"en_rango": 0.0, "fuera": 0.0, "segundos": 0.0}
    for fila in por_equipo:
        equipo = catalogo.get(fila["device_id"], {"id": fila["device_id"]})
        # El tiempo previo al alta no cuenta, salvo que el equipo ya midiera
        # antes de registrarse (auto-registro): manda la primera lectura.
        alta = como_utc(equipo["created_at"]) if equipo.get("created_at") else None
        if alta is not None and fila["primera_lectura_en"] is not None:
            alta = min(alta, fila["primera_lectura_en"])
        inicio = max(desde, alta) if alta and alta < fin_periodo else desde
        fin = tramo_util(equipo, desde, fin_periodo)
        umbral = umbral_sin_datos(equipo.get("intervalo_reporte_segundos"), n_intervalos_sin_datos)
        medido = await lecturas.tiempo_en_rango(fila["device_id"], desde, fin, TEMP_MIN_RANGO, TEMP_MAX_RANGO, umbral)
        medido = medido or {"en_rango_segundos": 0.0, "fuera_segundos": 0.0}
        fila["tiempo"] = _tiempo(inicio, max(inicio, fin), medido["en_rango_segundos"], medido["fuera_segundos"])
        tiempo_total["en_rango"] += fila["tiempo"]["en_rango_segundos"]
        tiempo_total["fuera"] += fila["tiempo"]["fuera_segundos"]
        tiempo_total["segundos"] += max(0.0, (fila["tiempo"]["hasta"] - fila["tiempo"]["desde"]).total_seconds())
    tiempo = {
        "desde": desde,
        "hasta": fin_periodo,
        "en_rango_segundos": round(tiempo_total["en_rango"], 3),
        "fuera_segundos": round(tiempo_total["fuera"], 3),
        "sin_datos_segundos": round(
            max(0.0, tiempo_total["segundos"] - tiempo_total["en_rango"] - tiempo_total["fuera"]), 3
        ),
    }

    intervalo = intervalo_curva(desde, hasta)
    puntos = await lecturas.serie_reporte(device_id, desde, hasta, intervalo) or []

    por_nivel = await alertas.contar_por_nivel(device_id, desde, hasta) or {}
    por_estado = await alertas.contar_por_estado(device_id, desde, hasta) or {}

    brechas = None
    if bool(device_id) or catalogo_disponible:
        episodios_por_equipo: dict[str, list] = {}
        dispositivos = dispositivos_del_reporte(device_id, equipos)
        if estado_nodo is not None:
            for d in dispositivos:
                episodios_por_equipo[d["id"]] = await estado_nodo.listar_episodios(
                    d["id"], limite=None, desde=desde, hasta=hasta
                )
        lista = await brechas_de_equipos(
            lecturas, dispositivos, desde, hasta,
            n_intervalos_sin_datos=n_intervalos_sin_datos, ahora=ahora, episodios_por_equipo=episodios_por_equipo,
        )
        brechas = {
            "total": len(lista),
            "segundos": round(sum((b["hasta"] - b["desde"]).total_seconds() for b in lista), 3),
            "abiertas": sum(1 for b in lista if b["abierta"]),
        }

    acciones_periodo = None
    if acciones is not None:
        pares = await acciones.listar_por_periodo_de_alertas(device_id, desde, hasta)
        acciones_periodo = None if pares is None else len(pares)

    incidentes_periodo = None
    if incidentes is not None:
        incidentes_periodo = len(await incidentes.listar_periodo(device_id, desde, hasta))

    con_temperatura = agregados["lecturas_con_temperatura"]
    bajo = agregados.get("lecturas_bajo_rango", 0)
    sobre = agregados.get("lecturas_sobre_rango", 0)
    return {
        "completo": True,
        "total_lecturas": agregados["total_lecturas"],
        "lecturas_con_temperatura": con_temperatura,
        "lecturas_en_rango": agregados["lecturas_en_rango"],
        "lecturas_fuera_rango": bajo + sobre,
        "lecturas_bajo_rango": bajo,
        "lecturas_sobre_rango": sobre,
        "lecturas_sin_hora": agregados.get("lecturas_sin_hora", 0),
        "porcentaje_en_rango": (
            round(agregados["lecturas_en_rango"] / con_temperatura * 100, 3) if con_temperatura else 0.0
        ),
        "temp_minima": agregados["temp_minima"],
        "temp_maxima": agregados["temp_maxima"],
        "temp_promedio": round(agregados["temp_promedio"], 3) if agregados["temp_promedio"] is not None else None,
        "por_nivel": agregados["por_nivel"],
        "total_alertas": sum(por_nivel.values()),
        "alertas_por_nivel": por_nivel,
        "alertas_por_estado": por_estado,
        "total_registros_trazabilidad": await trazabilidad.contar(device_id=device_id, desde=desde, hasta=hasta),
        "ultima_verificacion": await ultima_verificacion(trazabilidad, device_id, desde, hasta),
        "acciones_correctivas": acciones_periodo,
        "incidentes": incidentes_periodo,
        "brechas": brechas,
        "tiempo": tiempo,
        "por_equipo": por_equipo,
        "serie": {
            "desde": desde,
            "hasta": hasta,
            "intervalo_segundos": intervalo,
            "puntos": puntos,
        },
    }
