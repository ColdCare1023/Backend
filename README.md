# ColdCare Backend

Servicio backend del sistema de monitoreo de cadena de frío (FastAPI + PostgreSQL + MQTT/TLS) y contrato de
mensajes con el nodo ColdCare1023/IoT. Es la API que consume ColdCare1023/Frontend.

| Carpeta | Contenido |
|---|---|
| `src/` | Servicio: dominio, casos de uso, infraestructura (MQTT, base de datos, IA, PDF) e interfaz (API REST, SSE) |
| `alembic/` | Migraciones de PostgreSQL |
| `tests/` | Pruebas unitarias y de integración (`pytest`) |
| `scripts/` | `seed_dev.py` (usuarios de prueba) y simulador |
| [`contrato/`](contrato/README.md) | Contrato v1.0 nodo ↔ backend (`TelemetriaV1`, `EventoV1`, acuse) y ejemplos del firmware |
| [`banco_mqtt_local/`](banco_mqtt_local/README.md) | Banco mosquitto/TLS y backend simulado para probar el firmware aislado |
| [`simulacion_excursiones/`](simulacion_excursiones/README.md) | Excursiones simuladas para la demostración |
| [`infra-local/`](infra-local/README.md) | PostgreSQL + EMQX (TLS, ACL) + backend en Docker, para probar todo en una PC |
| `docs/evidencias/` | Evidencia de QA por historia de usuario |
| [`docs/ml/`](docs/ml/) | Modelo preventivo Random Forest: auditoría de datos, metodología, resultados, integración, reproducibilidad y alcance del entrenamiento (`10_TRAINING_EXTENT_AND_BEST_SCENARIO.md`) |

## Ejecutar

```bash
python -m venv .venv && .venv/Scripts/activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env                                 # ajustar DATABASE_URL, MQTT_*, JWT_SECRET_KEY
alembic upgrade head
python -m scripts.seed_dev
uvicorn src.interface.main:app --reload
pytest
```

Todo el stack (PostgreSQL, EMQX con TLS y el backend) en local: ver [`infra-local/`](infra-local/README.md).

## Dependencias

`requirements.in` y `requirements-dev.in` declaran las dependencias directas.
`requirements.txt` y `requirements-dev.txt` son lockfiles generados: versiones
exactas y hashes SHA-256, resueltos para todas las plataformas (`--universal`).
Al contener hashes, `pip install -r requirements.txt` (Railway, Docker, CI)
instala exactamente lo probado y rechaza cualquier paquete alterado.

Tras editar un `.in`, regenerar ambos lockfiles y auditar:

```bash
uv pip compile requirements.in --universal --generate-hashes --python-version 3.12 -o requirements.txt
uv pip compile requirements-dev.in --universal --generate-hashes --python-version 3.12 -c requirements.txt -o requirements-dev.txt
pip-audit --require-hashes --disable-pip -r requirements-dev.txt
```

Para actualizar un paquete concreto: añadir `--upgrade-package <nombre>` a los
dos comandos de compilación.

## Despliegue en Railway (HU-55)

Guía completa y evidencia: [docs/operacion/HU-55_despliegue_railway.md](docs/operacion/HU-55_despliegue_railway.md).
Equivalencias con la numeración anterior, la que usan las evidencias antiguas: [docs/EQUIVALENCIA_HU_v3.3.md](docs/EQUIVALENCIA_HU_v3.3.md).

La imagen es [`infra-local/backend/Dockerfile`](infra-local/backend/Dockerfile) (la misma que usa
`infra-local/`: dependencias con hash, usuario sin privilegios). Producción construye con ese Dockerfile y corre
las migraciones como *pre-deploy* (`alembic upgrade head`): si fallan, Railway no reemplaza la versión en marcha.
La configuración del servicio está en el panel de Railway; [`railway.json`](railway.json) es su copia versionada
(Railway deja de leer config-as-code; la guía toma el 2026-12-01). La guía tiene la tabla del panel y las
variables de producción recomendadas que siguen pendientes (`FORWARDED_ALLOW_IPS=100.64.0.0/10`,
`RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30` y `TRAZABILIDAD_V3_DESDE`).

### Pasos

1. Crear el proyecto en Railway con un servicio **PostgreSQL** y un servicio desde este repositorio (rama `main`).
2. En el servicio del backend, cargar las variables de la tabla de abajo. `DATABASE_URL` se toma como referencia
   del servicio PostgreSQL (`${{Postgres.DATABASE_URL}}`); su forma `postgresql://` se normaliza sola a asyncpg.
