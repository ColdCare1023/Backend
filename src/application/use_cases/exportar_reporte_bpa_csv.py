"""HU-38 / RF-13: CSV COMPLETO del reporte BPA, transmitido fila a fila.

A 10 s de cadencia un mes son ~268.000 lecturas. El CSV se arma en el backend
recorriendo el periodo con un cursor del servidor (lotes de 1.000 filas): la
memoria no crece con el periodo y el archivo no se recorta. Mismas columnas
que el CSV que antes armaba el navegador con el listado recortado del JSON:
lecturas y, tras una línea vacía, las alertas del periodo con su hora de
captura y de registro."""

import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.domain.entities.lectura_termica import LecturaTermica
from src.domain.repositories.i_alerta_repository import IAlertaRepository
from src.domain.repositories.i_lectura_repository import ILecturaRepository

IDIOMAS = ("es", "en")

_TEXTOS = {
    "es": {
        "fecha": "Fecha y hora",
        "equipo": "Equipo",
        "interna": "Temp. interna (°C)",
        "ambiente": "Temp. ambiente (°C)",
        "humedad": "Humedad (%)",
        "puerta": "Puerta",
        "riesgo": "Riesgo",
        "origen": "Origen",
        "ubicacion": "Ubicación del sensor en el periodo",
        "abierta": "Abierta",
        "cerrada": "Cerrada",
        "sin_sensor": "No disponible",
        "manual": "Manual",
        "nodo": "Nodo",
        "alertas": "Alertas del periodo",
        "captura": "Hora de captura",
        "registro": "Hora de registro",
        "nivel": "Nivel de riesgo",
        "estado": "Estado",
        "riesgos": {
            "normal": "Normal",
            "riesgo_preventivo": "A punto de salir del rango",
            "excursion_critica": "Fuera de rango",
        },
        "estados": {"pendiente": "Pendiente", "reconocida": "Reconocida", "atendida": "Atendida"},
    },
    "en": {
        "fecha": "Date & time",
        "equipo": "Device",
        "interna": "Internal temp. (°C)",
        "ambiente": "Room temp. (°C)",
        "humedad": "Humidity (%)",
        "puerta": "Door",
        "riesgo": "Risk",
        "origen": "Source",
        "ubicacion": "Sensor location in the period",
        "abierta": "Open",
        "cerrada": "Closed",
        "sin_sensor": "Unavailable",
        "manual": "Manual",
        "nodo": "Node",
        "alertas": "Alerts in the period",
        "captura": "Capture time",
        "registro": "Recorded time",
        "nivel": "Risk level",
        "estado": "Status",
        "riesgos": {
            "normal": "Normal",
            "riesgo_preventivo": "About to leave the range",
            "excursion_critica": "Out of range",
        },
        "estados": {"pendiente": "Pending", "reconocida": "Acknowledged", "atendida": "Resolved"},
    },
}

# FE-010 (CWE-1236): mismo criterio que `textoCsv` del frontend.
_INICIO_FORMULA = re.compile(r"^[\t\r\n]|^\s*[=+\-@＝＋－＠]")
_REQUIERE_COMILLAS = re.compile(r'[";\r\n]')


def texto_csv(valor: object) -> str:
    texto = "" if valor is None else str(valor)
    if _INICIO_FORMULA.search(texto):
        texto = f"'{texto}"
    return f'"{texto.replace(chr(34), chr(34) * 2)}"' if _REQUIERE_COMILLAS.search(texto) else texto


def numero_csv(valor: float | None, decimales: int) -> str:
    return "" if valor is None else f"{valor:.{decimales}f}"


def zona_horaria(nombre: str | None) -> ZoneInfo | timezone:
    """Zona IANA pedida por el navegador (p. ej. America/Lima); UTC si no es válida."""
    if not nombre:
        return timezone.utc
    try:
        return ZoneInfo(nombre)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _hora(valor: datetime | None, zona) -> str:
    if valor is None:
        return ""
    valor = valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(zona).strftime("%Y-%m-%d %H:%M:%S")


def _como_utc(valor: datetime) -> datetime:
    return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)


