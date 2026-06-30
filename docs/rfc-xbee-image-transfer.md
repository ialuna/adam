# RFC: Envío de capturas por XBee (MAC + fecha + imagen)

- Fecha: 2025-12-23
- Estado: Borrador
- Alcance: Adam (Raspberry Pi) como **emisor**; contrato de mensajes para receptor XBee

## 1. Contexto
El proyecto Adam actualmente:
- Toma una foto cada cierto tiempo (Celery task `adam.tasks.capture.capture_single_image`).
- Guarda el JPEG en filesystem y registra metadatos en Postgres (`image_captures`).
- Controla un motor y realiza otras acciones alrededor de la captura.

Ya existe un script funcional para enviar mensajes por XBee en modo transparente:
`src/adam/test/xbeeConection/sender.py`

Ejemplo vigente:
`python3 src/adam/test/xbeeConection/sender.py --mac auto --type heartbeat --data '{"temp":25.4,"do":7.1,"type":"adam"}' --count 0 --interval 5 --wait-ack --ack-timeout 5`

Se requiere extender Adam para que **cuando una foto se capture y se guarde en DB**, también se envíe por XBee:
- MAC de la Raspberry
- Fecha/hora de la captura
- La imagen (si es viable), o una recomendación alternativa

## 2. Objetivos
- Enviar automáticamente un evento `image_capture` por XBee por cada registro nuevo en `image_captures`.
- Incluir identificación del emisor (MAC), timestamp y campos de correlación con la DB (id/hash/ruta).
- Definir un protocolo robusto para enviar imagen **solo si es razonable** para el enlace XBee.
- Mantener la compatibilidad con el formato actual del script (JSON por línea con `mac`, `ts`, `type`, `data`).

## 3. No objetivos
- Reemplazar el método de transporte (no migrar a XBee API mode por ahora).
- Guardar blobs de imagen en Postgres.
- Implementar cifrado extremo a extremo (se evaluará como mejora).
- Resolver completamente el “lado receptor” (se define contrato, pero la implementación puede ir en una fase posterior).

## 4. Restricciones y consideraciones (por qué **no** siempre base64 completo)
### 4.1 Throughput realista del enlace
En modo transparente serial, el cuello de botella suele ser el baudrate y el enlace RF.

Ejemplo ilustrativo:
- JPEG “full” de 1.5 MB → (si se envía como bytes crudos) sigue siendo 1.5 MB.
- A 9600 baud (~960 bytes/s efectivos aprox.), 1.5 MB tarda ~26 minutos sin contar overhead/ACK/reintentos.
- A 115200 baud (~11 kB/s efectivos), 1.5 MB tarda ~2.3 minutos.

Conclusión: incluso sin base64, **enviar la imagen completa por XBee de forma periódica no es viable** si se capturan imágenes frecuentemente.

### 4.2 Recomendación
- **Siempre enviar metadatos** (MAC + fecha + hash + ruta/id).
- Enviar **thumbnail JPEG** (reducido) en chunks de bytes crudos, por defecto.
- Permitir “full image” solo bajo configuración explícita (y/o disparo manual), asumiendo baja frecuencia y mayor tiempo.

## 5. Propuesta de diseño (alto nivel)
1. Al finalizar la captura y persistencia de `image_captures`, disparar un envío por XBee (idealmente asíncrono para no bloquear la captura).
2. Enviar primero un mensaje `image_capture` con metadatos y referencias.
3. Si `ARU_XBEE_IMAGE_MODE != none`, enviar la imagen como:
   - `thumbnail` (recomendado): resize + JPEG calidad menor
   - `full` (opcional): bytes del JPEG original
4. Para la imagen usar mensajes chunked con `image_start` + `image_chunk` + `image_end`.
5. ACK opcional por mensaje (`--wait-ack`) usando el mecanismo ya probado en `sender.py`.

## 6. Contrato de mensajes (JSON por línea)
El emisor seguirá el envelope del script existente:
```json
{
  "mac": "AA:BB:CC:DD:EE:FF",
  "ts": 1734970000123,
  "type": "image_capture",
  "data": { ... }
}
```

### 6.1 `type=image_capture` (metadatos)
Propósito: notificar que existe una nueva captura persistida.

