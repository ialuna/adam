# RFC: msg_id en mensajes XBee (Adam -> ARU)

- Fecha: 2026-02-03
- Estado: Borrador
- Alcance: Adam (emisor) y contrato con ARU (receptor)

## 1. Contexto
ARU usa un `msg_id` para deduplicar mensajes y asociar ACKs. En el receptor
se extrae el id desde los campos top-level `id`, `msg_id` o `msgId`, y se
registra en la tabla `message_ids` para evitar reprocesamiento.

En Adam, los mensajes XBee actuales solo incluyen el envelope:
`{mac, ts, type, data}`. No se envia `msg_id`, lo que impide la deduplicacion
en ARU y rompe la correlacion de ACKs por id.

## 2. Objetivos
- Enviar un `msg_id` top-level en **todos** los mensajes XBee emitidos por Adam.
- Usar ids **estables** por mensaje logico para soportar reintentos sin duplicar.
- Mantener compatibilidad con el formato actual (JSON por linea).

## 3. No objetivos
- Cambiar el transporte (se mantiene XBee en modo transparente).
- Modificar ARU (solo se adapta el emisor Adam).
- Introducir almacenamiento adicional solo para msg_id.

## 4. Propuesta de diseno
### 4.1 Envelope actualizado
Agregar `id` como campo top-level:
```json
{
  "id": "adam:.../uuid/...",
  "mac": "AA:BB:CC:DD:EE:FF",
  "ts": 1734970000123,
  "type": "image_capture",
  "data": { ... }
}
```
Se usa `id` (no `msg_id`) porque ARU ya lo soporta y lo devuelve en ACK.

### 4.2 Estrategia de generacion (estable por mensaje logico)
El `msg_id` debe ser deterministico cuando exista un id de negocio:

- `image_capture`: `capture_id`
- `image_start`: `{capture_id}:start:{variant}`
- `image_chunk`: `{capture_id}:chunk:{variant}:{idx}`
- `image_end`: `{capture_id}:end:{variant}`
- `alarma`: `alarm_id`
- `config_update_ack`: `update_id` (si existe)

Si no existe un id logico, usar un UUID v4 como fallback.

### 4.3 Reintentos
Los reintentos deben **reusar** el mismo `msg_id` para permitir deduplicacion
en ARU cuando el primer envio se procese pero el ACK se pierda.

## 5. Cambios planeados en Adam
1. Extender `XBeeSender.send_message(...)` para aceptar `msg_id` opcional y
   serializarlo como `id` top-level.
2. Generar `msg_id` estable en los call-sites:
   - `send_image_capture_with_sender` y transferencias de imagen.
   - `send_alarm_with_sender`.
   - `config_update_ack` en `xbee/agent.py`.
3. Actualizar el script de prueba `src/adam/test/xbeeConection/sender.py`
   para permitir `--id` y/o autogenerar `msg_id`.
4. Documentar el nuevo campo en RFCs y README (si aplica).

## 6. Compatibilidad
- ARU ya acepta `id` (ademas de `msg_id`/`msgId`), por lo que el cambio es
  retrocompatible.
- Emisores antiguos seguiran funcionando, pero sin deduplicacion.

## 7. Criterios de aceptacion
- Todo mensaje XBee de Adam incluye `id` top-level.
- `alarma` e `image_capture` reusan el mismo `msg_id` en reintentos.
- ARU responde ACK con `id` para mensajes no-imagen (segun su logica actual).

## 8. Riesgos y mitigaciones
- **Colisiones de id**: usar ids de negocio o UUID v4.
- **Cambios futuros en ARU**: mantener el campo `id` top-level.

## 9. Preguntas abiertas
- Se requiere un prefijo estandar para `msg_id` (ej: `adam:`)?
- Debemos persistir `msg_id` en DB para auditoria en Adam?
