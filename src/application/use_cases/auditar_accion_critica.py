from datetime import datetime, timezone
from ipaddress import ip_address
from uuid import UUID

from src.application.use_cases.registrar_hash_encadenado import RegistrarHashEncadenadoUseCase
from src.domain.repositories.i_audit_log_repository import IAuditLogRepository
from src.domain.repositories.i_trazabilidad_repository import ITrazabilidadRepository
from src.domain.value_objects.resultado_auditoria import ResultadoAuditoria, resultado_de_accion


def ip_canonica(ip: str | None) -> str | None:
    """HU-50 esc. 3: la IP de origen se registra en forma canónica (IPv6 en
    minúsculas y comprimida, sin espacios), la misma que usa el filtro exacto de
    GET /api/auditoria. Detrás del proxy llega de X-Forwarded-For tal como la
    escribió el cliente o el proxy. Lo que no es una IP se conserva igual."""
    if ip is None:
        return None
    try:
        return str(ip_address(ip.strip()))
    except ValueError:
        return ip


class AuditarAccionCriticaUseCase:
    """RF-16: registra en audit_logs toda acción crítica ejecutada por un usuario autenticado.

    HU-42: audit_logs es la vista operativa de solo lectura, pero cada entrada
    se encadena TAMBIÉN a la misma cadena SHA-256 global (traceability_records)
    que usan las lecturas y alertas — no una cadena paralela sin justificación
    (Observación 7 del backlog de 51 HU). Si `trazabilidad_repository` no se
    provee, la entrada se registra igual en audit_logs pero sin encadenar
    (compatibilidad hacia atrás para pruebas que solo verifican audit_logs).
    """

    def __init__(
        self,
        audit_log_repository: IAuditLogRepository,
        trazabilidad_repository: ITrazabilidadRepository | None = None,
    ) -> None:
        self._audit_log_repository = audit_log_repository
        self._registrar_hash = (
            RegistrarHashEncadenadoUseCase(trazabilidad_repository)
            if trazabilidad_repository is not None
            else None
        )

    async def execute(
        self,
        usuario_id: UUID | None,
        accion: str,
        recurso: str,
        detalle: dict | None = None,
        ip_origen: str | None = None,
        device_id: str | None = None,
        resultado: ResultadoAuditoria | str | None = None,
    ) -> None:
        """device_id (HU-25): cuando la acción auditada concierne a una
        unidad monitoreada concreta (alerta, instalación, responsable de un
        dispositivo), el eslabón de trazabilidad se encadena en la cadena de
        ESE dispositivo en vez de en la cadena de sistema — es lo que permite
        reconstruir el ciclo completo de una alerta por chain_id (HU-28).

        resultado (HU-42 esc. 1): exitoso, fallido, denegado o bloqueado; si se
        omite, se deriva de la acción. Va también dentro del payload
        encadenado, junto con el actor, para que ambos queden bajo el hash."""
        resultado_final = ResultadoAuditoria(resultado or resultado_de_accion(accion))
        # La fila y el eslabón encadenado guardan la misma IP canónica.
        ip_origen = ip_canonica(ip_origen)
        await self._audit_log_repository.registrar(
            usuario_id=usuario_id,
            accion=accion,
            recurso=recurso,
            detalle=detalle or {},
            ip_origen=ip_origen,
            resultado=resultado_final.value,
        )
        if self._registrar_hash is not None:
            await self._registrar_hash.execute(
                tipo_evento="AUDIT_LOG",
                payload={
                    "accion": accion,
                    "recurso": recurso,
                    "detalle": detalle or {},
                    "ip_origen": ip_origen,
                    "resultado": resultado_final.value,
                    "usuario_id": str(usuario_id) if usuario_id else None,
                },
                usuario_id=usuario_id,
                device_id=device_id,
                timestamp=datetime.now(tz=timezone.utc),
            )
