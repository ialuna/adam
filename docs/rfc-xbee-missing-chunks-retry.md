# RFC: Reenvio selectivo de chunks de imagen hacia ARU

- Fecha: 2026-03-19
- Estado: Implementado
- Alcance: Adam como emisor XBee, compatible con el protocolo documentado en `src/adam/tmp/ARU/aru/docs/adam_image_retry_protocol.md`

## 1. Contexto
ARU ya soporta mantener abierto el stream de imagen cuando detecta faltantes y responde en el `image_receipt` de `image_end` una lista `missing_chunks`.

Con esta extension, ADAM ademas envia un `chunk_crc32` por cada `image_chunk` y ARU puede responder `corrupt_chunks` cuando el indice llego pero el payload no coincide.

Como endurecimiento adicional, ADAM ahora repite `filename`, `relative_path` y `captured_at` en `image_start` para que ARU no caiga al fallback `capture_id.avif` cuando el `image_capture` inicial se pierde o llega corrupto.

Antes de este cambio, ADAM trataba cualquier `image_ok=0` como fallo final del intento actual y dejaba la captura en `pending` para reenviar la imagen completa más tarde.

## 2. Comportamiento implementado
ADAM ahora hace lo siguiente dentro de la misma transferencia:

1. Envía `image_start`.
2. Envía todos los `image_chunk`.
3. Envía `image_end`.
4. Si ARU responde `image_ok=0` con `missing_chunks` y/o `corrupt_chunks`, ADAM reenvía solo la union de esos índices.
5. Luego envía nuevamente `image_end`.
6. Si después del reenvío selectivo ARU responde `sha256_mismatch` o `bytes_incomplete` sin índices de reintento, ADAM reinicia el stream completo dentro del mismo intento.
7. Repite el ciclo hasta recibir `image_ok=1` o agotar el máximo de rondas selectivas / reinicio completo.

## 3. Detalles de implementación
- `src/adam/xbee/sender.py`
  - anuncia `chunk_checksum_alg=crc32` en `image_start`
  - envía `chunk_crc32` por cada `image_chunk`
  - parsea `missing_chunks` y `corrupt_chunks` desde el receipt de `image_end`
  - reenvía únicamente la union de los chunks faltantes/corruptos
  - si ya no faltan chunks pero la imagen sigue corrupta, reinicia el stream completo una vez dentro del mismo intento
  - soporta el flujo tanto para `payload_bytes` como para `file_path`
- `src/adam/tasks/xbee.py`
  - conserva el fallback por DB (`adam_messages.msg_type='image_receipt'`)
  - si el receipt no llega por serial pero sí existe en DB, reutiliza ese receipt para continuar el reenvío selectivo con `missing_chunks` y `corrupt_chunks`

## 4. Compatibilidad
- Si ARU responde `image_ok=1`, el flujo termina igual que antes.
- Si ARU responde `image_ok=0` sin `missing_chunks` ni `corrupt_chunks`, ADAM mantiene el fallback por reinicio completo o deja el intento como fallido/pending según corresponda.
- El control de intentos globales por captura no se elimina; el reenvío selectivo es una optimización dentro del intento activo.

## 5. Verificación
- `./.venv/bin/python -m py_compile src/adam/xbee/sender.py src/adam/tasks/xbee.py src/adam/test/test_xbee_sender_selective_retry.py`
- `PYTHONPATH=src ./.venv/bin/python -m unittest src.adam.test.test_xbee_sender_selective_retry`
- `PYTHONPATH=src ./.venv/bin/python -m unittest src.adam.test.test_xbee_config_runtime`
