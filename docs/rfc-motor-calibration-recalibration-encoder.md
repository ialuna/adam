# RFC: Calibracion y Recalibracion del Motor con Encoder y Runtime Config

- Fecha: 2026-03-25
- Estado: Borrador
- Alcance: Adam (CLI de motor, task Celery de captura, runtime config, Docker Compose)

## 1. Contexto

Hoy Adam mueve el motor durante la toma de foto usando duraciones fijas leidas desde `runtime.json`:

- avance: `CAPTURE_MOTOR_FORWARD_DURATION`
- espera: `CAPTURE_MOTOR_WAIT_AFTER_FORWARD`
- foto
- espera: `CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD`
- retroceso: `CAPTURE_MOTOR_BACKWARD_DURATION`

El flujo actual vive en `src/adam/tasks/capture.py` y detiene el motor por GPIO guard si se activa alguno de los switches de avance o retroceso. El CLI `src/adam/cli/motor_control.py` ya puede mover el motor y mostrar encoder + GPIO guard, pero no existe todavia un modo de calibracion persistente ni un contenedor que haga recalibracion periodica.

Restricciones relevantes del estado actual:

- `celerycapture` corre worker + beat en el mismo proceso.
- `capture_tick` ya usa Redis para evitar capturas encoladas duplicadas, pero no existe un lock distribuido de operacion de motor.
- `runtime.json` ya se comparte entre contenedores con `ADAM_RUNTIME_CONFIG_PATH=/app/src/adam/config/runtime.json`.
- El contenedor `celery` hoy no monta `/dev/i2c-1`, por lo que no puede leer el encoder AS5600 dentro del flujo de captura.
- El contenedor `sensor-guardian` si monta `/dev/i2c-1` y `/dev/gpiochip0`, pero no controla el motor.

## 2. Objetivos

- Agregar un modo `--calibration` al CLI existente `adam.cli.motor_control`.
- Definir un cero mecanico persistente cuando el motor avanza y activa el switch de referencia.
- Pedir por terminal el numero de vueltas objetivo y almacenarlo en `runtime.json`.
- Hacer que el CLI, despues de calibrar, baje hacia atras la cantidad configurada y guarde el angulo/posicion resultante en `runtime.json`.
- Hacer que el flujo normal de captura use encoder + switches para subir al cero y bajar a la posicion configurada.
- Agregar un contenedor dedicado de recalibracion periodica que se ejecute cada N horas.
- Enviar una alarma cuando una recalibracion automatica termine correctamente, reutilizando el pipeline actual de alarmas y sus reintentos.
- Garantizar que calibracion, recalibracion y captura no puedan mover el motor al mismo tiempo.

## 3. No objetivos

- Reemplazar el API HTTP del motor (`/api/motor/forward`, `/api/motor/backward`, `/api/motor/stop`).
- Cambiar el orden actual del flujo de captura (avance, espera, foto, espera, retroceso).
- Rediseñar Redis, PostgreSQL, XBee o el guardian de sensores.
- Introducir una UI web para calibracion en esta fase.

## 4. Requerimientos funcionales solicitados

### 4.1 Calibracion manual

Al ejecutar el CLI en modo calibracion:

1. El motor debe moverse adelante a velocidad `0.9`.
2. Cuando se active alguno de los switches de avance, ese punto se toma como nuevo cero mecanico.
3. El CLI debe pedir por terminal el numero de vueltas que el motor debe bajar a partir de ese momento.
4. El motor debe moverse atras la distancia configurada.
5. El resultado debe guardarse en `runtime.json`.

### 4.2 Funcionamiento normal de captura

Una vez calibrado:

1. El flujo normal de Adam debe seguir funcionando.
2. Para tomar la foto, el motor debe subir hasta el cero mecanico.
3. La condicion de parada en avance debe ser:
   - encoder llega al objetivo configurado, o
   - switch de avance se activa.
4. Despues de tomar la foto, el motor debe bajar la misma distancia configurada.
5. En retroceso deben seguir valiendo las condiciones de seguridad por switch.

### 4.3 Recalibracion periodica

Debe existir un contenedor dedicado que:

1. Corra cada `N` horas, configurable.
2. Verifique que el motor no se este moviendo y que no este proximo a moverse.
3. Suba adelante hasta tocar el switch de referencia.
4. Baje usando la configuracion guardada en `runtime.json`.
5. No vuelva a pedir por terminal el numero de vueltas.
6. Encole una alarma informando que la recalibracion automatica fue completada.

## 5. Propuesta de diseno

### 5.1 Modelo de runtime propuesto

Se propone agregar los siguientes parametros a `runtime.json`:

| Parametro | Tipo | Proposito |
|-----------|------|-----------|
| `CAPTURE_MOTOR_HOME_RAW_ANGLE` | `int` | Angulo raw absoluto del AS5600 cuando el switch de referencia se activo por ultima vez. |
| `CAPTURE_MOTOR_HOME_SET_AT` | `str` ISO8601 | Timestamp de la ultima calibracion/recalibracion exitosa del cero. |
| `CAPTURE_MOTOR_TRAVEL_REQUESTED_TURNS` | `float` | Vueltas pedidas por el operador durante calibracion manual. |
| `CAPTURE_MOTOR_TRAVEL_REQUESTED_TOTAL_DEG` | `float` | Vueltas pedidas convertidas a grados (`turns * 360`). |
| `CAPTURE_MOTOR_PARK_TOTAL_DEG` | `float` | Desplazamiento real medido por encoder desde cero hasta la posicion de parqueo al terminar la calibracion/recalibracion. Este seria el valor canonico de movimiento. |
| `CAPTURE_MOTOR_PARK_TURNS` | `int` | Vueltas completas derivadas de `CAPTURE_MOTOR_PARK_TOTAL_DEG`. |
| `CAPTURE_MOTOR_PARK_ANGLE_DEG` | `float` | Componente modular de `CAPTURE_MOTOR_PARK_TOTAL_DEG` en el rango `[0, 360)`. |
| `CAPTURE_MOTOR_RECALIBRATION_INTERVAL_HOURS` | `float` | Intervalo entre recalibraciones automaticas. Default propuesto: `24`. |
| `CAPTURE_MOTOR_RECALIBRATION_SKIP_BEFORE_CAPTURE_SEC` | `float` | Ventana minima antes de la siguiente captura programada en la que la recalibracion debe omitirse. Default confirmado: `900` segundos (15 minutos). |
| `CAPTURE_MOTOR_ENCODER_TOLERANCE_DEG` | `float` | Tolerancia de llegada al objetivo por encoder. |

Notas:

- `CAPTURE_MOTOR_PARK_TOTAL_DEG` seria el valor operativo principal para mover el motor durante captura y recalibracion.
- `CAPTURE_MOTOR_PARK_TURNS` y `CAPTURE_MOTOR_PARK_ANGLE_DEG` se guardan por trazabilidad humana y depuracion.
- `CAPTURE_MOTOR_TRAVEL_REQUESTED_*` conserva la intencion del operador; `CAPTURE_MOTOR_PARK_*` conserva el resultado real.
- `CAPTURE_MOTOR_TRAVEL_REQUESTED_TURNS` debe aceptar decimales, no solo enteros.

### 5.2 Semantica propuesta del encoder

El encoder ya fue ajustado para contar vueltas desde el punto de referencia local. Para la integracion en captura/recalibracion se propone:

- usar el desplazamiento acumulado relativo al inicio del movimiento actual;
- usar `CAPTURE_MOTOR_PARK_TOTAL_DEG` como objetivo de avance/retroceso;
- considerar llegada al objetivo cuando el error absoluto sea menor o igual a `CAPTURE_MOTOR_ENCODER_TOLERANCE_DEG`.

### 5.3 Lock distribuido de operacion de motor

Se propone introducir un lock compartido en Redis, por ejemplo:

- key: `adam:motor:operation`

Este lock debe ser adquirido por:

- `capture_single_image` antes de mover el motor;
- `motor_control.py --calibration`;
- `motor_control.py --recalibration-loop` (o modo equivalente).

Objetivo:

- impedir que captura, calibracion manual y recalibracion automatica muevan el motor al mismo tiempo;
- dar una forma consistente de responder `busy` o `skip` cuando el motor este ocupado.

La propuesta base es:

- si el lock no se puede adquirir, calibracion manual falla rapido con mensaje claro;
- recalibracion automatica no falla el contenedor, solo registra `skip` y reintenta en el siguiente ciclo;
- captura tiene prioridad operativa sobre recalibracion.

### 5.4 Modo `--calibration` del CLI

Se propone extender `src/adam/cli/motor_control.py` con un modo interactivo:

1. Validar que no haya `safety trip` activo.
2. Adquirir lock de motor.
3. Iniciar encoder y GPIO guard.
4. Mover adelante a velocidad fija `0.9`.
5. Detenerse cuando se active el switch de avance o al llegar a timeout de seguridad.
6. Registrar `CAPTURE_MOTOR_HOME_RAW_ANGLE` y `CAPTURE_MOTOR_HOME_SET_AT`.
7. Pedir por terminal el numero de vueltas objetivo.
8. Convertir ese valor a grados objetivo.
9. Mover atras hasta alcanzar el objetivo por encoder o hasta que el switch de retroceso obligue a detenerse.
10. Guardar en `runtime.json` los parametros propuestos arriba.
11. Imprimir resumen final de calibracion.

