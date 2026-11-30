"""B8.2: la cadena de migraciones Alembic aplica limpia desde cero.

La suite crea el esquema con `Base.metadata.create_all`, que no ejecuta ni una
sola migración. Sin esta prueba, un modelo podía divergir de su migración y
nadie se enteraba hasta desplegar: los tests pasaban en verde contra un esquema
que en producción no existía."""

import pathlib
import tempfile

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from alembic import command

RAIZ = pathlib.Path(__file__).resolve().parents[2]

# Tablas que el sistema necesita para operar; si una migración deja de crearlas
# la prueba falla con el nombre exacto de la que falta.
TABLAS_ESPERADAS = {
    "devices",
    "roles",
    "users",
    "thermal_readings",
    "thermal_alerts",
    "corrective_actions",
    "traceability_records",
    "audit_logs",
    "report_exports",
    "firmware_releases",
    "firmware_deployments",
    "forensic_snapshots",
    "system_state",
    "checklist_bpa",
}


def _configuracion_alembic(url: str) -> Config:
    config = Config(str(RAIZ / "alembic.ini"))
    config.set_main_option("script_location", str(RAIZ / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    return config


@pytest.fixture
def base_temporal(monkeypatch):
    """SQLite en archivo, no en memoria: Alembic abre y cierra su propia
    conexión, y una base en memoria desaparecería entre migraciones.

    `alembic/env.py` reescribe `sqlalchemy.url` con `get_settings().database_url`,
    así que no basta con pasarla en la Config: hay que apuntar DATABASE_URL a
    esta base e invalidar la caché de settings, o las migraciones se aplicarían
    sobre la base en memoria del conftest y las tablas no se verían aquí."""
    from src.infrastructure.config import get_settings

    # ignore_cleanup_errors: en Windows SQLite puede retener el archivo unos
    # instantes tras cerrar el engine y el borrado del directorio fallaba como
    # ERROR de la prueba aunque las migraciones hubieran pasado.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as carpeta:
        ruta = pathlib.Path(carpeta) / "migraciones.db"
        # env.py construye un engine async, así que Alembic necesita aiosqlite;
        # el inspector de estas pruebas es síncrono y usa el driver por defecto.
        monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{ruta}")
        get_settings.cache_clear()
        try:
            yield f"sqlite:///{ruta}"
        finally:
            get_settings.cache_clear()


def test_upgrade_head_aplica_sin_errores(base_temporal):
    command.upgrade(_configuracion_alembic(base_temporal), "head")

    inspector = inspect(create_engine(base_temporal))
    existentes = set(inspector.get_table_names())
    faltantes = TABLAS_ESPERADAS - existentes
    assert not faltantes, f"la migración no creó: {sorted(faltantes)}"


def test_checklist_bpa_tiene_los_diez_items_y_la_unicidad_por_dia(base_temporal):
    command.upgrade(_configuracion_alembic(base_temporal), "head")
    inspector = inspect(create_engine(base_temporal))

    columnas = {c["name"] for c in inspector.get_columns("checklist_bpa")}
    items = {
        "temperatura",
        "termometro",
        "registros",
        "alertas_revisadas",
        "acciones_documentadas",
        "puerta",
        "limpieza",
        "exclusivo",
        "rotulado",
        "respaldo",
    }
    assert items <= columnas

    # Un checklist por usuario y día: sin esta restricción, el mismo día podría
    # acumular declaraciones contradictorias sin que nada lo impidiera.
    restricciones = inspector.get_unique_constraints("checklist_bpa")
    assert any(
        set(r["column_names"]) == {"usuario_id", "fecha"} for r in restricciones
    ), "falta UNIQUE(usuario_id, fecha)"


def test_devices_tiene_las_columnas_de_calibracion(base_temporal):
    command.upgrade(_configuracion_alembic(base_temporal), "head")
    inspector = inspect(create_engine(base_temporal))

    columnas = {c["name"] for c in inspector.get_columns("devices")}
    assert {
        "fecha_ultima_calibracion",
        "numero_certificado_calibracion",
        "fecha_proxima_calibracion",
        "observaciones_calibracion",
    } <= columnas


def test_indices_de_consulta_existen(base_temporal):
    """B-11: sin estos índices el historial degrada a scan secuencial conforme
    crece la serie temporal."""
    command.upgrade(_configuracion_alembic(base_temporal), "head")
    inspector = inspect(create_engine(base_temporal))

    for tabla, indice in (
        ("thermal_readings", "idx_thermal_readings_device_ts"),
        ("thermal_alerts", "idx_thermal_alerts_device_created"),
        ("traceability_records", "idx_traceability_records_created"),
        ("audit_logs", "idx_audit_logs_created"),
    ):
        nombres = {i["name"] for i in inspector.get_indexes(tabla)}
        assert indice in nombres, f"falta el índice {indice} en {tabla}"


def _esquema_completo(engine) -> dict[str, set[tuple[str, bool, str, str]]]:
    """Todas las tablas y sus columnas (nombre, nullable), para comparar el
    esquema entero sin atarse a los nombres de columna de la migración que
    sea la última hoy. Incluye `nullable` porque no toda migración agrega o
    quita columnas — algunas solo relajan/endurecen una restricción (p. ej.
    0012_hu04_mc38_ausente), y esa diferencia también debe sobrevivir un
    downgrade+upgrade."""
    inspector = inspect(engine)
    # El valor por defecto del servidor también es esquema: una migración que
    # solo lo cambia (0020, BE-014) debe poder deshacerse. Y el tipo: una que
    # solo lo amplía (0042, INTEGER → BIGINT) también.
    esquema = {
        tabla: {
            (c["name"], c["nullable"], str(c.get("default")), str(c["type"]))
            for c in inspector.get_columns(tabla)
        }
        for tabla in inspector.get_table_names()
    }
    # Migraciones que solo agregan triggers (0018, BE-007) también deben
    # sobrevivir un downgrade+upgrade.
    with engine.connect() as conexion:
        triggers = conexion.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'trigger'").all()
    esquema["__triggers__"] = {(nombre, False, "", "") for (nombre,) in triggers}
    return esquema


def test_downgrade_deshace_la_ultima_migracion(base_temporal):
    """Una migración sin downgrade correcto deja el despliegue sin salida si
    hay que revertir: downgrade(-1) seguido de upgrade(head) debe devolver
    EXACTAMENTE el mismo esquema que un upgrade(head) directo — sin importar
    cuál sea la última migración en cada momento (no se ata a sus nombres de
    columna, así no hay que reescribir esta prueba cada vez que se agrega
    una migración nueva)."""
    config = _configuracion_alembic(base_temporal)
    command.upgrade(config, "head")
    esquema_tras_upgrade_directo = _esquema_completo(create_engine(base_temporal))

    command.downgrade(config, "-1")
    esquema_tras_downgrade = _esquema_completo(create_engine(base_temporal))
    assert esquema_tras_downgrade != esquema_tras_upgrade_directo, (
        "el downgrade no cambió el esquema en absoluto — probablemente no está implementado"
    )

    command.upgrade(config, "head")
    esquema_tras_reupgrade = _esquema_completo(create_engine(base_temporal))
    assert esquema_tras_reupgrade == esquema_tras_upgrade_directo, (
        "downgrade(-1) + upgrade(head) no reproduce el esquema original"
    )


def test_0043_conserva_intervalos_y_aplica_el_nuevo_perfil_solo_al_dar_de_alta(base_temporal):
    config = _configuracion_alembic(base_temporal)
    engine = create_engine(base_temporal)
    command.upgrade(config, "0042_bigint_identidad")
    with engine.begin() as conexion:
        conexion.exec_driver_sql("INSERT INTO devices (id) VALUES ('ANTERIOR')")
        conexion.exec_driver_sql("INSERT INTO devices (id, intervalo_reporte_segundos) VALUES ('MANUAL', 60)")
    command.upgrade(config, "0043_intervalo_inicial_10s")
    with engine.begin() as conexion:
        conexion.exec_driver_sql("INSERT INTO devices (id) VALUES ('NUEVO')")
        intervalos = dict(conexion.exec_driver_sql(
            "SELECT id, intervalo_reporte_segundos FROM devices WHERE id IN ('ANTERIOR', 'MANUAL', 'NUEVO')"
        ).all())
    assert intervalos == {"ANTERIOR": 30, "MANUAL": 60, "NUEVO": 10}


def test_tablas_de_evidencia_son_de_solo_anexado(base_temporal):
    """BE-007: tras migrar, la base rechaza borrar o reescribir evidencia y
    sigue admitiendo las únicas modificaciones legítimas (marcas de
    aislamiento y reanclaje de hora)."""
    import sqlite3
    import uuid

    command.upgrade(_configuracion_alembic(base_temporal), "head")
    conexion = sqlite3.connect(base_temporal.removeprefix("sqlite:///"))
    fila = uuid.uuid4().hex
    conexion.execute(
        "INSERT INTO traceability_records (id, tipo_evento, payload, timestamp, previous_hash, hash_actual, "
        "chain_id, chain_seq, hash_version, created_at) VALUES (?, 'E', '{}', '2026-01-01', ?, ?, 'C', 1, 3, '2026-01-01')",
        (fila, "0" * 64, "a" * 64),
    )
    conexion.execute("UPDATE traceability_records SET is_corrupted = 1 WHERE id = ?", (fila,))
    for sentencia in (
        "UPDATE traceability_records SET payload = '{\"x\": 1}' WHERE id = ?",
        "DELETE FROM traceability_records WHERE id = ?",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conexion.execute(sentencia, (fila,))
    conexion.close()


def test_reloj_en_duda_se_fija_al_insertar_y_no_se_reescribe(base_temporal):
    """IOT-007/D8 (0045): la marca de hora en duda es parte de la evidencia de
    la lectura; el reanclaje (`timestamp_estimado`) sigue permitido."""
    import sqlite3
    import uuid

    command.upgrade(_configuracion_alembic(base_temporal), "head")
    conexion = sqlite3.connect(base_temporal.removeprefix("sqlite:///"))
    fila = uuid.uuid4().hex
    conexion.execute("INSERT INTO devices (id) VALUES ('D-0045')")
    conexion.execute(
        "INSERT INTO thermal_readings (id, device_id, timestamp, excursion_confirmada, origen, reloj_en_duda, "
        "created_at) VALUES (?, 'D-0045', '2026-01-01', 0, 'dispositivo', 1, '2026-01-01')",
        (fila,),
    )
    conexion.execute("UPDATE thermal_readings SET timestamp_estimado = '2026-01-01' WHERE id = ?", (fila,))
    with pytest.raises(sqlite3.IntegrityError):
        conexion.execute("UPDATE thermal_readings SET reloj_en_duda = 0 WHERE id = ?", (fila,))
    conexion.close()


def test_estados_de_sensor_se_fijan_al_insertar_y_no_se_reescriben(base_temporal):
    """HU-22 esc. 1 (0047): los estados de calidad por sensor son parte de la
    evidencia de la lectura; las filas anteriores quedan en NULL."""
    import sqlite3
    import uuid

    config = _configuracion_alembic(base_temporal)
    command.upgrade(config, "0046_reloj_en_duda")
    conexion = sqlite3.connect(base_temporal.removeprefix("sqlite:///"))
    antigua = uuid.uuid4().hex
    conexion.execute("INSERT INTO devices (id) VALUES ('D-0047')")
    conexion.execute(
        "INSERT INTO thermal_readings (id, device_id, timestamp, excursion_confirmada, origen, created_at) "
        "VALUES (?, 'D-0047', '2026-01-01', 0, 'dispositivo', '2026-01-01')",
        (antigua,),
    )
    conexion.commit()
    conexion.close()
    command.upgrade(config, "head")

    conexion = sqlite3.connect(base_temporal.removeprefix("sqlite:///"))
    estados = "estado_temperatura_interna, estado_temperatura_ambiental, estado_humedad_ambiental, mc38_status"
    fila = conexion.execute(f"SELECT {estados} FROM thermal_readings WHERE id = ?", (antigua,)).fetchone()
    assert fila == (None, None, None, None)
    nueva = uuid.uuid4().hex
    conexion.execute(
        f"INSERT INTO thermal_readings (id, device_id, timestamp, excursion_confirmada, origen, created_at, {estados}) "
        "VALUES (?, 'D-0047', '2026-01-02', 0, 'dispositivo', '2026-01-02', 'ok', 'sensor_error', 'sensor_error', 'ok')",
        (nueva,),
    )
    conexion.execute("UPDATE thermal_readings SET timestamp_estimado = '2026-01-02' WHERE id = ?", (nueva,))
    for columna in estados.split(", "):
        with pytest.raises(sqlite3.IntegrityError):
            conexion.execute(f"UPDATE thermal_readings SET {columna} = 'ok' WHERE id = ?", (nueva,))
    # HU-51 esc. 2: responsable de la instalación, NULL en los equipos existentes.
    assert conexion.execute("SELECT responsable_instalacion FROM devices WHERE id = 'D-0047'").fetchone() == (None,)
    conexion.close()