3. Generar el dominio público del servicio y añadirlo a `ALLOWED_HOSTS` junto con `healthcheck.railway.app`
   (el healthcheck de Railway llega con ese `Host`; sin él, el despliegue nunca queda *healthy*).
4. En *Settings → Deploy*: *Pre-deploy Command* `alembic upgrade head`, *Healthcheck Path* `/health`,
   *Replicas* 1, *Serverless* (apagado por inactividad) desactivado y *Custom Start Command* vacío o
   `python -m scripts.arrancar_api`, *Builder* Dockerfile con *Dockerfile Path* `infra-local/backend/Dockerfile`
   (los mismos valores que `railway.json`; desde el fin de config-as-code solo cuenta el panel).
   En *Variables*, `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30` (ver «Apagado ordenado»: Railway da 0 s por defecto).
5. Desplegar. Railway ejecuta `alembic upgrade head` (pre-deploy) y, solo si termina bien, arranca
   `python -m scripts.arrancar_api` en `$PORT`; `/health` responde en cuanto la API está lista.
6. En el frontend: `node scripts/generar-vercel-json.mjs https://<backend>.up.railway.app` (abre la CSP a la API
   y compila sin modo demo) y `VITE_API_BASE_URL=https://<backend>.up.railway.app` en Vercel.
7. Dejar la evidencia: `BACKEND_URL=https://<backend>.up.railway.app EVIDENCIA_TOKEN=<JWT de administrador>
   python -m scripts.evidencia_despliegue --salida docs/evidencias/HU-55_despliegue.json`. Sale con 0 solo si
   todo está bien (HTTPS, `/health`, base de datos, migraciones, MQTT, 1 worker con el lanzador, proxy con
   `https` e IP pública, `/docs` oculto y el mismo comando en las cuatro vías del repositorio). Sin red o sin
   token no lanza una traza: lo deja escrito en el JSON y sale con 1. El token nunca se escribe en el JSON.

### Arranque: un solo comando para cualquier builder

```bash
python -m scripts.arrancar_api
```

[`scripts/arrancar_api.py`](scripts/arrancar_api.py) es el único lugar que fija cómo arranca uvicorn en
producción: `src.interface.main:app` en `0.0.0.0:$PORT` (8000 si no hay `PORT`), **1 worker** (aunque exista
`WEB_CONCURRENCY`) y `--proxy-headers` con `--forwarded-allow-ips` tomado de `FORWARDED_ALLOW_IPS` (por
defecto `127.0.0.1`). El mismo comando está en las cuatro vías de despliegue, y
`tests/unit/test_hu55_arranque.py` falla si alguna se desalinea:

| Vía | Archivo | Cuándo la usa Railway |
|---|---|---|
| Dockerfile | `CMD` de `infra-local/backend/Dockerfile` | Builder = Dockerfile |
| Config-as-code | `deploy.startCommand` de `railway.json` | Mientras Railway lea config-as-code (fin anunciado; la guía toma el 2026-12-01) |
| Railpack | `deploy.startCommand` de `railpack.json` | Builder = Railpack (sin comando en el panel) |
| Procfile | `web:` de `Procfile` | Railpack, si no hay `railpack.json` |

**Nota sobre Railpack.** Producción construye con el Dockerfile (*Builder* Dockerfile en el panel, observado el
29–30/11/2026), así que usa su `CMD` y el *Custom Start Command* del panel, ambos `python -m scripts.arrancar_api`.
Hasta el 15/11/2026 el panel decía Railpack, aunque Railway aplicaba `railway.json` (ver
`docs/operacion/HU-55_despliegue_railway.md`). Si el builder volviera a Railpack, este tomaría el comando de
arranque, en este orden, de la variable `RAILPACK_START_CMD`, de `railpack.json` y del `Procfile`; un *Custom
Start Command* escrito en el panel los reemplaza a todos. Compruebe el comando en `/health/detalle` → `arranque`:
debe decir `{"lanzador": "scripts.arrancar_api", "workers": 1}`. `null` significa que el proceso arrancó con
otro comando. Railpack no instala `postgresql-client`: el respaldo programado (HU-29) necesita la imagen del
Dockerfile.