Campos en `data` (propuestos):
- `project`: identificador lógico del proyecto/emisor (ej: `adam`).
- `capture_id`: UUID del registro `image_captures.id` (si se expone desde el insert).
- `captured_at`: ISO8601 con offset, usando la zona configurada en el emisor (ej: `2025-12-23T10:00:00-05:00`). Recomendado: `America/Guayaquil`.
- `filename`: nombre del JPEG.
- `sha256`: checksum del JPEG (integridad/deduplicación).
- `media_attributes`: `{ "width": W, "height": H }` si está disponible.
- `capture_metadata`: JSON con metadata operativa (motor, quality, etc.), si aplica (sanitizado: no incluye `host`, `device_id`, `firmware_version`).

### 6.2 Transferencia de imagen (opcional)
Para no depender de “líneas gigantes” y evitar base64, la imagen se transmite como **bytes crudos** (JPEG original o thumbnail) usando framing:
- Las cabeceras viajan como JSON por línea (compatibles con el formato actual).
- El payload binario de cada chunk viaja inmediatamente después de su cabecera, con longitud explícita.

Nota: esto requiere que el receptor implemente un pequeño “state machine” (leer JSON por línea; si llega `image_chunk`, luego leer exactamente `len` bytes binarios). El `sender.py` actual envía texto/JSON; para enviar bytes crudos se implementará un emisor en Adam usando `pyserial.write()` (o se extenderá el script de pruebas).

#### `type=image_start`
Anuncia el inicio del stream.
- `capture_id`
- `variant`: `thumbnail|full`
- `format`: `jpeg|avif`
- `encoding`: `raw`
- `bytes_total`: tamaño del payload binario (bytes)
- `chunk_size`: bytes por chunk (antes de base64)
- `chunks_total`: número total de chunks
- `payload_sha256`: sha256 del payload enviado (thumbnail o full)

#### `type=image_chunk`
Cabecera de un chunk binario. Después de esta línea JSON, el emisor envía **exactamente `len` bytes crudos**.
- `capture_id`
- `idx`: índice 0..N-1
- `total`: N
- `len`: tamaño en bytes del chunk crudo que sigue a la cabecera

#### `type=image_end`
Cierra la transferencia y permite verificación.
- `capture_id`
- `variant`
- `payload_sha256`

### 6.3 ACK
El receptor puede contestar por línea, como ya hace `receiver.py`:
- JSON: `{"ack":1}\n` (recomendado)
- Texto: `ACK\n` (fallback)

El emisor puede:
- No esperar ACK (más rápido, menos confiable).
- Esperar ACK por cada mensaje o por cada chunk (más confiable, más lento).

## 7. Configuración propuesta (env vars)
### 7.1 Serial (existentes)
Reutilizar los nombres del script:
- `ARU_SERIAL_PORT` (default `auto`)
- `ARU_SERIAL_BAUD` (default `9600`)
- `ARU_SERIAL_PARITY` (default `none`)
- `ARU_SERIAL_TIMEOUT` (default `1`)
- `ARU_DEVICE_MAC` / `ARU_MAC` (o usar `--mac auto` equivalente)
- `ARU_TS_MODE` (`boot|epoch`) → recomendado: `epoch` para “fecha” consistente

### 7.2 Integración Adam → XBee (nuevas)
- `ARU_XBEE_ENABLED=0|1` (default `0`)
- `ARU_XBEE_IMAGE_MODE=none|thumbnail|full` (default `thumbnail`)
- `ARU_XBEE_IMAGE_FORMAT=jpeg|avif` (default `jpeg`)
- `ARU_XBEE_THUMB_MAX_SIDE=320` (default `320`)
- `ARU_XBEE_THUMB_QUALITY=60` (default `60`)
- `ARU_XBEE_FULL_QUALITY=60` (default `ARU_XBEE_THUMB_QUALITY`) calidad usada al re-encodear `full` (solo si `format=avif`)
- `ARU_XBEE_AVIF_SPEED=6` (default `6`) 0..10 (0 mejor compresión, más lento)
- `ARU_XBEE_CHUNK_SIZE=1024` (default `1024`) tamaño en bytes por chunk (payload crudo)
- `ARU_XBEE_WAIT_ACK=0|1` (default `0`)
- `ARU_XBEE_ACK_TIMEOUT=5` (default `5` segundos)
- `ARU_XBEE_REQUIRE_ACK=0|1` (default `0`) si `1`, falla el envío al no recibir ACK
- `ARU_XBEE_CHUNK_INTERVAL=0.05` (default `0.05` seg) pausa entre chunks si no hay ACK