Comportamiento ante fallos:

- si el switch de avance no se activa, no se escribe nueva calibracion;
- si el encoder falla durante la calibracion, no se escribe nueva calibracion;
- si el movimiento atras no llega a un resultado valido, se conserva la calibracion previa.
- el valor operativo persistido debe ser la medicion real final del encoder despues de bajar, no solo la cantidad pedida por el operador.

### 5.5 Flujo normal de captura despues de calibracion

Se propone que `src/adam/tasks/capture.py` mantenga el orden actual, pero cambie el criterio principal de movimiento:

#### Avance antes de la foto

- objetivo primario: llegar a `home` desde parqueo usando encoder relativo;
- condicion de parada:
  - encoder llego al objetivo, o
  - switch de avance se activo, o
  - timeout maximo de seguridad, o
  - `safety trip`.

#### Retroceso despues de la foto

- objetivo primario: volver a `park` usando `CAPTURE_MOTOR_PARK_TOTAL_DEG`;
- condicion de parada:
  - encoder llego al objetivo, o
  - switch de retroceso se activo, o
  - timeout maximo de seguridad, o
  - `safety trip`.

Recomendacion de compatibilidad:

- mantener `CAPTURE_MOTOR_FORWARD_DURATION` y `CAPTURE_MOTOR_BACKWARD_DURATION` como timeout maximo de seguridad;
- si no existe calibracion valida en runtime, el flujo puede permanecer en modo legado por duracion fija;
- si existe calibracion valida pero falla el encoder o el I2C durante la captura, el flujo debe caer al modo por duracion fija y conservar la redundancia actual por switches y `safety trip`.

### 5.6 Contenedor de recalibracion

Se propone un contenedor nuevo, separado de `adam` y `celery`, ejecutando la misma imagen Docker:

- nombre sugerido: `motor-recalibration`
- comando sugerido: `python3 -m adam.cli.motor_control --recalibration-loop`

Flujo del daemon:

1. Leer `CAPTURE_MOTOR_RECALIBRATION_INTERVAL_HOURS`.
2. Esperar hasta la proxima ventana.
3. Verificar:
   - no hay lock de motor ocupado;
   - no hay `safety trip`;
   - la siguiente captura no esta dentro de `CAPTURE_MOTOR_RECALIBRATION_SKIP_BEFORE_CAPTURE_SEC`.
4. Ejecutar recalibracion:
   - subir adelante hasta switch;
   - actualizar `CAPTURE_MOTOR_HOME_*`;
   - bajar usando `CAPTURE_MOTOR_TRAVEL_REQUESTED_TOTAL_DEG` o el valor operativo que se acuerde;
   - guardar `CAPTURE_MOTOR_PARK_*` reales.
5. Encolar una alarma de recalibracion exitosa usando el pipeline actual de `adam.tasks.alarms.raise_alarm`.
6. Liberar lock y dormir hasta el siguiente ciclo.

### 5.7 Integracion con alarmas existentes

La recalibracion automatica no debe inventar un canal nuevo de notificacion. Debe reutilizar el flujo ya existente:

- crear la alarma con `adam.tasks.alarms.raise_alarm`;
- dejar que el estado XBee quede en `pending`/`failed`/`sent` segun la logica existente;
- aprovechar los reintentos ya implementados por `adam.tasks.xbee` y/o `xbee-agent`.

Propuesta base de payload para recalibracion exitosa:

- `description`: `"Recalibracion automatica de motor completada"`
- `project`: `"adam"`
- `metadata`:
  - `source`: `"motor_recalibration"`
  - `requested_turns`
  - `park_total_deg`
  - `home_raw_angle`
  - `runtime_path`

La misma via puede reutilizarse para alarmas de fallo de recalibracion en una fase posterior, pero la exigencia minima de este RFC es notificar la recalibracion automatica exitosa.

### 5.8 Cambios propuestos en Docker Compose

#### Contenedor `celery`

Debe montar:

- `/dev/i2c-1:/dev/i2c-1`
- `/dev/gpiochip0:/dev/gpiochip0` (ya existe)

Motivo:

- el flujo de captura propuesto tendra que leer encoder y switches localmente.

#### Nuevo contenedor `motor-recalibration`

Debe compartir:

- `../src/adam/config:/app/src/adam/config`
- `ADAM_RUNTIME_CONFIG_PATH=/app/src/adam/config/runtime.json`
- `network_mode: host`
- `TZ`
- acceso a `/dev/i2c-1`
- acceso a `/dev/gpiochip0`
- acceso a Redis

No se propone un segundo Celery beat porque hoy `celerycapture` ya corre beat y un segundo scheduler con la misma app seria una fuente de duplicados. Por eso la recomendacion base es un daemon propio en el contenedor de recalibracion.

### 5.9 Runtime config y escritura atomica

La propuesta es reutilizar `adam.runtime_config`:

- `set_runtime_params(..., touch_updated_at=False)` para escrituras desde CLI/recalibracion;
- ampliar `_PARAM_NORMALIZERS` si se quiere permitir actualizacion remota de estos nuevos campos;
- no tocar `updated_at` al recalibrar, para no desplazar la programacion de capturas periodicas.

## 6. Riesgos y mitigaciones

| Riesgo | Impacto | Mitigacion propuesta |
|--------|---------|----------------------|
| Captura y recalibracion mueven el motor al mismo tiempo | Alto | Lock distribuido de operacion de motor en Redis. |
| El contenedor `celery` no puede leer encoder | Alto | Agregar `/dev/i2c-1` al servicio. |
| El switch de referencia no se activa | Alto | Timeout de seguridad y no sobreescribir calibracion previa. |
| Se pierde calibracion por escritura parcial de runtime | Medio | Seguir usando escritura atomica `tmp -> replace`. |
| Recalibracion corre demasiado cerca de una captura | Medio | Guard window configurable antes de la siguiente captura. |
| Encoder no disponible pero existe calibracion previa | Medio | Caer a modo legacy por duracion fija, manteniendo switches y `safety trip` como redundancia y registrando el fallback en logs. |
| Recalibracion automatica ocurre pero no queda trazabilidad remota | Medio | Encolar alarma de recalibracion exitosa por el pipeline actual de alarmas/XBee. |

## 7. Plan de implementacion propuesto

1. Aprobar este RFC y resolver preguntas abiertas.
2. Ampliar `runtime_config.py` con nuevos parametros y helpers.
3. Refactorizar el soporte de encoder/movimiento a helpers reutilizables.
4. Implementar `--calibration` en `motor_control.py`.
5. Implementar soporte encoder en `tasks/capture.py` con lock distribuido.
6. Implementar `--recalibration-loop` y agregar nuevo servicio en `docker-compose`.
7. Agregar pruebas unitarias y pruebas manuales en Raspberry Pi.

## 8. Pruebas esperadas

- Calibracion manual exitosa:
  - avanza hasta switch;
  - pide vueltas;
  - baja objetivo;
  - actualiza runtime.
- Captura normal con calibracion valida:
  - sube hasta home;
  - toma foto;
  - baja a parqueo;
  - respeta switches y safety trip.
- Recalibracion automatica:
  - se omite si motor ocupado;
  - se omite si la proxima captura esta demasiado cerca;
  - sube a switch y baja con parametros guardados;
  - encola alarma de recalibracion exitosa.
- Reinicio de contenedores:
  - la calibracion persiste via runtime.json.
- Fallback de encoder:
  - si falla encoder/I2C durante captura con calibracion valida, sigue funcionando el flujo por tiempo y se mantienen switches + `safety trip`.

## 9. Decisiones confirmadas antes de implementar

1. `Numero de vueltas`: se aceptan decimales.
2. `Proximo a moverse`: la ventana por defecto para omitir recalibracion sera de `15` minutos (`900` segundos).
3. Si falla encoder/I2C durante captura, el sistema cae temporalmente al modo por duracion fija y mantiene la redundancia por switches y `safety trip`.
4. El valor operativo persistido debe ser la medicion real final del encoder despues del retroceso.
5. La recalibracion automatica debe encolar una alarma usando el sistema actual de alarmas y reintentos XBee.
6. La calibracion manual no debe encolar alarmas.

## 10. Recomendacion base

La recomendacion tecnica base para implementacion es:

- usar el CLI existente `motor_control.py` con flags nuevas;
- introducir un lock distribuido de motor;
- mantener duraciones actuales como timeout de seguridad, no como criterio principal de posicionamiento;
- agregar un daemon/contenedor propio para recalibracion, en lugar de un segundo Celery beat;
- almacenar tanto la intencion (`TRAVEL_REQUESTED_*`) como el resultado real (`PARK_*`) en `runtime.json`;
- reutilizar `raise_alarm` + `xbee-agent` para anunciar la recalibracion automatica exitosa.

---

Proximo paso sugerido: implementar por fases segun este RFC aprobado.