**Apagado ordenado (N1).** En cada redespliegue Railway envía SIGTERM a la versión anterior y, pasado el
*draining time*, SIGKILL; ese margen es **0 s por defecto** (`RAILWAY_DEPLOYMENT_DRAINING_SECONDS`, o
*Settings → Deploy → Draining seconds*). Fíjelo en **30 s**. Al recibir el SIGTERM, el lanzador cierra los
flujos SSE abiertos (el tablero reconecta solo, ya contra la versión nueva) y uvicorn espera como máximo
`APAGADO_GRACIA_SEGUNDOS` (10 s por defecto) a que terminen las peticiones en curso; después corre el shutdown
del lifespan: desconexión MQTT ordenada, vaciado del despachador de correos (hasta 5 s) y liberación del
candado de instancia (D10). Antes, con un tablero abierto, uvicorn esperaba indefinidamente
(«Waiting for connections to close») y el proceso moría por SIGKILL sin ese cierre. Mantenga
`APAGADO_GRACIA_SEGUNDOS` + ~15 s por debajo del drenaje. Fuera del lanzador (`uvicorn src.interface.main:app`)
los flujos SSE no se cierran al apagar: use `--timeout-graceful-shutdown`.

**IP real del cliente.** Railway termina TLS en su borde y reenvía con `X-Forwarded-For` y
`X-Forwarded-Proto`. Uvicorn solo confía en esas cabeceras si la conexión viene de una IP de
`FORWARDED_ALLOW_IPS`; con el valor por defecto (`127.0.0.1`) el backend ve la IP interna del proxy y
`http`. Entonces la cuota de intentos de login por IP (HU-39) la comparten todos los clientes y la bitácora
(HU-42/HU-50) registra la IP del proxy. Defina `FORWARDED_ALLOW_IPS` con la red interna del proxy (la IP que
aparece en `/health/detalle` → `proxy.ip_cliente` con el valor por defecto, p. ej. `100.64.0.0/10`) y
compruebe que `proxy.esquema` sea `https` y `proxy.ip_cliente` su IP pública. No use `*` salvo que haya
verificado que el borde reemplaza (no anexa) el `X-Forwarded-For` del cliente: con `*` la IP se podría
falsificar.

Para probar la configuración de producción antes de subirla: `docker compose --profile cloud-like up -d --build`
en `infra-local/` (backend en `http://localhost:8001`, mismos validadores que en Railway).

`GET /health` es solo *liveness* (no consulta la base de datos, para que una caída de PostgreSQL no provoque
reinicios en bucle). `GET /health/detalle` (solo administrador) informa base de datos, revisión de Alembic
(`alembic_revision`) y la última migración que trae el código desplegado (`alembic_head`; si no coinciden, el
*pre-deploy* `alembic upgrade head` no se aplicó y `scripts.evidencia_despliegue` lo marca), estado de la conexión MQTT, la cola de notificaciones, `sse` (HU-32: flujos abiertos, tope de 100 eventos por
cola y eventos descartados al cerrar un flujo cuya cola se llenó), `arranque` (lanzador y workers), `proxy` (esquema e IP
que ve el backend) y `modelo_ia` (HU-16): si el modelo está disponible,
su versión, el motivo del rechazo cuando el artefacto no supera la verificación (checksum, hash de la versión
activa o compatibilidad), la versión de scikit-learn con que se entrenó frente a la instalada y el modo del
modelo preventivo. Un artefacto rechazado deja `status` en `degradado`; la ingesta y la regla 2-8 °C siguen.

Con PostgreSQL inaccesible (D4) la sesión no puede verificarse (revocación del token, usuario activo, rol actual).
En vez de un 500, `/health/detalle` entrega a un token bien firmado y vigente que declara rol administrador solo el
resumen `{status: "degradado", db: "error", sesion_verificada: false, mqtt, notificaciones}` (sin proxy, IP,
migraciones, arranque ni modelo); a cualquier otro rol, el 403 de siempre. Sin token o con un token inválido o
caducado sigue siendo 401. Un error que no sea de conexión a la base no se oculta (500). El resumen va con **200**,
como los demás estados degradados del endpoint, porque el panel «Estado del servicio» desplegado descarta el cuerpo
de cualquier respuesta no 2xx; con `HEALTH_DETALLE_BD_CAIDA_503=true` va con **503** y `Retry-After` (pendiente:
activarlo cuando el frontend lea el cuerpo del 503).

### Topología: 1 réplica y 1 worker, por diseño

