# RFC: Confirmación y reintentos de transferencia de imágenes por XBee (ARU ↔ Adam)

- Fecha: 2026-01-12
- Estado: Borrador
- Alcance: Contrato XBee (Adam emisor + ARU receptor) y persistencia en PostgreSQL

## 1. Contexto
Hoy el flujo es:
- Adam envía `image_capture` (metadatos) y luego un stream `image_start` → `image_chunk*` → `image_end` vía XBee.
- ARU reensambla la imagen y escribe un archivo temporal `*.avif.partial` (o el formato configurado); si valida integridad, lo renombra al archivo final.
- Adam solo espera un ACK por mensaje/chunk (`ACK\n` o `{"ack":1}`), pero ese ACK no expresa si la imagen quedó completa.

## 2. Problema
- Si faltan chunks, `image_end` llega pero la verificación falla: ARU conserva `*.partial`, sin una señal explícita para que Adam reenvíe.
- Si no llega `image_start`/`image_end` (o no llega nada), no existe confirmación de recepción “end-to-end” ni una política de reintentos controlada.
- Se requiere un parámetro consultable en base de datos para saber si ARU recibió correctamente la imagen asociada a `capture_id`.

## 3. Objetivos
- ARU debe responder explícitamente **OK** cuando una imagen llega completa e íntegra, y **NOK** cuando llega incompleta/corrupta.
- Adam debe reintentar el envío si:
  - recibe **NOK**, o
  - no recibe ninguna confirmación (timeout),
  usando una espera de **2 minutos** y un máximo de **3 intentos** totales.
- Persistir un estado consultable por `capture_id` en PostgreSQL (éxito/fracaso + motivo).

## 4. No objetivos
- Cambiar el transporte (seguir en “transparent mode”).
- Implementar retransmisión selectiva por chunk (NACK por índice) en esta fase.
- Implementar cifrado extremo a extremo.

## 5. Propuesta

### 5.1 Resultado final como ACK JSON enriquecido (image_end)
Para no introducir un canal paralelo y mantener compatibilidad con el `wait_for_ack` actual, se propone que **solo para `image_end`** ARU responda con un ACK JSON que incluya el resultado de integridad.

Ejemplo OK:
```json
{"ack":1,"kind":"image_end","capture_id":"<uuid>","variant":"thumbnail","image_ok":1,"reason":null,"received_bytes":1234,"expected_bytes":1234,"sha256":"<calculado>","expected_sha256":"<esperado>","attempt":1,"max_attempts":3}
```

Ejemplo NOK (sha mismatch):
```json
{"ack":1,"kind":"image_end","capture_id":"<uuid>","variant":"thumbnail","image_ok":0,"reason":"sha256_mismatch","received_bytes":1200,"expected_bytes":1234,"sha256":"<calculado>","expected_sha256":"<esperado>","attempt":1,"max_attempts":3}
```

Notas:
- `ack=1` mantiene el significado actual: “ARU procesó el `image_end`”.
- `image_ok` define el resultado final (lo que hoy queda implícito en `*.partial` vs renombrado a final).
- `reason` es un código estable para automatizar reintentos y facilitar troubleshooting.

### 5.2 Campos adicionales recomendados en los mensajes de imagen
Para correlación de intentos y trazabilidad:
- Añadir `attempt` (1..3) en `data` de `image_capture`, `image_start`, `image_chunk`, `image_end`.
- ARU debe propagar `attempt` en el ACK enriquecido de `image_end`.

### 5.3 Comportamiento propuesto en ARU (receptor)
Cambios esperados:
- Al finalizar `image_end`:
  - Determinar `image_ok` según `bytes_total` y `payload_sha256` (ya existe verificación).
  - Si `image_ok=1`: renombrar `*.partial` al nombre final (comportamiento actual).
  - Si `image_ok=0`: conservar `*.partial` (comportamiento actual).
  - En ambos casos: responder el ACK JSON enriquecido del punto 5.1.
- (Opcional recomendado) Timeout de stream para evitar archivos/handles abiertos si no llega `image_end`:
  - Config: `ARU_IMAGE_STREAM_IDLE_TIMEOUT_SEC=120` (default 120s).
  - Si expira: cerrar handle, conservar `*.partial` y emitir un “receipt” equivalente (por ejemplo como ACK JSON al próximo evento relevante, o como mensaje `{"ack":1,"kind":"image_timeout",...}` si se define un tipo aparte).

