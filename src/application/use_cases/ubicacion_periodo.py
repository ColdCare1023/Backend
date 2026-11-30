"""HU-51 esc. 4: ubicación e instalación de cada equipo VIGENTES DURANTE el
periodo de un reporte. La comparten el PDF y el JSON de /api/reportes/bpa para
que ambos declaren lo mismo con las mismas claves."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from uuid import UUID

from src.domain.repositories.i_device_repository import IDeviceRepository

# Campos de la instalación cuyo cambio posterior al periodo se declara.
CAMPOS_INSTALACION = ("ubicacion", "fecha_instalacion", "observaciones_instalacion")


def _como_utc(valor: datetime) -> datetime:
    return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)


def _valor_en(campo: str, actual: object, historial: list[dict], instante: datetime) -> object:
    """HU-51 esc. 4: valor de `campo` vigente en `instante`, reconstruido del
    historial de configuración: si hubo cambios posteriores, el valor anterior
    del primero de ellos; si no, el valor actual."""
    posteriores = [h for h in historial if h["campo"] == campo and _como_utc(h["created_at"]) > instante]
    if not posteriores:
        return actual
    return min(posteriores, key=lambda h: _como_utc(h["created_at"]))["valor_anterior"]


def _texto(valor: object) -> str | None:
    if valor is None:
        return None
    return valor.isoformat() if hasattr(valor, "isoformat") else str(valor)


async def equipos_del_periodo(
    device_repository: IDeviceRepository,
    nombre_de_usuario: Callable[[UUID], Awaitable[str | None]] | None,
    device_id: str | None,
    desde: datetime,
    hasta: datetime,
) -> list[dict]:
    """HU-51 esc. 4: ubicación e instalación VIGENTES DURANTE el periodo,
    reconstruidas del historial de configuración (no la ficha actual, que
    pudo cambiar después), los cambios dentro del periodo y la referencia
    al historial completo.

    Solo se atribuye ubicación al tramo en que el equipo existe (desde su
    alta, `created_at`, hasta su baja, `dado_de_baja_en`, HU-43): lo anterior
    se declara sin registro en `sin_registro_hasta` (el alta, o None si el
    equipo ya existía al inicio) y lo posterior en `sin_registro_desde` (la
    baja, o None si seguía en servicio al cierre)."""
    if device_id:
        uno = await device_repository.obtener(device_id)
        dispositivos = [uno] if uno else []
    else:
        dispositivos = await device_repository.listar()
    desde, hasta = _como_utc(desde), _como_utc(hasta)
    equipos = []
    for d in dispositivos:
        alta = _como_utc(d["created_at"]) if d.get("created_at") else None
        sin_registro_hasta = alta if alta is not None and alta > desde else None
        baja = _como_utc(d["dado_de_baja_en"]) if d.get("dado_de_baja_en") else None
        sin_registro_desde = baja if baja is not None and baja < hasta else None
        existia = (alta is None or alta <= hasta) and (baja is None or baja > desde)
        # Fin del tramo en servicio dentro del periodo.
        fin = sin_registro_desde or hasta
        historial = await device_repository.listar_historial_configuracion(d["id"])
        cambios = [
            h for h in historial
            if h["campo"] == "ubicacion" and desde <= _como_utc(h["created_at"]) <= hasta
        ]
        posteriores = [
            h for h in historial if h["campo"] in CAMPOS_INSTALACION and _como_utc(h["created_at"]) > hasta
        ]
        if posteriores:
            # Quien instaló lo vigente al cierre: autor del último cambio de
            # instalación hasta esa fecha (la ficha guarda solo el último).
            previos = [
                h for h in historial if h["campo"] in CAMPOS_INSTALACION and _como_utc(h["created_at"]) <= hasta
            ]
            instalador = max(previos, key=lambda h: _como_utc(h["created_at"]))["actor_id"] if previos else None
        else:
            instalador = d.get("instalado_por")
        if not existia:  # alta posterior o baja anterior al periodo: nada que atribuirle
            instalador = None
        nombre_instalador = await nombre_de_usuario(instalador) if instalador and nombre_de_usuario else None
        equipos.append(
            {
                **d,
                "ubicacion_periodo": (
                    _valor_en("ubicacion", d.get("ubicacion"), historial, fin) if existia else None
                ),
                # Si el alta cae dentro del periodo, la vigente desde el alta.
                "ubicacion_inicio_periodo": (
                    _valor_en("ubicacion", d.get("ubicacion"), historial, sin_registro_hasta or desde)
                    if existia
                    else None
                ),
                "fecha_instalacion_periodo": (
                    _valor_en("fecha_instalacion", _texto(d.get("fecha_instalacion")), historial, fin)
                    if existia
                    else None
                ),
                "observaciones_instalacion_periodo": (
                    _valor_en("observaciones_instalacion", d.get("observaciones_instalacion"), historial, fin)
                    if existia
                    else None
                ),
                "instalado_por_periodo": str(instalador) if instalador else None,
                "instalado_por_nombre": nombre_instalador,
                "cambios_ubicacion": cambios,
                "cambios_historial_total": len(historial),
                "cambios_posteriores_al_periodo": len(posteriores),
                "sin_registro_hasta": sin_registro_hasta,
                "sin_registro_desde": sin_registro_desde,
                # Solo para el PDF (el JSON lo deduce comparando con fecha_hasta).
                "sin_registro_todo_el_periodo": not existia,
            }
        )
    return equipos
