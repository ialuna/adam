# RFC: Seleccion de envio por XBee (capturas y alarmas)

- Fecha: 2026-03-13
- Estado: Implementado
- Alcance: Adam (Raspberry Pi) como emisor; configuracion local y runtime para decidir que sale por XBee

## 1. Contexto
Antes de este cambio, el proyecto ya tenia dos controles relacionados con XBee:
- `ARU_XBEE_ENABLED`: apagado/encendido global del subsistema XBee.
- `ARU_XBEE_IMAGE_MODE=none|thumbnail|full`: control de si la captura enviaba imagen o solo metadatos.

Eso no resolvia el requerimiento operativo completo:
- Si se queria apagar solo el envio de capturas, no habia bandera dedicada.
- Si se queria seguir enviando alarmas, pero no fotos, tampoco habia una seleccion explicita.
- El control estaba concentrado en variables de entorno y no existia un endpoint simple para consultarlo o cambiarlo en caliente.

Ademas, el comportamiento deseado no era solamente "enviar imagen o no", sino poder escoger entre:
- no enviar nada por XBee,
- enviar solo alarmas,
- enviar solo capturas,
- enviar capturas sin imagen adjunta,
- enviar capturas con thumbnail o imagen completa.

## 2. Objetivos
- Mantener un switch maestro para habilitar o deshabilitar XBee completo.
- Separar la decision de envio de capturas y alarmas.
- Permitir cambio de configuracion sin reiniciar procesos.
- Exponer el estado efectivo por API para que otra capa (UI, integracion o soporte) pueda consultarlo.
- Hacer que el flujo de reintentos y el agente XBee respeten la misma configuracion efectiva.

## 3. No objetivos
- No se agrega seleccion por captura individual.
- No se cambia el protocolo de transferencia de imagen ya definido en los RFC previos.
- No se reemplaza `.env`; se conserva como fuente de configuracion base.
- No se construye una interfaz web nueva en este RFC; solo se expone la API.

## 4. Diseno implementado

### 4.1 Parametros soportados
Se definieron cuatro parametros efectivos:
- `ARU_XBEE_ENABLED`
  - `0|1`
  - switch maestro
- `ARU_XBEE_SEND_CAPTURES`
  - `0|1`
  - controla si las capturas se encolan y se envian por XBee
- `ARU_XBEE_SEND_ALARMS`
  - `0|1`
  - controla si las alarmas se encolan y se envian por XBee
- `ARU_XBEE_IMAGE_MODE`
  - `none|thumbnail|full`
  - solo aplica cuando `send_captures` esta habilitado

Defaults efectivos:
- `ARU_XBEE_ENABLED`: `0`
- `ARU_XBEE_SEND_CAPTURES`: hereda el valor efectivo de `ARU_XBEE_ENABLED`
- `ARU_XBEE_SEND_ALARMS`: hereda el valor efectivo de `ARU_XBEE_ENABLED`
- `ARU_XBEE_IMAGE_MODE`: `thumbnail`

### 4.2 Precedencia de configuracion
La configuracion efectiva se resuelve asi:
1. valor runtime en `runtime.json`,
2. valor en `.env` / variables de entorno,
3. valor por defecto.

Esto permite:
- dejar una configuracion estable en `.env`,
- aplicar overrides temporales por API o por `config_update`,
- consultar de donde sale cada valor.

### 4.3 Regla del switch maestro
`ARU_XBEE_ENABLED` domina al resto.

Si `ARU_XBEE_ENABLED=0`:
- no se envian capturas,
- no se envian alarmas,
- aunque `ARU_XBEE_SEND_CAPTURES=1`,
- aunque `ARU_XBEE_SEND_ALARMS=1`.

Con esto se evita una configuracion incoherente donde una bandera secundaria "reviva" trafico XBee cuando el sistema maestro esta apagado.

### 4.4 Matriz de comportamiento

Caso 1:
- `ARU_XBEE_ENABLED=0`
Resultado:
- no se envia ninguna captura,
- no se envia ninguna alarma.

Caso 2:
- `ARU_XBEE_ENABLED=1`
- `ARU_XBEE_SEND_CAPTURES=0`
- `ARU_XBEE_SEND_ALARMS=1`
Resultado:
- se envian alarmas,
- no se envian capturas.

Caso 3:
- `ARU_XBEE_ENABLED=1`
- `ARU_XBEE_SEND_CAPTURES=1`
- `ARU_XBEE_SEND_ALARMS=0`
- `ARU_XBEE_IMAGE_MODE=none`
Resultado:
- no se envian alarmas,
- se envia el evento de captura por XBee,
- no se envia la imagen.

Caso 4:
- `ARU_XBEE_ENABLED=1`
- `ARU_XBEE_SEND_CAPTURES=1`
- `ARU_XBEE_IMAGE_MODE=thumbnail|full`
Resultado:
- se envia el evento de captura,
- se envia tambien la imagen en el modo configurado.

## 5. Superficies modificadas