### 5.4 Comportamiento propuesto en Adam (emisor): reintentos 2 min / máx 3
Cambios esperados:
- Considerar el ACK enriquecido de `image_end` como **confirmación obligatoria** para marcar una captura como recibida.
- Algoritmo de reintentos:
  1) Enviar `image_capture` + esperar ACK normal.
  2) Enviar stream `image_start/chunk/end`.
  3) Leer el ACK de `image_end`:
     - Si es JSON con `image_ok=1` → éxito.
     - Si es JSON con `image_ok=0` → reintento.
     - Si no llega dentro del timeout configurado → reintento.
     - (Fallback recomendado si comparten PostgreSQL) Si no llega por serial pero ARU inserta el receipt en DB, consultar `adam_messages` (`msg_type='image_receipt'`, `source='aru'`, `data.capture_id=<uuid>`, `data.variant=<variant>`) antes de concluir `receipt_timeout`.
  4) Reintentar luego de 120s, hasta 3 intentos totales.

Implementación sugerida:
- En `adam.tasks.xbee.send_image_capture` usar `Celery.retry(countdown=120, max_retries=2)` para garantizar máximo 3 ejecuciones (1 inicial + 2 reintentos).
- Incluir `attempt` igual a `image_captures.xbee_attempts` en los mensajes enviados.

### 5.5 Persistencia en PostgreSQL (parámetro de “llegó OK a ARU”)
Este repo ya dispone de campos útiles en `image_captures`:
- `xbee_confirmed` (boolean)
- `xbee_status` (varchar)
- `xbee_attempts` (int)
- `xbee_last_error` (text)

Propuesta de semántica (cambio funcional):
- `xbee_confirmed=true` **solo** cuando Adam recibe `image_ok=1` desde ARU.
- `xbee_status` valores sugeridos:
  - `pending` / `sending` (existentes)
  - `sent` (enviado por serial, sin confirmación final)
  - `confirmed` (ARU confirmó integridad)
  - `failed` (agotó reintentos o recibió `image_ok=0` en el último intento)
- `xbee_last_error` guardar `reason` (por ejemplo `sha256_mismatch`, `bytes_incomplete`, `receipt_timeout`).

Opcional (auditoría): tabla `xbee_image_receipts` para almacenar cada receipt por intento (capture_id, attempt, status, reason, bytes, sha, timestamps).

## 6. Compatibilidad y rollout
- ARU puede mantener `ACK\n` para `image_capture/image_start/image_chunk` y emitir JSON enriquecido solo en `image_end`.
- Adam debe aceptar:
  - ACK texto/JSON simple (comportamiento actual), y
  - ACK JSON enriquecido (nuevo), priorizando `image_ok` cuando exista.

## 7. Criterios de aceptación
- Si ARU recibe la imagen completa:
  - El archivo final existe (no `*.partial`).
  - ARU responde `image_ok=1`.
  - `image_captures.xbee_confirmed=true` y `xbee_status=confirmed`.
- Si ARU recibe la imagen incompleta/corrupta:
  - Existe `*.partial`.
  - ARU responde `image_ok=0` con `reason`.
  - Adam reintenta (120s) hasta 3 intentos; si no se recupera, `xbee_status=failed` y `xbee_confirmed=false`.
- Si ARU no recibe nada (no hay receipt):
  - Adam reintenta (120s) hasta 3 intentos.
  - Al agotar, marca `xbee_status=failed`, `xbee_last_error=receipt_timeout`.

## 8. Riesgos y mitigaciones
- Duplicados por reintentos: hacer idempotente por `capture_id` (si ya existe el archivo final, ARU puede responder `image_ok=1` sin reescribir).
- Respuestas no consumidas en serial: Adam debe siempre leer el ACK de `image_end` (aunque falle) para no contaminar el siguiente envío.
- Transferencias largas: parametrizar timeouts (ACK/receipt) y documentar que “2 minutos” es el delay entre intentos, no necesariamente el timeout por ACK.

## 9. Preguntas abiertas
- ¿El reintento tras `image_ok=0` debe ser inmediato o siempre con 120s?
- ¿Se confirma `thumbnail` y `full` de manera independiente (`variant`) o se considera una sola confirmación por `capture_id`?
- ¿Se requiere que ARU persista auditoría de receipts (tabla adicional) o basta con `image_captures`?
