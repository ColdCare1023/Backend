# HU-55 — Despliegue del backend en Railway

Sin este despliegue ninguna HU cumple la Definición de Hecho (Charter, TI
§1.5.4, OE2.I1 §2.2). El repositorio deja lista la configuración; el
despliegue y la evidencia se hacen en la cuenta de Railway del equipo.

## Configuración que ya fija el repositorio

| Requisito | Dónde |
|---|---|
| Imagen con Python 3.12 y `postgresql-client` | `infra-local/backend/Dockerfile` |
| `alembic upgrade head` antes de arrancar | el panel (*Pre-deploy Command*), copiado en `railway.json` → `preDeployCommand` |
| 1 réplica, healthcheck `/health` | el panel (*Replicas*, *Healthcheck Path*), copiado en `railway.json` |
| 1 worker, `$PORT`, cabeceras del proxy (`--proxy-headers`, `--forwarded-allow-ips`) | `scripts/arrancar_api.py`, al que apuntan el `CMD` del Dockerfile, `railway.json`, `railpack.json` y el `Procfile` |
| Sin suspensión por inactividad | el panel (*Serverless* desactivado), copiado en `railway.json` → `sleepApplication: false` |
| `DATABASE_URL` `postgres://` → `postgresql+asyncpg://` | `Settings._normalizar_database_url` |

## Configuración del panel (lo que corre en producción)

Producción construye con el **Dockerfile** `infra-local/backend/Dockerfile` y
corre `alembic upgrade head` como *pre-deploy*. Es lo que muestra el panel del
servicio Backend (observación de solo lectura del 29–30/11/2026, despliegue
`83db6b34` = `87e8245`; `_verificacion_2026-11-29/produccion/OBSERVACION_PRODUCCION.md`)
y lo mismo que fija `railway.json`:

| Panel (*Settings*) | Valor |
|---|---|
| Build → Builder | Dockerfile |
| Build → Dockerfile Path | `infra-local/backend/Dockerfile` |
| Deploy → Pre-deploy Command | `alembic upgrade head` |
| Deploy → Custom Start Command | `python -m scripts.arrancar_api` |
| Deploy → Healthcheck Path / Timeout | `/health` / 120 s |
| Deploy → Serverless | desactivado |
| Deploy → Restart Policy | On Failure, 5 reintentos |
| Deploy → Wait for CI | activado |
| Scale → Replicas | 1 |

`tests/unit/test_hu55_documentacion_despliegue.py` falla si esta tabla y
`railway.json` dejan de coincidir.

Historia: hasta el 15/11/2026 el panel decía Railpack, pero Railway aplicaba el
`railway.json` de la raíz (el log de build mostraba `load build definition from
infra-local/backend/Dockerfile`). El 15/11 se cargaron en el panel los valores
de `railway.json`, y el panel observado el 29–30/11 ya los muestra.

**Fin de config-as-code.** El panel avisa que Railway deja de leer
config-as-code («Config as Code is deprecated»); esta guía toma como fecha el
**2026-12-01**. Desde entonces:

- La fuente de verdad es el **panel**. Un cambio de despliegue se hace en el
  panel y se aplica con *Deploy Changes*, que redespliega el servicio.
- `railway.json` se conserva en el repositorio como copia versionada de esa
  configuración, porque Railway ya no la aplica. Quien cambie el panel actualiza
  también `railway.json` y la tabla de arriba. La prueba citada exige que ambos
  coincidan, pero no puede leer el panel: hay que revisarlo a mano.
- Si el panel volviera a Railpack, el servicio solo recibiría el `startCommand`
  (de `RAILPACK_START_CMD`, `railpack.json` o el `Procfile`, que llevan el
  mismo comando) y perdería el resto. Railpack tampoco instala
  `postgresql-client`, que hace falta para `pg_dump` (HU-29).

