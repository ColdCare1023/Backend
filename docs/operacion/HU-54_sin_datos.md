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
  informa `mqtt.conectado: false` y `vigilancia_sin_datos.en_espera_de_ingesta: true`.
- **Vuelta tras un corte de al menos 5 s** (`CORTE_BREVE_SEGUNDOS`). El nodo
  también tiene que reconectar al broker, con su backoff de 5 a 60 s
  (`IoT/src/network/MQTTManager.h`), y después drenar su buffer (primer
  reintento a los 5 s). Por eso, los primeros 70 s escuchando desde la vuelta
  (`GRACIA_RECONEXION_NODO_SEGUNDOS`) no se le atribuyen, aunque la conexión
  vuelva a caer un instante dentro de ese plazo. Después, la cuenta sigue con
  lo acumulado antes del corte. Ejemplo: broker caído 90 s y backend de vuelta
  en T0+96 s. Un nodo que reintenta en T0+140 s no abre nada. Un nodo mudo
  abre el incidente en T0+96+70+25 s (5 s escuchados antes del corte más los
  25 s que faltan para el umbral).
- **Conexión inestable** (p. ej. dos instancias con el mismo `client_id`).
  Los cortes de menos de 5 s no abren gracia. Como se acumula el tiempo
  escuchando y no se reinicia la cuenta en cada reconexión, un nodo mudo se
  sigue detectando. Si hay más de 256 reconexiones, lo anterior al tramo más
  antiguo que se conserva se cuenta como escuchado: ante la duda, se detecta.
- **Primer tramo tras arrancar el backend: sin gracia.** Con el broker en pie,
  los nodos siguen conectados y la sesión persistente entrega lo encolado al
  suscribirse. Limitación conocida: si el broker y el backend reinician a la
  vez, el backend no puede saberlo, y un nodo que tarde más que el umbral en
  reconectar abriría un SIN_DATOS. En producción el broker es gestionado
  (EMQX Cloud) y no comparte máquina con el backend.
- La **resolución** no cambia: la cierra una lectura real del nodo. Arrancar el
  backend no da por resuelto un SIN_DATOS abierto antes del reinicio.

### Tope de la excusa: la ingesta caída también avisa

Que el silencio no corra con la ingesta caída no puede dejar la cadena de frío
sin vigilar y sin que nadie lo sepa (broker caído durante horas, credenciales o
SUBACK rechazados desde el arranque, `_ingesta_mqtt` que no llega a arrancar).
Por eso la excusa tiene un tope, `SIN_DATOS_TOPE_SIN_INGESTA_SEGUNDOS` (180 s
por defecto). Se mide desde la última lectura del nodo o desde la primera pasada
del vigilante, lo que sea más tarde, y cuenta el tiempo con la ingesta sin
escuchar o dentro de la gracia de reconexión. Cuando lo alcanza, el SIN_DATOS
se abre igual, con el correo de siempre al responsable del equipo, y queda
marcado:

- `detalle = {"causa_probable": "ingesta_mqtt_sin_escuchar", "segundos_sin_escuchar": N}`
  en el incidente, en la API, en el evento SSE y en la auditoría
  (`causa_probable`);
- el correo añade que el servidor no recibe datos del broker MQTT desde hace
  N s, que el fallo puede no estar en el nodo y que conviene avisar al soporte
  técnico.

Como el tope no se mide desde la última lectura, un reinicio largo del backend
no lo agota: el backend que vuelve y conecta enseguida consume la cola sin abrir
nada. Un corte del broker de hasta unos 110 s (180 − 70 de gracia) no abre nada
por tope. Uno más largo avisa a los 180 s de dejar de escuchar. Con `0` no hay
excusa: todo silencio cuenta, como antes de D2.

En el log del backend (`interface.tareas`), un mensaje por nivel y episodio:
INFO al quedar en espera (la primera pasada de cada arranque siempre llega antes
de que la ingesta conecte, así que un arranque normal no deja WARNING), WARNING
si sigue sin conectar una pasada después, CRITICAL al vencer el tope e INFO al
reanudarse.

Pendiente (decisión de producto): el valor del tope y si, además del SIN_DATOS
por nodo, debe existir un aviso propio de «ingesta caída» dirigido a soporte
(hoy no hay destinatario de servicio: los correos van al responsable de cada
equipo). El tablero (estado operativo calculado) sigue mostrando SIN_DATOS a los
nodos sin lecturas recientes, porque solo informa y no avisa a nadie.

## Hora de detección (D7)

`abierto_en` (en la API y el SSE, `detectado_en`) es por contrato **último
reporte + umbral**. Lo usan el tablero, el reporte HU-38 y la recuperación de
avisos, así que no cambia. Por eso siempre marcaba 30 s y no reflejaba el
retardo real de detección. Se añaden estos campos aditivos (en la API de
incidentes, en el evento SSE y en la auditoría `SIN_DATOS_DETECTADO`):

| Campo | Qué es |
|---|---|
| `detectado_real_en` | Hora UTC en que el vigilante lo detectó (umbral + espera hasta la pasada + tiempo sin ingesta). Es el `created_at` del incidente, que ya existía, así que no hay columna nueva y también tienen valor los incidentes anteriores y los de HU-44 |
| `ausencia_estimada_desde` | Inicio estimado de la ausencia: último reporte + intervalo del nodo (la primera lectura que no llegó). Columna nueva (migración 0045); `null` en los incidentes anteriores y en los que no son SIN_DATOS |

La auditoría añade `silencio_al_detectar_s` (silencio real) y
`silencio_escuchado_s` (la parte con la ingesta conectada). El MTTD se mide
como `detectado_real_en − ausencia_estimada_desde`.