`railway.json` fija `numReplicas: 1` (en el panel: *Replicas* 1) y `scripts/arrancar_api.py` arranca uvicorn con
1 worker. Varias piezas viven en la memoria del proceso y no se comparten entre instancias:

| Estado en memoria | Para qué |
|---|---|
| `SSEBroadcaster` y `sse_streams_por_usuario` | Eventos en tiempo real del dashboard (lecturas, `conectividad`) y el tope de flujos SSE por cuenta |
| `SlidingWindowRateLimiter` | Límite de intentos de login y de solicitudes por IP |
| `DespachadorNotificaciones` | Cola, worker y reintentos de los avisos por correo (HU-53) |
| Cliente MQTT | `client_id` fijo: dos instancias se expulsarían mutuamente del broker |

**Limitación declarada:** un reinicio vacía ese estado: se cierran los flujos SSE (el dashboard reconecta solo)
y se reinician los contadores de intentos por IP. La revocación de JWT (logout, desactivación, cambio de rol) y
el consumo de los tickets SSE NO están en memoria: viven en la tabla `jti_invalidados` (BE-009) y sobreviven al
reinicio. Los avisos de correo pendientes tampoco se pierden: al arrancar se recuperan los episodios críticos
abiertos aún sin notificar (`thermal_alerts.notificada_en IS NULL`). Escalar a varias instancias exigiría un
almacén compartido (p. ej. Redis) para el resto, fuera del alcance del prototipo.

**Una sola instancia del consumidor MQTT (D10, HU-12 esc. 4).** Antes de conectar al broker, el proceso toma un
candado advisory de sesión en PostgreSQL (`pg_try_advisory_lock`, clave fija) en una conexión dedicada que
mantiene mientras vive. Si otra instancia lo tiene (solape de un redeploy, un arranque manual equivocado), este
proceso **no** se conecta al broker —con el `client_id` fijo expulsaría al consumidor activo—, lo deja en el log
(WARNING, una vez por cambio de estado) y en `/health/detalle` (`mqtt.exclusion_instancia.lock_adquirido=false`,
`situacion=ocupado` o `sin_conexion`, `status=degradado`; `pendiente` al arrancar no degrada) y
reintenta cada `MQTT_EXCLUSION_REINTENTO_SEGUNDOS`; al cerrarse la otra, toma el relevo. El candado se suelta
después de desconectar del broker. Si la conexión del candado se corta, el proceso intenta recuperarlo: si lo
retiene su propia sesión anterior (conexión half-open que el servidor aún no cerró), la termina
(`pg_terminate_backend`, solo si coinciden pid y `backend_start`) y sigue; si lo tiene otra instancia o
PostgreSQL no responde, deja de consumir (solo consume con el candado comprobado; la sesión persistente del
broker retiene los mensajes). Cada consulta del candado tiene un tiempo máximo de 5 s. Con SQLite (pruebas, desarrollo) es un no-op. Sigue siendo necesario `numReplicas: 1`: el candado
protege el consumidor MQTT, no el resto del estado en memoria.

**Reconexión MQTT (HU-12 esc. 3).** Si el broker cae, la ingesta reintenta con espera creciente (1, 2, 4, 8 s…
hasta `MQTT_RECONEXION_ESPERA_MAXIMA_S`, 10 s por defecto, entre 1 y 60) mientras no logre conectar. Cada espera
se acorta al azar hasta un 20 % (jitter; nunca supera el tope). Así, cuando el broker vuelve, la ingesta se
reanuda como mucho una espera después (D5: con el tope anterior de 60 s tardó 17,8 s tras 45 s de corte). Una
sesión que se sostuvo al menos 30 s reinicia la espera a 1 s (una que cae enseguida, no): un corte breve del broker
no deja la ingesta parada aunque haya habido cortes antes.

### Variables de entorno

«Prod» = el arranque falla en `ENVIRONMENT=production` si falta o es inválida (`src/infrastructure/config.py`).