`/health/detalle` → `arranque` muestra con qué comando arrancó el proceso:
`{"lanzador": "scripts.arrancar_api", "workers": 1}`, o `null` si fue otro.
El cron de respaldo (`respaldo-postgres`) se despliega desde su rama
`deploy/respaldo-postgres`, cuyo `railway.json` repite su configuración. Su
panel ya tiene Builder Dockerfile con `Dockerfile.respaldo`, `0 7 * * *` y
restart Never (evidencia HU-29 del 15/11:
`docs/evidencias/HU-29/2026-11-15_cron_simulacro_y_fallo.md`), así que el fin de
config-as-code no le cambia esos valores. La observación del 29–30/11 (P4) lo
marca como riesgo: antes del 2026-12-01 conviene comprobar esos valores en el
panel del cron, como indica `RESPALDO_RAILWAY.md` («Corte del 2026-12-01»).

## Variables de producción recomendadas (pendientes, sin aplicar)

Estas variables no se aplicaron en producción: son recomendaciones. Definirlas
es un cambio de producción y necesita la autorización del equipo. La
observación del 29/11 leyó solo los nombres de las variables, no sus valores.

| Variable | Valor recomendado | Situación observada | Por qué |
|---|---|---|---|
| `FORWARDED_ALLOW_IPS` | `100.64.0.0/10` | **No existe** en el servicio. Los logs muestran la IP de cliente `100.64.0.x`, de la red del proxy de Railway | Sin ella, el backend ve la IP del proxy: la cuota de login por IP (HU-39) la comparten todos y la bitácora (HU-42/HU-50) no permite correlacionar por IP. `/health/detalle` → `proxy` debe pasar a `https` y a la IP pública del navegador (ver «Proxy») |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | `30` | No figura entre los nombres citados en la observación; hay que confirmarlo en *Variables* (o en *Settings → Deploy → Draining seconds*) | Railway da 0 s por defecto entre SIGTERM y SIGKILL. Con 30 s el apagado ordenado (README, «Apagado ordenado») cierra MQTT, los correos y el candado de instancia antes del SIGKILL |
| `TRAZABILIDAD_V3_DESDE` | Fecha-hora ISO 8601 con zona horaria (p. ej. `2026-12-01T00:00:00-05:00`). La fecha es una decisión de producto pendiente (`docs/operacion/HASH_CANONICO.md`, «Degradación de versión») | No figura entre los nombres citados en la observación; la fecha de producción está pendiente | Corte D3 contra la degradación a v1/v2: desde esa hora todo eslabón de trazabilidad debe ser v3. Sin ella, la verificación informa `proteccion_degradacion = limitada`. Exige `TRAZABILIDAD_HMAC_KEY` (sin ella, o sin zona horaria, el arranque falla) |

Después de cambiar una variable, Railway redespliega. Compruebe `/health/detalle`
(`proxy`, `status`) y deje la evidencia con `scripts.evidencia_despliegue`.

## Variables del servicio (Railway → Variables)

