# HU-54: incidente SIN_DATOS

La tarea periódica (`src/interface/tareas.py`, cada `SIN_DATOS_PERIODO_SEGUNDOS`)
abre un incidente en `incidentes_operativos` cuando el silencio de un nodo activo
alcanza **N × intervalo de captura** y lo resuelve con la siguiente lectura.

| Parámetro | Valor de fábrica | Dónde se cambia |
|---|---|---|
| N | 3 | `SIN_DATOS_N_INTERVALOS` |
| Intervalo de captura | 10 s → umbral de 30 s | `estado_nodo.intervalo_s` del nodo, o `PATCH /api/dispositivos/{id}/intervalo` |
| Periodo de la tarea | 30 s | `SIN_DATOS_PERIODO_SEGUNDOS` |

## Antes del primer `estado_nodo`

Hasta que el nodo envía su primer `estado_nodo` (firmware anterior a v1.0, o
evento perdido), el backend no conoce el intervalo real. En ese caso usa
`devices.intervalo_reporte_segundos`, que parte de **10 s** en las altas nuevas (migración 0043), igual que el firmware. El umbral nominal es de **30 s**, más la espera hasta la siguiente revisión de la tarea. Los equipos ya registrados conservan su intervalo. En uno configurado a 30 s, el umbral sigue siendo de 90 s.

Si el nodo se configuró con otro intervalo y aún no envió `estado_nodo`, el
administrador puede fijarlo con `PATCH /{id}/intervalo` para no abrir falsos
SIN_DATOS (intervalo más largo) ni detectarlos tarde (intervalo más corto). En
cuanto llega un `estado_nodo` con `intervalo_s`, ese valor reemplaza al
anterior.

Un nodo que nunca envió una lectura (recién dado de alta) no abre incidente: el
tablero lo muestra sin datos, pero no hay un último reporte desde el que medir.

## Retención por rotación por compromiso

Mientras una rotación por compromiso siga pendiente en el broker (HU-44), la
ingesta no acepta lecturas ni latidos del nodo, así que el incidente se abre
tras N intervalos. Es lo esperado: en esa ventana no hay telemetría en la que
confiar. Ver `HU-44_rotacion_y_revocacion.md`.

## Arranque del backend y caídas del broker (D2, banco local 29-nov-2026)

El silencio que abre el incidente se mide **solo con la ingesta MQTT conectada**
(`EstadoConexionMQTT.segundos_escuchando`, `src/infrastructure/mqtt/mqtt_client.py`):
se suman los tramos en que el consumidor estuvo conectado al broker desde la
última lectura del nodo y el incidente se abre cuando esa suma alcanza
N × intervalo.

- **Reinicio del backend.** Tras arrancar, la ingesta aún no ha consumido lo que
  la sesión persistente del broker guardó. Antes, la primera pasada del
  vigilante abría un SIN_DATOS falso y mandaba el correo. Ahora un reinicio
  más corto que el umbral no abre nada. Un nodo de verdad mudo se detecta en
  cuanto el backend lleva N × intervalo conectado sin recibir nada de él (más
  el periodo de la tarea).
- **Broker caído o ingesta desconectada.** La ausencia no es del nodo: mientras
  el consumidor no está conectado, el silencio no corre. `/health/detalle`
  informa `mqtt.conectado: false` y `vigilancia_sin_datos.en_espera_de_ingesta: true`,
  y el log deja un WARNING por episodio. Al reconectar, la cuenta sigue con lo
  acumulado antes del corte.
- **Conexión inestable** (p. ej. dos instancias con el mismo `client_id`). Como
  se acumula el tiempo escuchando y no se reinicia la cuenta en cada
  reconexión, un nodo mudo se sigue detectando. Si hay más de 256
  reconexiones, lo anterior al tramo más antiguo que se conserva se cuenta como
  escuchado: ante la duda se detecta.
- La **resolución** no cambia: la cierra una lectura real del nodo. Arrancar el
  backend no da por resuelto un SIN_DATOS abierto antes del reinicio.

Pendiente (decisión de producto): con el broker caído no se abre ningún
incidente por nodo, y tampoco hay un aviso por correo de «ingesta caída». Hoy
ese estado solo se ve en `/health/detalle` y en el log. El tablero (estado
operativo calculado) sigue mostrando SIN_DATOS a los nodos sin lecturas
recientes, porque solo informa y no avisa a nadie.

## Hora de detección (D7)

`abierto_en` (en la API y el SSE, `detectado_en`) es por contrato **último
reporte + umbral**. Lo usan el tablero, el reporte HU-38 y la recuperación de
avisos, así que no cambia. Por eso siempre marcaba 30 s y no reflejaba el
retardo real de detección. Desde la migración 0045, cada SIN_DATOS registra además
estos campos aditivos (en la API de incidentes, en el evento SSE y en la
auditoría `SIN_DATOS_DETECTADO`):

| Campo | Qué es |
|---|---|
| `detectado_real_en` | Hora UTC en que el vigilante lo detectó (umbral + espera hasta la pasada + tiempo sin ingesta) |
| `ausencia_estimada_desde` | Inicio estimado de la ausencia: último reporte + intervalo del nodo (la primera lectura que no llegó) |

La auditoría añade `silencio_al_detectar_s` (silencio real) y
`silencio_escuchado_s` (la parte con la ingesta conectada). El MTTD se mide
como `detectado_real_en − ausencia_estimada_desde`. Los incidentes anteriores a
la migración tienen ambos campos en `null`.