| Variable | Prod | Ejemplo | Nota |
|---|---|---|---|
| `ENVIRONMENT` | — | `production` | Activa los validadores de producción |
| `DATABASE_URL` | sí | `${{Postgres.DATABASE_URL}}` | Se normaliza a `postgresql+asyncpg://` (`sslmode` → `ssl`) |
| `DB_CONNECT_TIMEOUT_S`, `DB_POOL_TIMEOUT_S` | — | `5`, `10` | Espera máxima para conectar a PostgreSQL y para obtener una conexión del pool (D4: con la BD colgada, el fallo llega en segundos) |
| `JWT_SECRET_KEY` | sí | 64 hex | ≥ 32 bytes |
| `TRAZABILIDAD_HMAC_KEY` | sí | 64 hex | Clave HMAC de la cadena de trazabilidad (eslabones v3). ≥ 32 bytes, distinta de `JWT_SECRET_KEY`; fuera de la base de datos. Sin ella los eslabones v3 no se pueden verificar. Ver [docs/operacion/HASH_CANONICO.md](docs/operacion/HASH_CANONICO.md) |
| `TRAZABILIDAD_V3_DESDE` | — | `2026-12-01T00:00:00-05:00` | Corte externo a la base (D3): desde esa hora todo eslabón debe ser v3; uno v1/v2 posterior es ruptura. ISO 8601 con zona horaria; exige `TRAZABILIDAD_HMAC_KEY`. Vacía = sin corte (protección contra la degradación de versión limitada). Fecha de producción pendiente. Ver [docs/operacion/HASH_CANONICO.md](docs/operacion/HASH_CANONICO.md) |
| `FORWARDED_ALLOW_IPS` | — | `100.64.0.0/10` | Red del proxy de Railway en la que confía uvicorn (`--forwarded-allow-ips`). Por defecto `127.0.0.1`: el backend vería la IP del proxy. Ver «IP real del cliente» |
| `PORT` | — | *(lo asigna Railway)* | Puerto de uvicorn; 8000 si falta |
| `APAGADO_GRACIA_SEGUNDOS` | — | `10` | Tope (entero ≥ 0) que uvicorn espera a que cierren las conexiones tras el SIGTERM (`--timeout-graceful-shutdown`); 10 si falta. Ver «Apagado ordenado» |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | sí | `30` | Variable de Railway: segundos entre SIGTERM y SIGKILL (0 por defecto). Ver «Apagado ordenado» |
| `ALLOWED_HOSTS` | sí | `["coldcare-api.up.railway.app","healthcheck.railway.app"]` | JSON |
| `CORS_ORIGINS` | sí | `["https://coldcare.vercel.app"]` | Solo `https://` |
| `MQTT_ENABLED` | — | `true` | |
| `MQTT_HOST`, `MQTT_PORT` | sí si MQTT | `xxxx.emqxsl.com`, `8883` | |
| `MQTT_USERNAME`, `MQTT_PASSWORD` | sí si MQTT | `backend_service` | |
| `MQTT_TLS_ENABLED` | sí si MQTT | `true` | |
| `MQTT_CA_FILE` | — | *(vacío)* | Vacío con EMQX Cloud (CA pública) |
| `HEALTH_DETALLE_BD_CAIDA_503` | — | `false` | `true`: `/health/detalle` con la BD caída responde 503 en vez de 200 degradado (solo con un frontend que lea ese cuerpo) |
| `MQTT_RECONEXION_ESPERA_MAXIMA_S` | — | `10` | Tope del backoff de reconexión al broker (1–60 s) |
| `MQTT_EXCLUSION_INSTANCIA` | — | `true` | D10: candado de instancia en PostgreSQL antes de conectar el consumidor MQTT. `false` vuelve al comportamiento anterior (una segunda instancia expulsa a la activa) |
| `MQTT_EXCLUSION_REINTENTO_SEGUNDOS` | — | `5` | Cada cuánto reintenta tomar el candado una instancia en espera y cada cuánto lo comprueba la activa |
| `DEVICE_REGISTRY_ESTRICTO` | — | `true` | Solo dispositivos dados de alta |
| `EMAIL_ENABLED` | — | `true` | `SMTP_ENABLED` se acepta como sinónimo |
| `EMAIL_TRANSPORTE` | — | `apps_script` | `smtp`, `http_api` (API compatible con Resend) o `apps_script` (relé propio en Google Apps Script; es el de producción) |
| `EMAIL_API_URL`, `EMAIL_API_KEY` (con `apps_script`) | sí si `apps_script` | `https://script.google.com/macros/s/…/exec`, secreto ≥ 32 caracteres | URL `/exec` del despliegue web del relé y secreto compartido (el mismo valor que la propiedad `SECRETO` del script). Ver [docs/operacion/CODIGOS_VERIFICACION.md](docs/operacion/CODIGOS_VERIFICACION.md) |
| `EMAIL_FROM_NOMBRE` | — | `ColdCare` | Nombre visible del remitente en el relé de Apps Script |
| `EMAIL_FROM` | sí si correo | `ColdCare <avisos@tu-dominio>` | `SMTP_FROM` como respaldo |
| `EMAIL_DESTINO_RESPALDO` | sí si correo | `qf@farmacia.pe` | Si el dispositivo no tiene `responsable_email`; `SMTP_TO` como respaldo |
| `EMAIL_DESTINOS_COPIA` | — | `jefatura@example.com,calidad@example.com` | Copias fijas de cada correo de alerta térmica (excursión crítica y riesgo preventivo; no los de incidentes como SIN_DATOS), además del responsable (o del respaldo). Un envío por dirección, con su propia fila `NOTIFICACION_ENVIADA`/`NOTIFICACION_FALLIDA` (correo enmascarado) y sus propios reintentos; el fallo de una no frena a las demás. Repetidas sin distinguir mayúsculas se envían una vez. Vacío (por defecto): sin copias |
| `ALERTA_PROXIMIDAD_MARGEN_C` | — | `0.5` | Aviso temprano determinista, independiente de la IA (funciona con el modelo en sombra o sin modelo): una temperatura interna válida del DS18B20 dentro de 2-8 °C pero a este margen o menos de un límite (≥ 8 − margen o ≤ 2 + margen) abre una alerta de riesgo preventivo con origen `proximidad_limite` y manda el correo preventivo (un correo por episodio, también a `EMAIL_DESTINOS_COPIA`). No cambia la clasificación de la lectura ni la regla 2-8 °C; si la temperatura sale del rango se abre la excursión crítica con su correo, y al volver a la franja segura se cierra con la ventana de `ALERTA_PREVENTIVA_MINUTOS_NORMALES`. Al bajar de una excursión no se abre (el equipo se recupera). No cuentan el sensor en falla, las lecturas simuladas ni las manuales. `0` lo desactiva; debe ser menor que 3 |
| `FRONTEND_URL` | sí si correo | `https://coldcare.vercel.app` | Enlace a la alerta en el correo y base de las páginas de código (`/recuperar-contrasena`) |
| `PASSWORD_RESET_URL` | sí si correo (HTTPS) | `https://coldcare.vercel.app/restablecer-password` | Página del enlace de recuperación heredado (`#token=`). Si queda en su valor de desarrollo, se usa `FRONTEND_URL/restablecer-password` |
| `OTP_LOGIN_ENABLED` | — | `true` | Segundo factor del login con contraseña (código de 6 dígitos por correo). Exige el correo habilitado. `false` es el interruptor de emergencia si el correo deja de salir |
| `CODIGOS_HMAC_KEY` | sí si correo u OTP | 64 hex | Clave HMAC de los códigos de verificación guardados. ≥ 32 bytes, distinta de `JWT_SECRET_KEY` y de `TRAZABILIDAD_HMAC_KEY` |
| `EMAIL_API_URL`, `EMAIL_API_KEY` | sí si `http_api` | `https://api.resend.com/emails`, `re_…` | API compatible con Resend |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | sí si `smtp` | `smtp.gmail.com`, `587` | |
| `SMTP_SEGURIDAD` | — | `starttls` | `ssl` (465) o `starttls` (587) |
| `NOTIFICACION_MAX_INTENTOS` | — | `3` | Reintentos con espera de 30 s, 2 min y 5 min |
| `NOTIFICACION_RECUPERACION_REINTENTOS_HORAS` | — | `24` | HU-52 esc. 2: un aviso con intentos fallidos y reintentos por hacer se recupera al arrancar si su episodio llegó en las últimas N h (0 = solo la hora de siempre). Decisión provisional ([DECISIONES_PROVISIONALES_R5.md](docs/operacion/DECISIONES_PROVISIONALES_R5.md)) |
| `EMAIL_WEBHOOK_SECRETO` | — | *(vacío)* | HU-52 esc. 2: secreto (≥ 32 caracteres) de `POST /api/notificaciones/estado-entrega`, en la cabecera `X-ColdCare-Webhook-Secreto`. Audita rebotes (`NOTIFICACION_REBOTADA`) y fallas del proveedor (`NOTIFICACION_FALLIDA_PROVEEDOR`). Vacío = endpoint desactivado (404) |
| `EMAIL_WEBHOOK_SVIX_SECRETO` | — | *(vacío)* | HU-52 esc. 2: secreto de firma del webhook de Resend (`whsec_…`). Con él, Resend llama directamente a `POST /api/notificaciones/estado-entrega` (firma Svix verificada, tolerancia 5 min). Un rebote o falla se vincula a la alerta por las `tags` del envío o por el id del proveedor, la devuelve a pendiente y reprograma el aviso con `NOTIFICACION_MAX_INTENTOS`. Decisión provisional, pendiente de ratificar con el asesor |
| `NOTIFICACION_COOLDOWN_MINUTOS` | — | `15` | Antiflood de Telegram; el correo se deduplica por episodio |
| `ALERTA_VENTANA_NORMALIZACION_MINUTOS` | — | `15` | HU-20: reabrir dentro de la ventana es el mismo episodio (sin correo nuevo). HU-21 esc. 3: una alerta ya ATENDIDA nunca se reabre; la nueva excursión es otra alerta PENDIENTE, con su correo |
| `ALERTA_PREVENTIVA_MINUTOS_NORMALES` | — | `10` | HU-20: minutos seguidos en Normal para resolver una alerta preventiva; `0` la cierra con la primera lectura normal |
| `ALERTA_SIN_ATENCION_MINUTOS` | — | `30` | HU-21 esc. 3: tiempo operativo configurado. Una alerta no ATENDIDA tras N min desde que se abrió sale con `atencion_vencida: true` en `/api/alertas` (y su `atencion_vence_en`) y sigue pendiente de acción; el dashboard la marca «Vencida». `0` = sin plazo. Valor provisional, pendiente de ratificar con el asesor (ver [docs/operacion/DECISIONES_PROVISIONALES_R5.md](docs/operacion/DECISIONES_PROVISIONALES_R5.md)) |
| `TELEGRAM_*` | si se habilita | | Canal opcional |
| `SMS_*` | — | | **Retiradas** (HU-53 fuera del alcance): se ignoran sin impedir el arranque; se pueden borrar del entorno |
| `BROKER_API_URL`, `BROKER_API_KEY`, `BROKER_API_SECRET` | — | `https://…/api/v5` | API de administración de EMQX: expulsa sesiones y, en modo `api`, crea y retira las credenciales de los nodos. Cada resultado queda en la bitácora (`BROKER_OPERACION_SINCRONIZADA`, `BROKER_OPERACION_PENDIENTE`, `BROKER_OPERACION_FALLIDA`) |
| `BROKER_USUARIOS_MODO` | — | `manual` | `manual` en EMQX Serverless (usuarios a mano en la consola, pendiente visible); `api` en EMQX 5 completo o Dedicated |
| `RESPALDO_MAX_ANTIGUEDAD_HORAS` | — | `0` | HU-29 esc. 3: con N > 0, el backend deja una alerta `CRITICAL` en su log si en N h no hubo ningún `RESPALDO_COMPLETADO` (recomendado 26 una vez creado el cron). Un `RESPALDO_FALLIDO` posterior al último completado siempre la deja. Periodo de revisión: `RESPALDO_VIGILANCIA_PERIODO_SEGUNDOS` (3600) |
| `IA_LEGADO_EXIGIR_VERSION_REGISTRADA` | — | `true` | HU-46 esc. 3: el Random Forest legado solo se deserializa si su SHA-256 coincide con el hash **registrado** en `ai_model_versions` (el de la versión activa si es el que gobierna; si no, el de la fila de la versión que declara `model_metadata.json`). Sin fila, no se carga y la regla 2-8 °C sigue sola. `false` vuelve a verificarlo con su metadata externa. Ver «Gobierno del modelo legado» |
| `SSE_MAX_STREAMS_POR_USUARIO` | — | `10` | Flujos SSE simultáneos por cuenta (pestañas o dispositivos con el dashboard abierto; 1 a 100). Pasado el tope, `POST /api/auth/sse-ticket` y `GET /api/sse/lecturas` responden 429 con `detail: "demasiados_flujos"` y `Retry-After` |
| `GOOGLE_OAUTH_ENABLED`, `GOOGLE_CLIENT_ID` | si se habilita | | RF-17 |

