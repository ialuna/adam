# RFC: Actualización remota de configuración vía XBee + recarga inmediata (sin reinicios)

- Fecha: 2026-01-29
- Estado: Borrador
- Alcance: Adam (Raspberry Pi) como receptor de comandos; Celery como ejecutor de cambios y replanificador de capturas

## 1. Contexto
Hoy el sistema:
- Corre Adam + Celery + Redis + Postgres en Docker Compose.
- Lee configuración desde variables de entorno (cargadas desde `.env` por `env_file`).
- Celery Beat fija el intervalo de captura (`CAPTURE_IMAGES_MINUTES`) al arrancar; cambiarlo requiere recrear el contenedor.
- Envía imágenes por XBee desde tareas Celery, usando un lock de archivo (`ARU_XBEE_LOCK_PATH`) para no solapar envíos.

Se requiere recibir un JSON (por XBee) para **actualizar parámetros** como
`CAPTURE_MOTOR_SPEED`, `CAPTURE_MOTOR_*`, `CAPTURE_IMAGES_MINUTES`, etc., y que los cambios tengan **efecto inmediato**
(sin reiniciar contenedores y sin cortar un ciclo de captura en curso).

Restricción clave: **no mezclar** envío de imagen + recepción de comandos mientras el XBee está ocupado (ACKs, chunks).

## 2. Objetivos
- Recibir comandos remotos por XBee con cambios de configuración (JSON).
- Validar y normalizar valores (tipos y rangos).
- Persistir cambios **dinámicos** en una configuración de runtime (archivo/redis) en el host.
- Aplicar cambios sin reiniciar: replanificar la próxima captura lo antes posible.
- No interrumpir capturas en curso.
- Evitar colisiones con el flujo de envío de imágenes por XBee.

## 3. No objetivos
- Cambiar a XBee “API mode”.
- Actualizar secretos críticos (credenciales DB) vía XBee.
- Interrumpir un ciclo de captura en curso.
- Hacer hot-reload de parámetros **no** whitelisted (solo se recargan los dinámicos).

## 4. Diseño propuesto (recomendado)

### 4.1 Protocolo de mensajes (XBee)
Se mantiene el envelope actual:
```json
{"mac":"AA:BB:CC:DD:EE:FF","ts":1738250000000,"type":"config_update","data":{...}}
```

`type=config_update` (entrante):
```json
{
  "id": "uuid-opcional",
  "params": {
    "CAPTURE_MOTOR_SPEED": 0.7,
    "CAPTURE_IMAGES_MINUTES": 5
  }
}
```

Respuesta (saliente) `type=config_update_ack`:
```json
{
  "id": "uuid-opcional",
  "status": "applied|rejected|busy|pending",
  "errors": ["..."],
  "applied": {"KEY":"VALUE"}
}
```

### 4.2 Dueño único del puerto serial (evitar mezcla)
Recomendación: crear un **xbee-agent** (proceso único) que sea el único dueño del puerto serial y gestione:
- Envíos salientes (imágenes/alarms) desde una cola persistente.
- Lectura de comandos entrantes (config_update).

Esto elimina la mezcla de lectura/escritura en paralelo y hace innecesario el lock actual para concurrencia entre procesos.

**Alternativa mínima** (menos robusta, pero menos cambios):
- Mantener envíos actuales.
- Añadir tarea Celery periódica `listen_xbee_commands` que:
  - Intente adquirir el lock (`ARU_XBEE_LOCK_PATH`).
  - Abra el serial por una ventana corta (ej. 1–2s).
  - Procese comandos disponibles y libere el lock.
  - Si está ocupado → reintentar luego.

### 4.3 Validación y normalización
Se usará **whitelist** de parámetros permitidos (dinámicos):
- `CAPTURE_MOTOR_SPEED` (float 0.0–1.0; si llega 1–100 se interpreta como %/100)
- `CAPTURE_MOTOR_FORWARD_DURATION` (float >= 0)
- `CAPTURE_MOTOR_BACKWARD_DURATION` (float >= 0)
- `CAPTURE_MOTOR_WAIT_AFTER_FORWARD` (float >= 0)
- `CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD` (float >= 0)
- `CAPTURE_IMAGES_MINUTES` (int >= 1)
- `CAPTURE_HEALTH_TIMEOUT_SEC` (float >= 0.1; timeout para /api/health)
- `CAPTURE_REQUEST_TIMEOUT_SEC` (float >= 0.1; timeout para /api/camera/still)

Otros parámetros quedan fuera para evitar riesgos operativos (permanecen estáticos en `.env`).

### 4.4 Persistencia de configuración dinámica (runtime)
En lugar de escribir en `.env`, los parámetros dinámicos se guardan en un archivo de runtime
montado como volumen (ej. `/app/src/adam/config/runtime.json` en el contenedor).
La ruta se controla con `ADAM_RUNTIME_CONFIG_PATH` y en el host vive en
`/home/id/cameraproyect/prueba/adam/src/adam/config/runtime.json`.

