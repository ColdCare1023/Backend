"""IOT-007: anomalías del reloj del nodo (SNTP no autenticado).

El nodo ya rechaza saltos de hora dentro de un arranque, pero la primera
sincronización de cada arranque no tiene referencia local. El backend sí:

- `received_at`: una lectura no puede haberse capturado DESPUÉS de recibirse.
  Un `captured_at` por delante más allá de la tolerancia delata un reloj
  adelantado (respuesta SNTP manipulada o error).
- Las lecturas sincronizadas previas del MISMO arranque: la relación
  época↔uptime solo cambia por la deriva del oscilador. Un salto mayor que la
  tolerancia delata una hora movida a mitad de arranque.

  D8: la referencia no es una sola lectura (la de `seq_no` inmediatamente
  anterior), sino las `VENTANA_REFERENCIA` sincronizadas anteriores del
  arranque. Si una de ellas trae una hora fuera de la base (la lectura
  «tardía» del banco, escenario e), las siguientes lecturas correctas siguen
  cuadrando con las demás y no se auditan como salto. Hay salto solo si la
  base no coincide con NINGUNA de la ventana: una hora movida y que se queda
  movida se audita una vez (en la transición), igual que antes. El drenaje del
  buffer LittleFS conserva `captured_at` y `uptime_s` de la captura, así que
  la base no cambia y tampoco se audita.

Las anomalías se auditan; la lectura se conserva (la temperatura no está en
duda, su hora sí) y queda señalada para revisión.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from src.domain.entities.lectura_termica import LecturaTermica

TOLERANCIA_RELOJ = timedelta(seconds=120)
CALIDAD_SINCRONIZADA = "synced"
# Lecturas sincronizadas previas del arranque contra las que se contrasta la
# base. Con 3, hasta dos lecturas seguidas fuera de la base no contaminan la
# referencia de las siguientes.
VENTANA_REFERENCIA = 3


@dataclass(frozen=True, slots=True)
class AnomaliaReloj:
    accion: str
    detalle: dict = field(default_factory=dict)


def _utc(valor: datetime) -> datetime:
    return valor if valor.tzinfo is not None else valor.replace(tzinfo=timezone.utc)


def _base(lectura: LecturaTermica) -> datetime:
    return _utc(lectura.timestamp) - timedelta(milliseconds=lectura.uptime_ms or 0)


def _sincronizada(lectura: LecturaTermica | None) -> bool:
    return (
        lectura is not None
        and lectura.time_quality == CALIDAD_SINCRONIZADA
        and lectura.uptime_ms is not None
        and lectura.boot_id is not None
    )


def anomalias_de_reloj(lectura: LecturaTermica, previas: Sequence[LecturaTermica]) -> list[AnomaliaReloj]:
    """`previas`: sincronizadas anteriores del arranque, de la más cercana
    (mayor `seq_no` menor que el de `lectura`) a la más lejana."""
    if not _sincronizada(lectura):
        return []
    identidad = {"device_id": lectura.device_id, "boot_id": lectura.boot_id, "seq_no": lectura.seq_no}
    anomalias: list[AnomaliaReloj] = []

    if lectura.received_at is not None:
        adelanto = _utc(lectura.timestamp) - _utc(lectura.received_at)
        if adelanto > TOLERANCIA_RELOJ:
            anomalias.append(
                AnomaliaReloj("RELOJ_NODO_ADELANTADO", {**identidad, "adelanto_s": int(adelanto.total_seconds())})
            )

    # Solo cuenta la secuencia del MISMO arranque: otro boot_id tiene otro
    # instante 0 y su uptime no es comparable.
    referencia = [
        p for p in previas
        if _sincronizada(p) and p.boot_id == lectura.boot_id and p.seq_no is not None
        and lectura.seq_no is not None and p.seq_no < lectura.seq_no
    ][:VENTANA_REFERENCIA]
    if referencia:
        saltos = [_base(lectura) - _base(p) for p in referencia]
        if all(abs(salto) > TOLERANCIA_RELOJ for salto in saltos):
            anomalias.append(
                AnomaliaReloj(
                    "SALTO_RELOJ_NODO",
                    {
                        **identidad,
                        # Mismos campos que antes (la más cercana) para no
                        # romper a quien lea la auditoría.
                        "seq_no_previa": referencia[0].seq_no,
                        "salto_s": int(saltos[0].total_seconds()),
                        "seq_nos_referencia": [p.seq_no for p in referencia],
                    },
                )
            )
    return anomalias