### 7.3 Consideraciones al ejecutar en Docker/Compose
Si el emisor corre dentro de un contenedor (por ejemplo el worker Celery), el dispositivo serial **debe existir dentro del contenedor**. En caso contrario:
- `ARU_SERIAL_PORT=auto` no encontrará candidatos (no hay `/dev/ttyUSB*` ni `/dev/serial/by-id/*` dentro del contenedor).
- Abrir `ARU_SERIAL_PORT=/dev/ttyUSB0` fallará con `No such file or directory`.

Ejemplo (docker-compose) para exponer el XBee al contenedor:
```yaml
services:
  celery:
    devices:
      - /dev/ttyUSB0:/dev/ttyUSB0
    environment:
      ARU_SERIAL_PORT: /dev/ttyUSB0
```

Recomendación: si el equipo tiene múltiples adaptadores USB/serial, usar un path estable tipo `/dev/serial/by-id/...` y mapearlo explícitamente al contenedor.

## 8. Integración con el flujo actual (punto de enganche)
Punto único recomendado:
- Al final de `capture_single_image` (una vez guardado el JPEG y creado el registro DB).

Requisito para correlación:
- Obtener del insert el `capture_id` (UUID) y valores derivados (sha256, dimensiones) para incluirlos en el `image_capture`.

Estrategia recomendada para no bloquear captura:
- Enviar por XBee en una tarea separada (Celery) o “fire-and-forget” con manejo de errores.
- Asegurar que un fallo de XBee **no** invalide la captura ni el registro DB.

## 9. Plan de implementación (propuesto)
1. Crear módulo `adam/xbee/` reutilizando la lógica de `src/adam/test/xbeeConection/sender.py` como librería importable.
2. Implementar un helper `send_image_capture_over_xbee(...)` que:
   - Arme `image_capture`.
   - Opcionalmente genere thumbnail (OpenCV ya es dependencia).
   - Envíe `image_start/chunk/end` con chunking + ACK opcional.
3. Añadir una tarea Celery `adam.tasks.xbee.send_image_capture` (reintentos configurables).
4. Actualizar el flujo de captura para:
   - Insertar en DB y obtener `capture_id`.
   - Despachar `send_image_capture` con `absolute_path`, `captured_at`, `sha256`, `media_attributes`.
5. (Fase 2) Extender receptor para reensamblar chunks y persistir thumbnails/full (según necesidades).

## 10. Criterios de aceptación
- Por cada captura nueva:
  - Existe registro en `image_captures`.
  - Se envía un `image_capture` por XBee con `mac` y `captured_at`.
- Si `ARU_XBEE_IMAGE_MODE=thumbnail`:
  - Se envía secuencia `image_start` → `image_chunk*` → `image_end`.
  - El receptor puede reconstruir un JPEG/AVIF y validar `payload_sha256`.
- Un fallo de transmisión no rompe la captura (queda log y/o reintento).

## 11. Riesgos y mitigaciones
- **Tamaño/tiempo de envío**: por defecto thumbnail; full solo bajo configuración.
- **Pérdida de chunks**: habilitar ACK por chunk y/o reintentos; usar `payload_sha256`.
- **Bloqueo del puerto serial**: serial compartido debe ser usado por un único proceso (controlar concurrencia).
- **Carga CPU** al generar thumbnails: limitar tamaño/calidad y usar parámetros conservadores.
- **Privacidad**: evitar enviar `absolute_path` o datos sensibles en `capture_metadata` si el enlace no es seguro.

## 12. Preguntas abiertas
- ¿Dónde vivirá el “receptor” final de estas imágenes: otra Raspberry, una estación base, un servidor?
- ¿Frecuencia objetivo de captura y tamaño aceptable de thumbnail?
- ¿Se requiere confirmación fuerte (ACK obligatorio) o basta best-effort?
- ¿Se requiere compresión adicional o cifrado del payload?