def ubicacion_en(equipo: dict | None, instante: datetime) -> str:
    """HU-51 esc. 4: punto de medición vigente en `instante` según los
    cambios de ubicación del periodo (mismo criterio que la vista)."""
    if not equipo:
        return ""
    cambios = sorted(
        (c for c in equipo.get("cambios_ubicacion") or [] if c.get("created_at")),
        key=lambda c: _como_utc(c["created_at"]),
    )
    if not cambios:
        return equipo.get("ubicacion_periodo") or equipo.get("ubicacion_inicio_periodo") or ""
    vigente = equipo.get("ubicacion_inicio_periodo") or cambios[0].get("valor_anterior") or ""
    for cambio in cambios:
        if _como_utc(cambio["created_at"]) > _como_utc(instante):
            break
        vigente = cambio.get("valor_nuevo") or ""
    return vigente


def _fila_lectura(lectura: LecturaTermica, t: dict, zona, equipos: dict[str, dict] | None) -> str:
    if lectura.apertura_refrigerador is None:
        puerta = t["sin_sensor"]
    else:
        puerta = t["abierta"] if lectura.apertura_refrigerador else t["cerrada"]
    # HU-34: el veredicto es el riesgo efectivo, no la clase cruda del modelo.
    riesgo = lectura.riesgo_efectivo.value if lectura.riesgo_efectivo is not None else ""
    instante = lectura.timestamp_estimado or lectura.timestamp
    celdas = [
        texto_csv(_hora(instante, zona)),
        texto_csv(lectura.device_id),
        numero_csv(lectura.temperatura_interna, 1),
        numero_csv(lectura.temperatura_ambiental, 1),
        numero_csv(lectura.humedad_ambiental, 0),
        texto_csv(puerta),
        texto_csv(t["riesgos"].get(riesgo, riesgo)),
        texto_csv(t["manual"] if lectura.origen == "manual" else t["nodo"]),
    ]
    if equipos is not None:
        celdas.append(texto_csv(ubicacion_en(equipos.get(lectura.device_id), instante)))
    return ";".join(celdas)


async def lineas_csv(
    lecturas: ILecturaRepository,
    alertas: IAlertaRepository,
    *,
    device_id: str | None,
    desde: datetime,
    hasta: datetime,
    equipos: list[dict],
    idioma: str = "es",
    zona: str | None = None,
) -> AsyncIterator[str]:
    """Líneas del CSV (con BOM y separador `;` para Excel en español),
    terminadas en CRLF. Las lecturas se leen por lotes con un cursor."""
    t = _TEXTOS.get(idioma, _TEXTOS["es"])
    tz = zona_horaria(zona)
    por_equipo = {e["id"]: e for e in equipos if e.get("id")} or None
    cabecera = [t["fecha"], t["equipo"], t["interna"], t["ambiente"], t["humedad"], t["puerta"], t["riesgo"],
                t["origen"]]
    if por_equipo is not None:
        cabecera.append(t["ubicacion"])
    yield "﻿" + ";".join(texto_csv(c) for c in cabecera) + "\r\n"

    lote: list[str] = []
    async for lectura in lecturas.iterar_periodo(device_id, desde, hasta):
        lote.append(_fila_lectura(lectura, t, tz, por_equipo))
        if len(lote) >= 500:
            yield "\r\n".join(lote) + "\r\n"
            lote = []
    if lote:
        yield "\r\n".join(lote) + "\r\n"

    # HU-38 esc. 3: TODAS las alertas del periodo (son episodios, no lecturas).
    del_periodo = await alertas.listar_del_periodo(device_id=device_id, desde=desde, hasta=hasta, limite=None)
    if not del_periodo:
        return
    minimo = datetime.min.replace(tzinfo=timezone.utc)
    del_periodo.sort(key=lambda a: _como_utc(a.capturada_en or a.created_at or minimo))
    filas = [
        "",
        texto_csv(t["alertas"]),
        ";".join(texto_csv(c) for c in (t["captura"], t["registro"], t["equipo"], t["nivel"], t["estado"])),
    ]
    for a in del_periodo:
        nivel = a.nivel_riesgo.value if a.nivel_riesgo is not None else ""
        estado = a.estado.value if hasattr(a.estado, "value") else str(a.estado or "")
        filas.append(";".join([
            texto_csv(_hora(a.capturada_en, tz)),
            texto_csv(_hora(a.created_at, tz)),
            texto_csv(a.device_id),
            texto_csv(t["riesgos"].get(nivel, nivel)),
            texto_csv(t["estados"].get(estado, estado)),
        ]))
    yield "\r\n".join(filas) + "\r\n"
