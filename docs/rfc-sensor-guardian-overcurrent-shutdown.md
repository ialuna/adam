# RFC: Contenedor guardian de sensores para sobrecorriente y detención segura de captura/motor

- Fecha: 2026-03-20
- Estado: Implementado (fase 1)
- Alcance: Adam (`docker-compose`, CLI/servicio de sensores, configuración fija por `.env`, latch runtime, flujo de captura y API de motor)

## 1. Contexto
La composición actual tiene estos servicios principales:

- `adam`: expone la API FastAPI, controla cámara y también el motor.
- `celery`: programa y ejecuta la secuencia de captura, llamando al API de `adam`.
- `xbee-agent`: despacho de eventos por XBee.

Hoy no existe un servicio dedicado que monitoree continuamente la corriente y el voltaje del sistema. Tampoco existe un mecanismo centralizado para disparar una parada de seguridad por sobrecorriente.

La base técnica ya validada para leer sensores es el CLI [sensor_monitor.py](/home/id/cameraproyect/prueba/adam/src/adam/cli/sensor_monitor.py#L1), que usa:

- [ADS1115Reader](/home/id/cameraproyect/prueba/adam/src/adam/sensors/ads1115.py#L53)
- [ElectrolysisSensorSuite](/home/id/cameraproyect/prueba/adam/src/adam/sensors/service.py#L48)

Por lo tanto, el guardian debe construirse sobre ese mismo flujo, no sobre una implementación separada del acceso al ADC.

## 2. Estado actual del sistema
### 2.1 Topología Docker actual
En [docker-compose.yml](/home/id/cameraproyect/prueba/adam/.docker/docker-compose.yml#L1):

- `celery` usa `network_mode: host`, depende de `adam`, `redis` y `postgres`, y hoy tiene acceso a `/dev/gpiochip0`.
- `adam` corre como API principal y expone el puerto `8076`.
- `adam` y `celery` comparten el volumen `../src/adam/config:/app/src/adam/config`, donde vive `runtime.json`.

### 2.2 Flujo funcional actual
En [capture.py](/home/id/cameraproyect/prueba/adam/src/adam/tasks/capture.py#L1017):

1. `capture_tick` encola `capture_single_image`.
2. `capture_single_image` consulta el estado de cámara en `adam`.
3. `capture_single_image` activa el motor llamando `POST /api/motor/forward`.
4. espera
5. toma foto llamando `GET /api/camera/still`
6. espera
7. activa el retroceso llamando `POST /api/motor/backward`

### 2.3 Observación clave
El motor no vive en un contenedor aparte. La API y el motor comparten el servicio `adam`.

Por eso, “detener el contenedor del motor” en la práctica significa detener `adam`, lo que además apaga:

- API HTTP
- control de cámara
- endpoint de stop del motor

## 3. Problema a resolver
Se requiere un mecanismo que:

- monitoree voltaje y corriente de forma continua
- detecte sobrecorriente por umbral configurable
- detenga de inmediato la operación motriz
- evite nuevas capturas y nuevos movimientos
- deje trazabilidad del evento

## 4. Objetivos
- Añadir un servicio Docker dedicado al monitoreo continuo de sensores.
- Introducir una condición de seguridad compartida entre servicios.
- Permitir detener el motor en caliente al exceder corriente.
- Bloquear nuevas capturas y nuevos comandos de motor después de un trip.
- Registrar una alarma del evento de seguridad.

## 5. No objetivos
- Reemplazar la lógica actual de captura con otro orquestador.
- Implementar todavía cierre automático de Docker por voltaje.
- Implementar PID o control de electrólisis completo.
- Resolver todavía la persistencia automática de calibración del ACS712.

## 6. Análisis de opciones
### 6.1 Opción A: detener contenedores con Docker socket
Se crea un contenedor monitor que monta `/var/run/docker.sock` y usa la API de Docker para detener:

- `celery`
- `adam`

Ventajas:

- coincide de forma literal con “detener contenedores”

Desventajas:

- requiere dar al contenedor control del daemon Docker
- aumenta la superficie de riesgo operacional
- si se detiene `adam` demasiado pronto, se pierde el endpoint `POST /api/motor/stop`
- una tarea de captura ya en curso puede quedar en estado intermedio
- complica el reinicio y la recuperación

### 6.2 Opción B: safety latch compartido, stop de motor y bloqueo lógico
Se crea un contenedor monitor que, al dispararse el umbral:

1. llama `POST /api/motor/stop`
2. activa un flag de seguridad compartido en `runtime.json`
3. registra una alarma
4. impide nuevas capturas y nuevos movimientos desde `celery` y `adam`

Ventajas:

- no necesita Docker socket
- permite detener el motor con el API viva
- preserva observabilidad y capacidad de reset
- evita nuevos comandos incluso si los contenedores siguen arriba
- reduce el riesgo de dejar hardware a medio ciclo

Desventajas:

- no “mata” contenedores en sentido literal
- requiere cambios coordinados en `capture.py`, `motor.py` y en la persistencia compartida del latch

### 6.3 Recomendación
Implementar primero la **Opción B**.

Es la opción más segura para el hardware y la más consistente con la arquitectura actual. Si luego se quiere además apagar contenedores, eso puede agregarse como segunda fase opcional una vez que exista el latch de seguridad.

## 7. Propuesta de diseño
### 7.0 Base de implementación
El guardian debe reutilizar exactamente el stack probado por el CLI [sensor_monitor.py](/home/id/cameraproyect/prueba/adam/src/adam/cli/sensor_monitor.py#L1):

1. `sensor_monitor.py`
2. `ElectrolysisSensorSuite`
3. `ADS1115Reader`

Esto evita duplicar lógica de hardware y garantiza que la lectura en Docker siga el mismo camino que la lectura manual fuera de Docker.

### 7.1 Nuevo servicio Docker
Agregar un servicio, por ejemplo `sensor-guardian`, al compose.

Responsabilidades:

- ejecutar el mismo CLI de sensores en modo guardian
- leer corriente y voltaje continuamente desde `ADS1115` usando el stack ya validado por el CLI
- aplicar umbral de sobrecorriente
- disparar el trip de seguridad

Requisitos del contenedor:

- acceso a `/dev/i2c-1`
- acceso al `gpiochip` que Blinka/lgpio use para inicializar `board/busio`
- en Raspberry Pi 5, correr con privilegios suficientes para que `lgpio.gpiochip_open(...)` funcione dentro del contenedor
- volumen compartido de config: `../src/adam/config:/app/src/adam/config`
- acceso a Redis/Postgres si va a encolar alarmas
- conectividad HTTP hacia `adam`

### 7.2 Nuevo estado runtime de seguridad
Mantener en `runtime.json` el latch y la metadata del trip, y permitir override puntual de algunos parametros del guardian:

- `SAFETY_CURRENT_LIMIT_A`
- `SAFETY_GUARDIAN_TRIGGER_COUNT`

Metadata/latch minima del trip:

- `SAFETY_TRIP_ACTIVE`
- `SAFETY_TRIP_REASON`
- `SAFETY_TRIP_SOURCE`
- `SAFETY_TRIP_AT`

Recomendación:

- `SAFETY_TRIP_ACTIVE` debe ser un latch
- una vez activado, no se limpia solo
- el reset debe ser manual
- `SAFETY_CURRENT_LIMIT_A` y `SAFETY_GUARDIAN_TRIGGER_COUNT` pueden vivir en `.env` como base y en `runtime.json` como override
- `SAFETY_GUARDIAN_POLL_SEC` y `SAFETY_GUARDIAN_ALARM_ENABLED` deben seguir fijos en `.env`

### 7.3 Cambios en el contenedor guardian
El guardian debe:

1. reutilizar `sensor_monitor.py` en modo guardian
2. leer snapshot de sensores desde `ElectrolysisSensorSuite`
3. usar `ADS1115Reader` como backend único del ADC
4. comparar `snapshot.current` contra `SAFETY_CURRENT_LIMIT_A` resuelto desde `runtime.json` o `.env`
5. exigir `N` muestras consecutivas para evitar ruido
6. al disparar:
   - marcar `SAFETY_TRIP_ACTIVE=true`
   - guardar motivo/valor medido
   - llamar `POST /api/motor/stop`
   - registrar alarma

No debe existir una segunda implementación del acceso a sensores fuera del stack del CLI.

También conviene aplicar:

- cooldown local para no spamear alarmas
- histeresis simple o conteo de muestras consecutivas

### 7.4 Cambios en la tarea de captura
En [capture.py](/home/id/cameraproyect/prueba/adam/src/adam/tasks/capture.py#L1017), `capture_single_image` debe consultar el latch de seguridad en puntos seguros:

- antes del avance
- después del avance
- antes de capturar la foto
- antes del retroceso

Si el latch está activo:

- ejecutar `trigger_motor_stop(host)` por seguridad
- abortar la secuencia restante
- registrar en logs que la captura fue omitida por safety trip

En `capture_tick`, si el latch está activo:

- no debe encolar nuevas capturas

### 7.5 Cambios en la API de motor
En [motor.py](/home/id/cameraproyect/prueba/adam/src/adam/motor/motor.py#L148), los endpoints:

- `/api/motor/forward`
- `/api/motor/backward`

deben rechazar nuevos movimientos si `SAFETY_TRIP_ACTIVE=true`.

El endpoint `/api/motor/stop` debe seguir permitido.

### 7.6 Alarmas
El guardian debe levantar una alarma usando el flujo ya existente en [alarms.py](/home/id/cameraproyect/prueba/adam/src/adam/tasks/alarms.py#L78), con metadata como:

- corriente medida
- voltaje medido
- umbral configurado
- timestamp
- servicio origen: `sensor-guardian`

## 8. Comportamiento esperado
### 8.1 Caso normal
- guardian monitorea
- no hay trip
- `celery` sigue programando capturas
- `adam` sigue aceptando comandos de motor

### 8.2 Caso de sobrecorriente
- guardian detecta exceso de corriente
- trip de seguridad se activa
- motor se detiene vía API
- capturas futuras quedan bloqueadas
- nuevas órdenes de motor quedan rechazadas
- se registra alarma

### 8.3 Recuperación
Recuperación recomendada:

1. inspección manual del hardware
2. corrección de causa raíz
3. reset manual del latch
4. reanudación del flujo

## 9. Configuración propuesta
Configuración base sugerida en `.env`:

- `SAFETY_CURRENT_LIMIT_A`
- `SAFETY_GUARDIAN_POLL_SEC`
- `SAFETY_GUARDIAN_TRIGGER_COUNT`
- `SAFETY_GUARDIAN_ALARM_ENABLED`

Overrides permitidos en `runtime.json`:

- `SAFETY_CURRENT_LIMIT_A`
- `SAFETY_GUARDIAN_TRIGGER_COUNT`

Estado dinámico persistido en `runtime.json`:

- `SAFETY_TRIP_ACTIVE`
- `SAFETY_TRIP_REASON`
- `SAFETY_TRIP_SOURCE`
- `SAFETY_TRIP_AT`

Si se desea soportar stop real de contenedores en una fase posterior:

- `SAFETY_DOCKER_STOP_ENABLED`
- `SAFETY_DOCKER_TARGETS=celery,adam`

## 10. Riesgos y tradeoffs
- El latch de seguridad requiere cambios en más de un módulo.
- Si solo se detiene `celery` pero no existe latch, una captura ya en curso puede continuar.
- Si se detiene `adam` antes de enviar `motor/stop`, el motor podría no pararse de forma controlada.
- Dar acceso a Docker socket al contenedor guardian no es recomendable como primera fase.

## 11. Implementación sugerida por fases
### Fase 1
- Crear `sensor-guardian`
- añadir umbral de corriente y polling
- trip por runtime latch
- stop de motor por API
- bloqueo de capturas nuevas
- rechazo de nuevos comandos de motor
- alarma por sobrecorriente

### Fase 2
- endpoint/API o CLI para reset del trip
- persistencia de último snapshot / status

### Fase 3 opcional
- soporte de stop real de contenedores vía Docker socket

## 12. Estado implementado
Quedó implementado en esta primera fase:

- servicio `sensor-guardian` en [docker-compose.yml](/home/id/cameraproyect/prueba/adam/.docker/docker-compose.yml#L1)
- modo guardian dentro de [sensor_monitor.py](/home/id/cameraproyect/prueba/adam/src/adam/cli/sensor_monitor.py#L1)
- alias `adamguardian` apuntando al mismo CLI en [pyproject.toml](/home/id/cameraproyect/prueba/adam/pyproject.toml#L1)
- latch compartido y helpers de trip/reset en [safety.py](/home/id/cameraproyect/prueba/adam/src/adam/safety.py#L1)
- configuración base del guardian por `.env` (`SAFETY_CURRENT_LIMIT_A`, `SAFETY_GUARDIAN_*`)
- overrides runtime para `SAFETY_CURRENT_LIMIT_A` y `SAFETY_GUARDIAN_TRIGGER_COUNT`, y persistencia del latch `SAFETY_TRIP_*` en [runtime_config.py](/home/id/cameraproyect/prueba/adam/src/adam/runtime_config.py#L1)
- bloqueo de nuevas capturas y abortos seguros en [capture.py](/home/id/cameraproyect/prueba/adam/src/adam/tasks/capture.py#L1)
- rechazo de `forward/backward` con `stop` aún permitido en [motor.py](/home/id/cameraproyect/prueba/adam/src/adam/motor/motor.py#L1)
- estado y reset manual por API en [routes.py](/home/id/cameraproyect/prueba/adam/src/adam/routes.py#L1)

Detalles operativos:

- el contenedor guardian usa el mismo CLI `sensor_monitor.py` en modo `--guardian`
- la lectura del ADC se hace únicamente vía `ADS1115Reader`
- en Docker se requiere acceso de hardware suficiente para que Blinka abra `gpiochip`; por eso `sensor-guardian` corre con `privileged: true`
- el trip se dispara por sobrecorriente usando el valor absoluto de `snapshot.current`
- el umbral de sobrecorriente para esta instalación quedó en `3.0A`
- `SAFETY_CURRENT_LIMIT_A` y `SAFETY_GUARDIAN_TRIGGER_COUNT` pueden venir de `.env` o de `runtime.json`
- `SAFETY_GUARDIAN_POLL_SEC` y `SAFETY_GUARDIAN_ALARM_ENABLED` se fijan al desplegar en `.env`
- la metadata numerica del evento viaja en la alarma del guardian; `runtime.json` guarda solo el latch minimo del trip
- el latch es manual: no se rearma solo
- el reset manual quedó disponible por `POST /api/safety/reset`

## 13. Decisiones abiertas
- ¿Quieres detener contenedores de forma literal en una segunda fase, o basta con mantener el bloqueo lógico como mecanismo definitivo?

## 13. Recomendación final
Implementar **primero**:

- `sensor-guardian`
- `SAFETY_TRIP_ACTIVE`
- stop de motor vía API
- bloqueo lógico de captura y motor

No recomiendo empezar por detener `adam`/`celery` con Docker socket. En esta arquitectura, el bloqueo coordinado es más seguro y más fácil de recuperar.
