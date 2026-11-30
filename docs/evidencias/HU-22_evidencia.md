# Evidencia — HU-22: Persistencia del histórico

Entorno: `infra-local/` (PostgreSQL 16, EMQX 5.8.6 con TLS 8883 y CA propia, backend FastAPI en Docker), nodo ESP32 DevKitC real con firmware ColdCare1023/IoT `develop` (v1.2.0) salvo donde se indique, frontend ColdCare1023/Frontend `main`. Fechas: 2–3 de octubre de 2026.

> Reemplaza la evidencia anterior de esta HU, que se apoyaba en pruebas sobre módulos simulados (cliente MQTT sin conexión real, broker y navegador falsos en Python) y no ejercitaba el sistema real.
## Defectos corregidos (solo aparecían en PostgreSQL; las pruebas usaban SQLite)
1. Varias revisiones de Alembic tienen ids de más de 32 caracteres y `alembic_version.version_num` es
   `VARCHAR(32)`: `value too long` al migrar.
2. La migración 0008 comparaba un booleano con un entero (`revisada = 1`): `operator does not exist`.

## Resultados en vivo (PostgreSQL 16.14)
| Tarea | Resultado |
|---|---|
| [BE] Persistencia en PostgreSQL real | ✅ Migraciones aplicadas desde cero; lecturas del ESP32 persistidas |
| [BE] Idempotencia | ✅ Misma lectura 3 veces → 3 acuses, 1 fila |
| [QA] Solo persiste lo validado | ✅ Humedad 150 % → `rejected`, 0 filas |

## `boot_id` y `seq_no` como BIGINT (migración 0042)

El contrato v1.0 admite `boot_id` y `seq_no` hasta UINT32 (4 294 967 295),
pero en `thermal_readings` eran `INTEGER` de PostgreSQL (máximo
2 147 483 647). Una lectura con un valor entre ambos pasaba la validación y
fallaba ya en la consulta de idempotencia (`$2::INTEGER` fuera de rango): sin
COMMIT no había acuse y el nodo la reintentaba para siempre con su cola FIFO
bloqueada (esc. 3). La migración `0042_bigint_identidad` las pasa a `BIGINT`,
como ya lo eran `devices.conectividad_boot_id`, `estado_nodo_dispositivo.boot_id`
y los `*_boot_id`/`*_seq_no` de `episodios_buffer_saturado`. Es reversible: el
downgrade vuelve a `INTEGER` y se niega si alguna lectura ya no cabe.

Pruebas (PostgreSQL real): `tests/integration/test_hu22_identidad_bigint_postgres.py`.

## Estados de calidad por sensor (esc. 1, migración 0047)

Antes los estados se validaban y se descartaban: solo quedaban `*_fault` y
`sensor_fault` en `payload`. La migración `0047_estados_sensor_responsable`
añade cuatro columnas nulas a `thermal_readings`; la ingesta MQTT las rellena
y `GET /api/lecturas` las expone como campos aditivos. Las lecturas anteriores
a la 0047, y las del firmware que no declara estados, quedan en NULL: no se
infieren. La carga REST es manual y no recibe estados de sensor.

### Equivalencia contrato v1.0 → columnas

| Contrato v1.0 (firmware) | Columna / campo de la API | Regla |
|---|---|---|
| `ds18b20_status` = `OK` | `estado_temperatura_interna` = `ok` | Directa. |
| `ds18b20_status` = `SENSOR_FAULT` | `estado_temperatura_interna` = `sensor_error` | El motivo (`ds18b20_fault`: `no_response`, `crc_error`, …) sigue en `payload`. |
| `sht31_status` + `temp_sht31` | `estado_temperatura_ambiental` | **Derivado del valor, no copiado**: `ok` si `temp_sht31` no es null; si no, `sensor_error`. |
| `sht31_status` + `humedad_sht31` | `estado_humedad_ambiental` | Igual, por magnitud: `ok` si `humedad_sht31` no es null; si no, `sensor_error`. |
| `mc38_status` = `installed` | `mc38_status` = `ok` | **El valor cambia**: la API expone `ok`, no `installed`. |
| `mc38_status` = `not_installed` | `mc38_status` = `not_installed` | Directa (la puerta queda null). |

`sht31_status` no se guarda tal cual. Es un único estado para dos magnitudes,
y la validación v1 ya exige que cuadre con los valores (`OK` ⇔ ambos no
null). El estado se guarda por magnitud porque el SHT31 puede devolver una
de las dos y la otra sigue siendo una medición válida. El valor
`fuera_de_rango` solo llega por el contrato interno (`estado_*` declarados
en `LecturaPayload`); el v1.0 no lo emite.

### Contrato interno (`LecturaPayload`)

`estado_temperatura_interna`, `estado_temperatura_ambiental` y
`estado_humedad_ambiental` (`ok` | `sensor_error` | `fuera_de_rango`) y
`mc38_status` (`ok` | `not_installed`) se guardan tal como llegan; si faltan,
NULL.

### Reenvío con otro estado (esc. 4)

Un reenvío con el mismo `boot_id`+`seq_no` y otro estado de sensor es un
conflicto (`LECTURA_CONFLICTO`), no un duplicado. Solo cuenta cuando ambos
lados declaran el estado: si el firmware anterior no lo envía, no hay
conflicto con el nuevo.

### Integridad (HU-37 esc. 2)

Los eslabones `LECTURA_TERMICA` nuevos encadenan los cuatro estados, y la
verificación por dispositivo y periodo los contrasta con la fila.

Pruebas: `tests/integration/test_hu22_estados_sensor.py`,
`tests/integration/test_hu37_campos_mostrados.py`,
`tests/integration/test_migraciones.py`.