### 5.1 Runtime config
Se amplio la whitelist de configuracion dinamica para aceptar:
- `ARU_XBEE_ENABLED`
- `ARU_XBEE_SEND_CAPTURES`
- `ARU_XBEE_SEND_ALARMS`
- `ARU_XBEE_IMAGE_MODE`

Esto permite que esos valores se escriban de forma atomica en `runtime.json` usando la misma infraestructura de configuracion dinamica existente.

### 5.2 Resolucion centralizada
Se agrego un modulo dedicado para calcular la configuracion efectiva de XBee:
- `src/adam/xbee/config.py`

Responsabilidades:
- resolver precedencia runtime/env/default,
- aplicar la regla del switch maestro,
- exponer una vista consolidada para API y tareas internas.

### 5.3 Flujo de captura
La tarea de captura (`adam.tasks.capture.capture_single_image`) ahora:
- consulta si el envio de capturas esta habilitado,
- marca `xbee_status=disabled` cuando el envio esta apagado,
- evita encolar `send_image_capture` cuando no corresponde.

### 5.4 Flujo de alarmas
La tarea `adam.tasks.alarms.raise_alarm` ahora:
- consulta si el envio de alarmas esta habilitado,
- marca `xbee_status=disabled` cuando el envio esta apagado,
- evita encolar `send_alarm` cuando no corresponde.

### 5.5 Tareas XBee y reintentos
Las tareas de envio y sweep de pendientes ahora respetan la configuracion efectiva:
- `send_image_capture`
- `send_alarm`
- `enqueue_pending_image_captures`
- `enqueue_pending_alarms`

Consecuencia:
- si se apaga el envio de capturas o alarmas, no se siguen sacando pendientes viejos por la cola de reintentos.

### 5.6 XBee agent
El agente XBee relee la configuracion efectiva durante su loop.
Si el switch maestro se apaga en runtime:
- deja de procesar trafico saliente,
- sale del ciclo interno y entra en espera hasta que vuelva a habilitarse.

### 5.7 API nueva
Se agregaron dos endpoints:

`GET /api/xbee/config`
- devuelve la configuracion efectiva,
- incluye las fuentes (`runtime`, `env`, `default`) por campo.

`PATCH /api/xbee/config`
- aplica overrides runtime sin reinicio.

Payload soportado:
```json
{
  "xbee_enabled": true,
  "send_captures": false,
  "send_alarms": true,
  "image_mode": "none"
}
```

Respuesta esperada:
```json
{
  "xbee_enabled": true,
  "send_captures": false,
  "send_alarms": true,
  "image_mode": "none",
  "sources": {
    "xbee_enabled": "runtime",
    "send_captures": "runtime",
    "send_alarms": "runtime",
    "image_mode": "runtime"
  }
}
```

## 6. Compatibilidad
La solucion mantiene compatibilidad con la configuracion previa:
- si solo existe `ARU_XBEE_ENABLED`, el sistema sigue funcionando,
- si no se define `ARU_XBEE_SEND_CAPTURES`, hereda el valor maestro,
- si no se define `ARU_XBEE_SEND_ALARMS`, hereda el valor maestro,
- `ARU_XBEE_IMAGE_MODE` sigue significando lo mismo para capturas.

No se introducen migraciones de base de datos.
Se reutilizan los estados XBee ya existentes (`pending`, `disabled`, `failed`, etc.).

## 7. Configuracion recomendada

### 7.1 En `.env`
Ejemplo base:
```env
ARU_XBEE_ENABLED=1
ARU_XBEE_SEND_CAPTURES=1
ARU_XBEE_SEND_ALARMS=1
ARU_XBEE_IMAGE_MODE=full
```

### 7.2 Solo alarmas
```env
ARU_XBEE_ENABLED=1
ARU_XBEE_SEND_CAPTURES=0
ARU_XBEE_SEND_ALARMS=1
```

### 7.3 Capturas sin imagen
```env
ARU_XBEE_ENABLED=1
ARU_XBEE_SEND_CAPTURES=1
ARU_XBEE_SEND_ALARMS=0
ARU_XBEE_IMAGE_MODE=none
```

### 7.4 Apagado total
```env
ARU_XBEE_ENABLED=0
```

## 8. Criterios de aceptacion
- Se puede apagar todo XBee con una sola bandera.
- Se puede dejar solo alarmas activas.
- Se puede dejar solo capturas activas.
- Se puede enviar captura sin enviar imagen.
- La API puede consultar y cambiar la configuracion efectiva.
- Las tareas de envio y reintentos respetan la configuracion actual.
- El cambio no requiere reinicio del proceso cuando se aplica por runtime.

## 9. Verificacion realizada
- Compilacion de modulos Python con `python -m compileall src/adam`.
- Prueba unitaria con `unittest` sobre resolucion de configuracion runtime:
  - override runtime sobre env,
  - dominancia del switch maestro.

## 10. Relacion con RFC previos
Este RFC complementa:
- `docs/rfc-xbee-image-transfer.md`
- `docs/rfc-xbee-remote-config-update.md`

No reemplaza esos documentos.
Este RFC se concentra solo en la seleccion operativa de que tipos de informacion salen por XBee y como esa decision se aplica en runtime.