| Variable | Valor |
|---|---|
| `ENVIRONMENT` | `production` |
| `DATABASE_URL` | referencia `${{Postgres.DATABASE_URL}}` |
| `JWT_SECRET_KEY`, `TRAZABILIDAD_HMAC_KEY` | dos secretos aleatorios distintos de ≥ 32 bytes |
| `TRAZABILIDAD_V3_DESDE` | opcional (D3). Fecha-hora ISO 8601 con zona horaria, p. ej. `2026-12-01T00:00:00-05:00`: desde esa hora todo eslabón de trazabilidad debe ser v3 (HMAC). Exige `TRAZABILIDAD_HMAC_KEY`; sin zona horaria el arranque falla. Vacía o ausente = sin corte (la verificación informa `proteccion_degradacion = limitada` si hay eslabones v2 legados). **No figura entre los nombres citados en la observación del 29/11; la fecha está pendiente**. Cómo elegirla: `docs/operacion/HASH_CANONICO.md`, «Degradación de versión» |
| `CORS_ORIGINS` | `["https://<frontend>.vercel.app"]` |
| `ALLOWED_HOSTS` | `["<servicio>.up.railway.app"]` |
| `MQTT_HOST`, `MQTT_PORT=8883`, `MQTT_USERNAME`, `MQTT_PASSWORD`, `MQTT_TLS_ENABLED=true` | instancia EMQX Cloud Serverless |
| `BROKER_API_URL`, `BROKER_API_KEY`, `BROKER_API_SECRET` | API key de la instancia (expulsión de sesiones). La URL incluye la ruta de la API; el backend la comprueba al arrancar (`GET /clients`) y lo muestra como `broker_api` en `/health/detalle` |
| `BROKER_USUARIOS_MODO` | `manual` (Serverless no tiene API de usuarios) |
| `IA_LEGADO_MODO` | `experimental` (o `desactivado`, decisión D-2) |
| `IA_PREVENTIVO_MODO` | opcional: el Dockerfile ya fija `sombra` (criterios del 20/11/2026, HU-34 y HU-46) y en producción la variable no existe. Una variable del servicio prevalece sobre el Dockerfile. `sombra` predice y guarda evidencia sin cambiar el riesgo efectivo ni abrir alertas; el tablero la rotula «IA en modo sombra» |
| `IA_PREVENTIVO_VERSION`, `IA_PREVENTIVO_SHA256` | `rf-preventivo-h30-termico-puerta-1.0.0` y `6d5c81c0403f5c96b70accc1b079f6ff6760e45e7cf83abdc12f4c7d49f6aaa6` (SHA-256 del `modelo.joblib` de esa versión) |
| `FORWARDED_ALLOW_IPS` | `100.64.0.0/10` recomendado y pendiente: ver «Variables de producción recomendadas» y «Proxy» |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | `30` recomendado y pendiente de confirmar: ver «Variables de producción recomendadas» |
| `SSE_MAX_STREAMS_POR_USUARIO` | opcional, por defecto `10` (flujos SSE por cuenta; pasado el tope, 429 `demasiados_flujos`) |
| `CODIGOS_HMAC_KEY`, `OTP_LOGIN_ENABLED`, `PASSWORD_RESET_URL` | ver `docs/operacion/CODIGOS_VERIFICACION.md` y la tabla del README |
| `EMAIL_*` / `SMTP_*`, `FRONTEND_URL` | si se habilita el correo (HU-52) |

## Proxy (B-11)

Railway termina TLS en su borde y reenvía con `X-Forwarded-For` y
`X-Forwarded-Proto`. Tras desplegar, abra `/health/detalle` como
administrador y mire el bloque `proxy`:

- `esquema` debe ser `https`. Si sale `http`, el backend no confía en el proxy:
  defina `FORWARDED_ALLOW_IPS` con el rango de la red privada de Railway
  (el que aparezca como `ip_cliente` con el valor por defecto). En producción
  aparece `100.64.0.x`, así que el valor recomendado es `100.64.0.0/10`.
- `ip_cliente` debe ser la IP pública del navegador, no una IP interna.

No use `*` salvo que haya comprobado que el borde de Railway reemplaza (no
anexa) la cabecera `X-Forwarded-For` del cliente; si la anexa, `*` permitiría
falsificar la IP y saltarse el límite de intentos por IP (el límite por cuenta,
BE-008, sigue vigente igualmente).

## Evidencia

```bash
BACKEND_URL=https://<servicio>.up.railway.app EVIDENCIA_TOKEN=<JWT admin> \
  python -m scripts.evidencia_despliegue --salida docs/evidencias/HU-55_despliegue.json
```

Sale con 0 solo si: HTTPS, `/health` 200, base de datos ok, migraciones
aplicadas, MQTT conectado, el proceso arrancó con `scripts.arrancar_api` y 1
worker, el proxy entrega `https` y la IP pública del cliente, `/docs` no está
publicado y el Procfile, `railpack.json`, `railway.json` y el Dockerfile
llevan el mismo comando. Es seguro sin red o sin token: no lanza una traza,
lo deja escrito en el JSON (`error_conexion`) y sale con 1; el token nunca se
escribe en la evidencia. Adjunte también la captura de *Settings → Deploy*
con «Serverless» desactivado y *Replicas* 1.

## Primer administrador (H9)

En una base nueva no hay usuarios y `seed_dev` no puede correr con
`ENVIRONMENT=production`. Con el servicio ya desplegado y migrado, ejecute una
sola vez dentro del contenedor (`railway ssh`, o `railway connect` como túnel):

```bash
python -m scripts.crear_admin
```

Pide nombre, correo y contraseña (sin eco, con confirmación), aplica la política
de contraseñas de la API y se niega si ya existe un administrador activo. El
resto de cuentas (químico farmacéutico, auditor) se crean desde la interfaz.