Formato sugerido:
```json
{
  "updated_at": "2026-01-29T12:00:00Z",
  "params": {
    "CAPTURE_MOTOR_SPEED": 0.7,
    "CAPTURE_IMAGES_MINUTES": 5
  }
}
```

Proceso de escritura:
1. Leer runtime actual.
2. Aplicar cambios preservando claves conocidas.
3. Escribir a archivo temporal y hacer `rename` atómico.

### 4.5 Aplicación inmediata sin reinicio (Celery)
Problema actual: Celery Beat fija `CAPTURE_IMAGES_MINUTES` al arrancar, por lo que los cambios
no se reflejan hasta recrear el contenedor.

Solución propuesta:
- Cambiar el scheduler a un **tick fijo** (ej. `CAPTURE_SCHEDULER_TICK_SEC=10`).
- Crear tarea periódica `capture_tick` que:
  - Lee la config dinámica (runtime.json).
  - Calcula si corresponde capturar (ej. `last_capture_at + CAPTURE_IMAGES_MINUTES`).
  - Encola `capture_single_image` solo si está “due”.
  - Usa un **lock distribuido** (Redis SETNX con TTL) para evitar duplicados.
- Al recibir `config_update`, luego de escribir runtime.json se dispara
  `capture_tick.delay(reason="config_update")` para replanificar de inmediato.

Regla de replanificación (anclado al momento del cambio):
- El próximo disparo se calcula como `max(last_capture_completed_at, update_received_at) + intervalo`.
- Si hay una captura en curso, no se interrumpe; se replanifica al terminar usando `update_received_at`.

Garantía de “no cortar ciclo”:
- `capture_single_image` usa un **snapshot** de la config al iniciar el task.
- Si llega un update durante la captura, se aplica al siguiente ciclo.

Opciones para `last_capture_at`:
- Consultar la última fila en `image_captures` (DB).
- Mantener un timestamp en Redis y actualizarlo al finalizar cada captura.

### 4.6 Reinicio de Docker (solo si aplica)
- **No** se requiere reinicio para parámetros dinámicos (whitelist).
- Cambios en parámetros **estáticos** de `.env` sí requieren recrear contenedores,
  pero ese flujo queda fuera del alcance del update por XBee.

### 4.7 Concurrencia con XBee
Antes de aplicar cambios:
- Intentar adquirir el lock XBee.
- Si está ocupado, responder `busy` o marcar `pending` y reintentar.
Esto evita mezclar recepción de comandos con envíos de imágenes.

## 5. Cambios propuestos en Docker Compose
- Montar configuración runtime en el contenedor que aplica cambios:
  - `../src/adam/config:/app/src/adam/config` (rw)
- Variables nuevas:
  - `ADAM_RUNTIME_CONFIG_PATH=/app/src/adam/config/runtime.json`
  - `CAPTURE_SCHEDULER_TICK_SEC=10`
- (Opcional) añadir servicio `xbee-agent`.

## 6. Plan de implementación
1. **Protocolo**: definir `type=config_update` y `config_update_ack`.
2. **Listener**:
   - Opción recomendada: servicio `xbee-agent` con loop de lectura y cola para envíos.
   - Alternativa mínima: tarea Celery periódica con lock + ventana corta.
3. **Aplicador de config**:
   - Función `apply_runtime_updates(params)` con whitelist + validación.
   - Escritura atómica de `runtime.json`.
4. **Scheduler dinámico**:
   - `capture_tick` cada `CAPTURE_SCHEDULER_TICK_SEC`.
   - Lock distribuido y cálculo `due` con config dinámica.
   - Trigger inmediato tras `config_update`.
5. **Ack**: responder por XBee con éxito/error.

## 7. Riesgos y mitigaciones
- **Carga por tick**: mantener tick corto pero ligero (solo lectura + cálculo).
- **Duplicados**: lock distribuido y verificación de “due” antes de encolar.
- **Valores inválidos**: whitelist y validación de rangos.
- **Update durante captura**: aplicar al siguiente ciclo (snapshot).
- **Config corrupta**: fallback a valores por defecto y último runtime válido.

## 8. Criterios de aceptación
- Se recibe `config_update` por XBee y se valida.
- `runtime.json` se actualiza con valores normalizados.
- La próxima captura se replanifica **sin reinicio** y ocurre lo antes posible
  (máximo en el próximo tick, y nunca corta una captura en curso).
- No se interrumpen capturas en curso.
- No se mezclan envíos de imágenes con recepción de comandos.
- Se envía `config_update_ack` con `applied|rejected|busy`.

## 9. Preguntas abiertas
- ¿Dónde guardar `last_capture_at`: DB o Redis?
- ¿Disparar replanificación por task (`capture_tick.delay`) o por pub/sub?
- ¿Qué otros parámetros dinámicos deben permitirse (si alguno)?