### Gobierno del modelo legado (HU-46 esc. 3)

> **Decisión provisional, pendiente de ratificar con el asesor.**

El criterio pide comparar el SHA-256 del artefacto con el hash **registrado** antes de deserializarlo. Hasta el 30/11/2026, sin versión activa (o con el preventivo gobernando el registro), el `random_forest_termico.pkl` legado se verificaba solo con su `model_metadata.json`, que viaja junto al propio archivo y no está respaldado por el registro de gobierno.

Con `IA_LEGADO_EXIGIR_VERSION_REGISTRADA=true` (por defecto), al arrancar y tras cada activación o desactivación:

| Situación | Con qué se compara el SHA-256 | Si no coincide o no hay fila |
|---|---|---|
| El legado gobierna y hay versión activa | `model_hash` de la versión activa | No carga; error crítico y `MODELO_RECHAZADO` (`hash_distinto_de_la_version_activa`) |
| Otro caso, con la versión del artefacto registrada | `model_hash` de la fila de `ai_model_versions` cuya `version` es la de `model_metadata.json` (hoy `4.0.0-binario`) | No carga; error crítico (`hash_distinto_del_registrado`) |
| Otro caso, sin esa fila | — | No se deserializa (`motivo_codigo=sin_version_registrada`). Es un registro pendiente, no una alteración: aviso en el log, `/health/detalle` no se degrada y las lecturas quedan con `motivo_no_inferencia=modelo_sin_version_registrada` |

Efecto en el despliegue actual: mientras no se registre la versión del legado, sus clases experimentales dejan de aparecer como evidencia de cada lectura; la ingesta, la regla directa 2-8 °C, las alertas críticas y el histórico no cambian (HU-16 esc. 3). Para volver a tenerlas, el administrador registra la versión del artefacto (`POST /api/ia/modelo/versiones` con `version` = `4.0.0-binario` y el `model_hash` del archivo) (con `activar=false` basta: el backend lo reverifica contra ese hash y lo carga en la misma petición, sin reiniciar). Tras registrar esa versión, activar o desactivar, el artefacto permitido se verifica y se deserializa en la propia petición de administración (precarga), no en la primera lectura, que tiene `IA_INFERENCIA_TIMEOUT_S`. `IA_LEGADO_EXIGIR_VERSION_REGISTRADA=false` revierte la decisión. Pruebas: `tests/unit/test_hu46_e3_legado_hash_registrado.py`, `tests/integration/test_hu46_e3_registro_y_precarga.py` y `tests/integration/test_hu16_arranque_lifespan_postgres.py`.

### Reconexión del tiempo real (HU-19 esc. 1)

Cada evento de `GET /api/sse/lecturas` lleva `id: <instancia>-<n>`. El proceso retiene los últimos `SSE_TAM_BUFFER_REENVIO` eventos (2000 por defecto, más que la ráfaga de 1000 lecturas del banco de HU-12); un cliente que reconecta con el id del último evento que recibió (cabecera estándar `Last-Event-ID` o parámetro `last_event_id`, para el `EventSource` nuevo que abre el frontend con otro ticket) recibe primero lo que se perdió y luego lo nuevo. Si no puede reenviarse completo (id de otra instancia tras un redespliegue, fuera del buffer, o eventos emitidos sin ningún cliente conectado, que HU-19 esc. 2 no serializa), recibe `event: resincronizar` y debe recargar por la API REST.

Decisión provisional, pendiente de ratificar con el asesor: durante `SSE_RETENCION_SIN_CLIENTES_S` (60 s por defecto; 0 la desactiva) desde que se va el último cliente, los eventos se siguen serializando y reteniendo, sin despacharse, para que una única pestaña que reconecta (backoff de 1 s a 30 s) reciba lo que se perdió en vez de resincronizar. Fuera de esa ventana, y si no hubo ningún cliente desde el arranque, HU-19 esc. 2 no cambia: el evento ni se serializa. Además, tras cada comprobación de sesión el flujo envía de una vez todo lo que ya espera en su cola (lote): antes comprobaba la sesión antes de cada evento y, con la base ocupada por una ráfaga, la cola de 100 se llenaba y el flujo se cerraba (banco local de HU-12: 9 de 1000 eventos). Pruebas: `tests/unit/test_hu19_sse_rafaga_y_reconexion.py`. `/health/detalle` → `sse` cuenta `eventos_descartados` (cola llena), `eventos_reenviados`, `reconexiones_con_reenvio` y `reconexiones_sin_reenvio`. Pendiente del frontend: enviar `last_event_id` al reconectar y atender `resincronizar`.
