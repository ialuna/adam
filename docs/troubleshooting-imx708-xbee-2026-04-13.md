# Troubleshooting IMX708 vs XBee - 2026-04-13

## Objetivo

Documentar, paso a paso, las pruebas realizadas para investigar por que la camara IMX708 entra en estado "no disponible" y verificar si la cola de envios XBee tiene relacion causal con el problema.

Zona horaria usada en esta bitacora: `-05` / `America/Guayaquil`.

## Hipotesis inicial

Hipotesis a probar:

- Cuando existen envios XBee pendientes de alarmas o imagenes, la camara puede caerse.
- Una vez que la camara se cae, queda inutil hasta reiniciar la Raspberry.

## Codigo relevante

Puntos del codigo que ayudan a interpretar el problema:

- La tarea de captura no envia la imagen por XBee dentro del camino critico cuando `ARU_XBEE_AGENT_ENABLED=1`. Solo marca la captura como `pending`.
  - `src/adam/tasks/capture.py`
- Las alarmas hacen lo mismo: se crean en DB y quedan `pending`.
  - `src/adam/tasks/alarms.py`
- El envio real lo hace otro proceso separado, el `xbee-agent`, que barre pendientes en la base.
  - `src/adam/xbee/agent.py`
- El chequeo previo a mover motor usa `/api/health?probe=1` y luego hace un `still preflight`.
  - `src/adam/tasks/capture.py`
- La ruta de captura still es `/api/camera/still`.
  - `src/adam/routes.py`

## Pruebas realizadas

### 1. Correlacion entre fallas de camara y actividad XBee

Se revisaron logs de:

- `docker-adam-1`
- `docker-celery-1`
- `docker-xbee-agent-1`

Hallazgos:

- Hubo una captura correcta a las `2026-04-13 14:50:01 -05`.
- Esa imagen (`foto_20260413_145001.avif`) tuvo reintentos XBee hasta las `2026-04-13 15:11:06 -05`.
- La alarma `Camera unavailable` posterior se genero recien a las `2026-04-13 15:20:33 -05`.

Interpretacion:

- Para el ciclo donde la camara salio `no disponible`, ya no habia un reintento activo de esa imagen.
- La alarma XBee de `Camera unavailable` aparecio despues de la caida, asi que fue consecuencia y no causa.

Resultado:

- La hipotesis "XBee pendiente causa la caida de la camara" no quedo soportada por esta correlacion.

### 2. Confirmacion del ultimo estado XBee de la ultima imagen valida

Se consulto la API de imagenes:

- `GET /api/images?limit=1`

Resultado observado:

- Ultima imagen valida: `foto_20260413_145001.avif`
- `captured_at = 2026-04-13T14:50:01.430398-05:00`
- `xbee_status = failed`
- `xbee_attempts = 5`
- `xbee_last_attempt_at = 2026-04-13T15:11:06.284099-05:00`
- `xbee_last_error = receipt_timeout`

Interpretacion:

- El reintento de imagen ya habia terminado antes de la falla posterior de camara.

### 3. Verificacion del estado HTTP de la camara sin reiniciar host

Se probaron estos endpoints del servicio `adam`:

- `GET /api/health`
- `GET /api/health?probe=1`
- `GET /api/camera/info`
- `GET /api/camera/still?quality=70`

Resultados observados antes del reboot del host:

- `/api/health` respondia `healthy`.
- `/api/health?probe=1` devolvia `Camara detectada pero no responde` con `camera_ready=false`.
- `/api/camera/info` podia responder con informacion de la IMX708.
- `/api/camera/still` se quedaba colgado o devolvia error.

Interpretacion:

- El contenedor `adam` seguia vivo.
- El problema no era que la API completa estuviera caida.
- El fallo estaba en la operacion real de tocar la camara/sensor.

### 4. Reinicio de solo `docker-adam-1`

Accion:

- Se ejecuto `docker restart docker-adam-1`.

Resultado:

- El servicio volvio a levantar.
- La camara siguio fallando.
- `/api/health?probe=1` siguio marcando problema.
- `/api/camera/still` siguio sin capturar correctamente.

Logs observados:

- `Camera frontend has timed out!`
- `Please check that your camera sensor connector is attached securely.`
- `rpicam-still agoto timeout tras 8.0s`
- `Fallback still IMX708 con Picamera2 tambien fallo`

Interpretacion:

- Reiniciar solo el contenedor `adam` no alcanza para recuperar la camara.
- Esto debilita aun mas la hipotesis de que XBee sea el problema principal.

### 5. Revision de alimentacion / guardian de sensores

Se revisaron logs de `docker-sensor-guardian-1`.

Valores observados durante la ventana de falla:

- Voltaje alrededor de `12.27 V` a `12.30 V`
- Corriente alrededor de `0.66 A` a `0.69 A`
- Estado `status=ok`
- Sin `trip` ni sobrecorriente

Interpretacion:

- No hubo evidencia clara de una condicion de proteccion por sobrecorriente en ese momento.
- No descarta al 100% un problema electrico fino, pero no aparecio una falla obvia de energia en el guardian.

### 6. Reboot completo de la Raspberry

Objetivo:

- Separar dos variables.
- Probar primero solo `reboot` del host, sin tocar flex ni conector.

Resultado post-reboot:

- Todos los contenedores levantaron:
  - `docker-celery-1`
  - `docker-sensor-guardian-1`
  - `docker-adam-1`
  - `docker-xbee-agent-1`
  - `docker-postgres-1`
  - `aq1_redis`
- `/api/camera/info` respondio de nuevo con la IMX708 "abierta".
- `/api/camera/still?quality=70` devolvio `500 Internal Server Error`.
- Los logs de `docker-adam-1` volvieron a mostrar exactamente el mismo patron:
  - `Camera frontend has timed out!`
  - `Please check that your camera sensor connector is attached securely.`
  - `rpicam-still agoto timeout tras 8.0s`
  - fallback con Picamera2 tambien fallido

Interpretacion:

- El reboot completo del host tampoco resolvio el problema.
- Esto descarta la idea de que el problema se arregla siempre con apagar/prender.

## Resumen de evidencia acumulada

Lo que si esta soportado por las pruebas:

- La camara falla en el acceso real al sensor, no en la API general.
- El error consistente es `Camera frontend has timed out!`.
- El problema persiste aun despues de:
  - reiniciar solo `docker-adam-1`
  - reiniciar toda la Raspberry
- La ultima imagen con reintentos XBee habia agotado sus intentos antes de la falla posterior.
- La alarma XBee de `Camera unavailable` aparece despues de la caida, no antes.

Lo que hoy NO queda soportado:

- Que la cola XBee pendiente sea la causa principal de esta caida de camara.
- Que un reboot del host siempre la recupere.

## Hipotesis actual mas fuerte

Con la evidencia actual, los sospechosos principales pasan a ser:

- flex CSI mal asentado
- conector CSI
- cable de la camara
- modulo IMX708 / sensor
- problema bajo nivel entre libcamera y el hardware de la camara

## Siguiente paso acordado

Proxima prueba pendiente:

1. Apagar completamente la Raspberry.
2. Desconectar alimentacion.
3. Reasentar el flex de la IMX708 en ambos extremos.
4. Confirmar orientacion correcta del flex y cierre de la traba.
5. Encender de nuevo.
6. Repetir estas verificaciones apenas arranque:
   - `GET /api/health?probe=1`
   - `GET /api/camera/info`
   - `GET /api/camera/still?quality=70`
   - revisar si aparece un archivo nuevo en `src/adam/tmp`

## Criterio de interpretacion para la siguiente prueba

Si despues de reasentar el flex la camara vuelve a responder:

- el problema apunta fuertemente a conexion fisica / cable / conector

Si despues de reasentar el flex sigue igual:

- el siguiente sospechoso pasa a ser el modulo IMX708, el cable, o un problema mas bajo nivel en hardware

## Resultado final de la prueba fisica

Se realizo el paso pendiente:

- apagado completo
- desconexion de alimentacion
- reasentado del flex de la IMX708
- nuevo encendido de la Raspberry

Resultados observados despues del reasentado:

- Aparecio una nueva captura valida en disco:
  - `foto_20260413_155211.avif`
  - mtime observado: `2026-04-13 15:52:58 -05`
- `GET /api/health?probe=1` paso a responder:
  - `status=healthy`
  - `camera_ready=true`
  - `active_camera=-100`
- `GET /api/camera/still?quality=70` devolvio:
  - `HTTP/1.1 200 OK`
  - `content-type: image/jpeg`
  - `body_bytes = 563785`

Interpretacion final:

- La camara quedo recuperada despues de reasentar el flex.
- Esto apunta fuertemente a un problema fisico de conexion del flex, conector o asentado mecanico.
- Con la evidencia reunida, XBee deja de ser el sospechoso principal para este incidente.

## Conclusion provisional

La explicacion mas consistente para este incidente es:

- la IMX708 o su conexion CSI estaba en un mal estado fisico/intermitente
- el sistema podia detectar la camara, pero el frontend terminaba en timeout al intentar capturar
- reiniciar contenedor y reiniciar host no bastaron
- reasentar el flex si resolvio el problema

## Evento posterior: recaida tras recuperacion temporal

Despues de la recuperacion temporal observada tras reasentar el flex, se dejo correr el sistema algunos ciclos mas.

Evidencia de funcionamiento temporal:

- Se capturo correctamente `foto_20260413_155211.avif`
- Hubo respuestas `200 OK` en `GET /api/camera/still?quality=70`
- `GET /api/health?probe=1` reporto `camera_ready=true`

Nuevo evento observado:

- En el ciclo debido alrededor de `2026-04-13 16:22 -05`, la camara volvio a fallar.
- `celery` registro:
  - `Verificando still image antes de mover motor`
  - dos timeouts `curl: (28) Operation timed out after 12001 milliseconds with 0 bytes received`
  - `Still preflight fallo`
  - `Still no disponible antes de mover motor. Omitiendo motor, esperas y captura.`
- `adam` registro nuevamente:
  - `rpicam-still agoto timeout tras 8.0s`
  - `Fallback still IMX708 con Picamera2 tambien fallo`
  - `Camera frontend has timed out!`

Correlacion con XBee en este nuevo evento:

- El ultimo envio XBee de la imagen valida `foto_20260413_155211.avif` habia agotado reintentos a las `2026-04-13 16:13:27 -05`.
- La nueva alarma XBee `Camera unavailable` se genero a las `2026-04-13 16:22:42 -05`, despues de la falla.

Interpretacion:

- El problema reaparecio aun despues de una recuperacion temporal.
- El fallo sigue ocurriendo antes de mover el motor.
- La cola XBee no aparece como causa de este nuevo incidente.
- El comportamiento pasa a verse como una intermitencia de la camara/CSI/hardware, no como una falla resuelta definitivamente por el reasentado.

Estado actual en el momento de esta anotacion:

- `GET /api/health?probe=1` volvio a reportar `camera_ready=false`
- `GET /api/camera/still?quality=70` vuelve a quedar en timeout o error

Actualizacion de conclusion:

- Reasentar el flex produjo una recuperacion temporal, pero no una solucion definitiva.
- Los sospechosos principales siguen siendo:
  - flex/cable CSI intermitente
  - conector
  - modulo IMX708
  - algun problema de hardware o estabilidad de bajo nivel alrededor de la camara

## Proximas pruebas recomendadas

Para no mezclar variables otra vez, la secuencia recomendada es esta:

Observacion operativa reportada por el usuario:

- En ocasiones anteriores, al poner en `false` el envio XBee de capturas y alarmas, la camara parecia aguantar varios ciclos sin caerse.

Esta observacion no prueba causalidad por si sola, pero justifica hacer una prueba controlada con XBee deshabilitado antes de cambiar hardware.

### Prueba 1: XBee deshabilitado, sin cambiar cable

Objetivo:

- aislar la hipotesis de que el envio XBee de imagenes/alertas empeora o dispara la caida

Accion:

- dejar el hardware como esta
- reiniciar o recuperar la camara solo lo minimo necesario
- deshabilitar temporalmente el envio XBee de:
  - capturas
  - alarmas
- observar varios ciclos consecutivos

Interpretacion:

- Si la camara vuelve a caer aun con XBee deshabilitado, la hipotesis XBee queda muy debilitada.
- Si la camara aguanta varios ciclos sin caer, XBee sigue siendo una hipotesis abierta, aunque no probada.

### Prueba 2: reactivar XBee con el mismo hardware

Objetivo:

- comprobar si la reaparicion de trafico XBee cambia el comportamiento sin mezclar hardware nuevo

Accion:

- solo si la Prueba 1 aguanta varios ciclos
- reactivar XBee otra vez
- mantener exactamente el mismo cable y la misma camara
- observar varios ciclos

Interpretacion:

- Si al reactivar XBee reaparecen las caidas, la hipotesis XBee gana fuerza.
- Si no reaparecen, XBee queda aun mas descartado.

### Prueba 3: cambiar cable CSI

Objetivo:

- aislar mejor la variable fisica sin meter trafico XBee en la observacion

Accion:

- cambiar el cable/flex CSI por otro
- mantener XBee deshabilitado
- observar varios ciclos

Interpretacion:

- Si con cable nuevo y XBee deshabilitado la camara se estabiliza, la evidencia favorece cable/conector.
- Si aun asi vuelve a caer, sube la sospecha sobre modulo IMX708 o algun otro problema de hardware.

## Comandos utiles usados en la investigacion

Comandos usados o equivalentes:

- `docker logs --timestamps --tail 120 docker-adam-1`
- `docker logs --timestamps --tail 120 docker-celery-1`
- `docker logs --timestamps --tail 120 docker-xbee-agent-1`
- `docker logs --timestamps --tail 80 docker-sensor-guardian-1`
- `docker restart docker-adam-1`
- `docker ps --format '{{.Names}} {{.Status}}'`
- `find src/adam/tmp -maxdepth 1 -type f \\( -iname '*.avif' -o -iname '*.jpg' -o -iname '*.jpeg' \\) -printf '%TY-%Tm-%Td %TH:%TM:%TS %f\\n' | sort | tail -n 5`

Endpoints usados:

- `/api/health`
- `/api/health?probe=1`
- `/api/camera/info`
- `/api/camera/still?quality=70`
- `/api/images?limit=1`

## Actualizacion 2026-04-14: prueba controlada con XBee en false

Configuracion reportada por el usuario:

- desde aproximadamente las `09:00 -05`
- intervalo de captura ajustado a `20` minutos
- `XBee=false`
- sin mover hardware ni volver a tocar el flex

Evidencia observada entre `09:00` y `10:15 -05`:

- aparecieron capturas nuevas y consecutivas en disco:
  - `foto_20260414_091051.avif`
  - `foto_20260414_093120.avif`
  - `foto_20260414_095150.avif`
  - `foto_20260414_101221.avif`
- `docker-adam-1` mostro respuestas `200 OK` en `/api/camera/still?quality=70` durante esos ciclos
- `docker-celery-1` mostro ejecucion normal del flujo de captura y guardado de imagen
- `docker-xbee-agent-1` no mostro actividad nueva en ese tramo

Interpretacion parcial:

- con el mismo hardware y sin tocar el flex, la camara sostuvo al menos `4` ciclos consecutivos correctos con XBee deshabilitado
- esto no prueba todavia causalidad, pero si fortalece la decision de hacer la siguiente prueba controlada: volver a `XBee=true` sin cambiar nada fisico

Siguiente paso recomendado desde este punto:

1. Anotar la hora exacta en que se vuelve a `XBee=true`.
2. No cambiar cable ni tocar la camara.
3. Mantener el mismo intervalo de `20` minutos.
4. Observar varios ciclos.

Criterio de interpretacion:

- si al volver a `true` reaparecen las caidas despues de una racha estable con `false`, la hipotesis XBee gana fuerza
- si sigue estable aun con `true`, la hipotesis XBee vuelve a debilitarse y conviene volver a hardware/cable/modulo

## Actualizacion 2026-04-14: reactivacion de XBee a las 10:15

Dato reportado por el usuario:

- a las `10:15 -05` se volvio a poner `XBee=true`
- se mantuvo el mismo hardware
- se mantuvo el intervalo de `20` minutos

Evidencia observada despues del cambio:

- hubo una captura valida en el primer ciclo con XBee reactivado:
  - `foto_20260414_103251.avif`
  - mtime observado: `2026-04-14 10:33:15 -05`
- el `xbee-agent` envio esa captura a partir de `10:33:15 -05`
- el envio de esa imagen termino aproximadamente a las `10:34:51 -05`
- el segundo ciclo empezo a las `10:52:57 -05`
- en ese segundo ciclo fallo el `still preflight` dos veces por timeout
- se encolo una alarma `Camera unavailable` a las `10:53:22 -05`
- la tarea termino como:
  - `skipped: camera still unavailable`

Logs relevantes:

- `docker-celery-1`
  - `capture_tick scheduled ... due_at=2026-04-14 10:52:51.534732-05:00`
  - `Verificando still image antes de mover motor via http://localhost:8076/api/camera/still?quality=70`
  - `curl: (28) Operation timed out after 12000 milliseconds with 0 bytes received`
  - `Still preflight falló`
  - `Still no disponible antes de mover motor. Omitiendo motor, esperas y captura.`
- `docker-adam-1`
  - `rpicam-still agotó timeout tras 8.0s`
  - `Camera frontend has timed out!`
  - `Please check that your camera sensor connector is attached securely.`
  - fallback con Picamera2 tambien fallo

Interpretacion:

- esta prueba si muestra una asociacion temporal entre reactivar XBee y la recaida en el segundo ciclo
- pero no muestra solapamiento directo entre envio XBee y la falla de camara:
  - el trafico XBee de la imagen del primer ciclo habia terminado unos `18` minutos antes del segundo ciclo fallido
- por lo tanto, la hipotesis "XBee la tumba mientras esta enviando" sigue sin quedar soportada por los logs
- sigue abierta una hipotesis mas debil:
  - algun efecto indirecto de volver a habilitar XBee podria estar contribuyendo
  - pero con esta evidencia no se puede afirmar causalidad directa

Estado de la hipotesis XBee despues de esta prueba:

- gana interes experimental porque con `false` hubo varios ciclos estables y con `true` reaparecio la falla
- pero pierde fuerza como causa directa en tiempo real porque la caida no ocurrio durante el envio, sino bastante despues

Siguiente lectura tecnica mas prudente:

- el problema principal sigue estando en la ruta camara / CSI / hardware / libcamera
- XBee podria, como mucho, estar correlacionado con alguna condicion secundaria aun no aislada

## Actualizacion 2026-04-14: prueba preparada con XBee habilitado pero agente detenido

Objetivo:

- aislar mejor si el problema requiere trafico XBee real o si aparece aun cuando solo queda habilitada la logica de `pending`

Acciones realizadas:

- se apago y encendio la Raspberry para recuperar la camara
- no se reporto ningun cambio fisico adicional en cable o flex para esta prueba
- tras el arranque, se verifico la camara desde dentro de `docker-adam-1`
- luego se detuvo `docker-xbee-agent-1`

Verificaciones observadas despues del reboot:

- `docker-adam-1` volvio a detectar la IMX708 en el arranque
- `GET /api/health?probe=1` devolvio:
  - `status=healthy`
  - `camera_ready=true`
  - `active_camera=-100`
- `GET /api/camera/still?quality=70` devolvio:
  - `200`
  - `641507` bytes descargados

Estado de contenedores despues de detener el agente:

- `docker-celery-1`: `Up`
- `docker-sensor-guardian-1`: `Up`
- `docker-adam-1`: `Up`
- `docker-postgres-1`: `Up (healthy)`
- `aq1_redis`: `Up`
- `docker-xbee-agent-1`: detenido

Interpretacion de esta preparacion:

- la camara esta actualmente operativa
- `XBee=true` puede seguir dejando capturas y alarmas en estado `pending`
- al estar detenido `docker-xbee-agent-1`, no habra trafico XBee real durante los siguientes ciclos

Lectura esperada de la prueba:

- si la camara vuelve a caer aun sin `xbee-agent`, entonces el trafico XBee real pierde mucha fuerza como sospechoso
- si con el agente detenido se mantiene estable, gana interes la actividad del agente o del envio real como variable a seguir aislando

## Actualizacion 2026-04-14: resultado de la prueba con `xbee-agent` detenido

Estado de la prueba:

- `ARU_XBEE_AGENT_ENABLED=1` confirmado dentro de `docker-celery-1`
- `docker-xbee-agent-1` detenido
- mismo hardware, sin nuevo cambio fisico reportado
- intervalo de captura en `20` minutos

Evidencia observada despues de detener el agente:

- nuevas capturas consecutivas en disco:
  - `foto_20260414_111322.avif`
  - `foto_20260414_113352.avif`
  - `foto_20260414_115421.avif`
  - `foto_20260414_121452.avif`
  - `foto_20260414_123523.avif`
  - `foto_20260414_125552.avif`
  - `foto_20260414_131620.avif`
  - `foto_20260414_133652.avif`
- `docker-celery-1` mostro flujo de captura completo y guardado de imagen en esos ciclos
- `docker-adam-1` mostro:
  - `GET /api/camera/still?quality=70` con `200 OK`
  - reinicializaciones normales de la IMX708 entre etapas del flujo
  - sin `Camera frontend has timed out!`
  - sin `rpicam-still agotó timeout`
- verificacion actual:
  - `GET /api/health?probe=1` responde `healthy`
  - `camera_ready=true`

Interpretacion:

- con `XBee` habilitado en la logica de captura, pero sin `xbee-agent` corriendo, la camara sostuvo al menos `8` ciclos consecutivos correctos
- esto debilita fuertemente la idea de que el simple hecho de dejar capturas/alertas `pending` sea el causante de la falla
- la variable que queda con mas interes ahora es la actividad real del agente o del envio XBee, no solo la bandera de configuracion

Decision recomendada desde este punto:

- no cambiar nada mas en configuracion por ahora
- mantener `ARU_XBEE_AGENT_ENABLED=1`
- para la siguiente prueba, si se decide continuar, reactivar solo `docker-xbee-agent-1` sin tocar ningun otro parametro

## Actualizacion 2026-04-14: reactivacion del `xbee-agent`

Accion realizada:

- se inicio nuevamente `docker-xbee-agent-1`
- no se cambio ninguna otra variable
- la camara seguia sana justo antes de esta reactivacion

Estado inmediatamente despues:

- `docker-xbee-agent-1`: `Up`
- `docker-adam-1`: `Up`
- `docker-celery-1`: `Up`
- `docker-postgres-1`: `Up (healthy)`

Objetivo de esta fase:

- observar si la reaparicion del trafico XBee real vuelve a correlacionarse con una nueva caida de la camara

## Actualizacion 2026-04-14: evidencia con `xbee-agent` activo y reintentos reales

Hallazgos observados tras reactivar `docker-xbee-agent-1`:

- la camara siguio capturando normalmente con nuevas imagenes:
  - `foto_20260414_135831.avif`
  - `foto_20260414_141902.avif`
  - `foto_20260414_143931.avif`
  - `foto_20260414_150002.avif`
  - `foto_20260414_152032.avif`
- `docker-adam-1` siguio mostrando:
  - `GET /api/camera/still?quality=70` con `200 OK`
  - reinicializaciones normales de la IMX708
  - sin `Camera frontend has timed out!`
  - sin `rpicam-still agotó timeout`

Hallazgos XBee importantes:

- no es correcto asumir que todas las imagenes quedaron aceptadas al primer intento
- los logs muestran varios casos de reintentos reales, por ejemplo:
  - `receipt_timeout`
  - `end_without_start`
  - reenvio selectivo de chunks faltantes o corruptos
- ejemplos observados:
  - `a27f9c62-270f-4044-b08d-0c5c2388ace2`: `receipt_timeout` en intento `1/5`, luego nuevo intento `2/5`
  - `0655a47b-cc27-45b0-bb3a-f410ec882ec3`: `end_without_start` y luego reenvio selectivo de chunks
  - `43784934-be73-49ef-a0b3-978a81d697bb`: reenvio selectivo de `17` chunks y luego otra ronda
  - `987d9520-49ff-4fe6-bec6-be8f5eacdf77`: reenvio selectivo de `15` chunks y otra ronda adicional
  - `3179cfff-33d0-4b41-80de-112ea34beb3b`: `Receipt XBee no llegó`, quedando `pending`

Interpretacion:

- ya existe evidencia de trafico XBee con reintentos y retransmision de chunks mientras la camara seguia funcionando bien
- esto debilita la hipotesis "si hay varios intentos de envio de imagen, la camara se cae"
- la prueba de apagar el receptor sigue siendo valida, pero ahora pasa a ser una prueba de estres mas fuerte, no la primera evidencia de reintentos

Recomendacion para esa prueba:

- si se hace, mantener todo lo demas exactamente igual
- apagar el receptor por un tiempo acotado
- anotar hora exacta de apagado y de encendido
- observar solo `1` o `2` ciclos para no acumular una cola demasiado grande

## Actualizacion 2026-04-15: receptor apagado desde las 15:20 del dia anterior

Hecho reportado por el usuario:

- el receptor XBee se apago desde aproximadamente `2026-04-14 15:20 -05`
- el receptor se volvio a conectar alrededor de `2026-04-15 08:06 -05`

Linea de tiempo observada:

- la camara siguio capturando correctamente durante varios ciclos aun con el receptor apagado
- ultimas capturas buenas registradas:
  - `foto_20260414_152032.avif`
  - `foto_20260414_154102.avif`
  - `foto_20260414_160132.avif`
  - `foto_20260414_162202.avif`
  - `foto_20260414_164232.avif`
  - `foto_20260414_170317.avif`
- primera falla de camara detectada en el ciclo de `2026-04-14 17:23:18 -05`
- desde ese momento hasta al menos `2026-04-15 08:06 -05`, todos los ciclos siguieron terminando como:
  - `skipped: camera still unavailable`

Evidencia de `docker-celery-1`:

- la ultima imagen buena fue la de `17:03`
- en `17:23:43 -05` aparece por primera vez:
  - `Still preflight falló`
  - `Alarma encolada: camara no disponible`
  - `skipped: camera still unavailable`
- el mismo patron se repite en todos los ciclos posteriores durante la noche y la mañana

Evidencia de `docker-adam-1`:

- a partir de `2026-04-14 17:23:27 -05` reaparece:
  - `rpicam-still agotó timeout tras 8.0s`
  - `Camera frontend has timed out!`
  - fallback still con Picamera2 tambien fallido
- el endpoint still pasa a responder `500 Internal Server Error`
- verificacion actual:
  - `/api/health?probe=1` devuelve `camera_ready=false`

Evidencia de `docker-xbee-agent-1`:

- con el receptor apagado, las capturas empezaron a acumular `receipt_timeout` y `end_without_start` en multiples intentos
- hubo varios envios agotando `5/5` intentos
- tras reconectar el receptor, la alarma actual de `2026-04-15 08:06:03 -05` vuelve a verse transmitida por XBee:
  - `alarm_id = 13f665b4-5b26-4c6d-b11c-5f7c301d0f36`
  - `description = Camera unavailable`
  - `attempt = 1/5`
- en la ventana observada no aparece aun un retry para esa alarma, pero tampoco un log explicito de confirmacion de entrega

Interpretacion:

- esta es la evidencia mas fuerte hasta ahora de correlacion entre ausencia prolongada de receptor / reintentos sostenidos XBee y la posterior caida de la camara
- no prueba causalidad instantanea, porque la falla no fue inmediata:
  - hubo aproximadamente `2` horas entre apagar el receptor y la primera caida de camara
- aun asi, la secuencia completa es consistente con una hipotesis mas fuerte que antes:
  - acumulacion sostenida de reintentos / backlog XBee podria estar contribuyendo al estado fallido de la camara

## Actualizacion 2026-04-15: reboot posterior a la noche con camara no disponible

Accion:

- se reinicio la Raspberry para intentar recuperar la camara despues de la noche completa en estado `camera unavailable`

Resultado inmediato post-reboot:

- todos los contenedores volvieron a `Up`
- `docker-postgres-1` quedo `healthy`
- `docker-xbee-agent-1` registro errores transitorios de `connection refused` a PostgreSQL durante el arranque, seguidos de:
  - `XBee serial abierto`
  - `XBee agent iniciado`
- esos errores coinciden con el orden de arranque de la base y no son la falla principal de la camara

Verificacion directa de la camara tras el reboot:

- `GET /api/health?probe=1` devolvio:
  - `status=healthy`
  - `camera_ready=true`
  - `active_camera=-100`
- `GET /api/camera/still?quality=70` devolvio:
  - `200`
  - `554020` bytes descargados

Interpretacion:

- en este episodio, el reboot completo si recupero la camara
- el sistema queda otra vez en un estado apto para seguir probando la correlacion con XBee

## Actualizacion 2026-04-15: prueba de detener `xbee-agent` despues de la caida de las 10:10

Contexto:

- la camara volvio a caer el `2026-04-15 10:10:17 -05`
- se detuvo `docker-xbee-agent-1` con la camara ya en estado fallido
- objetivo: verificar si el agente solo dispara la falla o si tambien la sostiene

Resultado:

- `docker-xbee-agent-1` quedo detenido
- `GET /api/health?probe=1` siguio devolviendo:
  - `status=warning`
  - `camera_ready=false`
- `GET /api/camera/still?quality=70` termino en:
  - `curl: (28) Operation timed out after 20001 milliseconds with 0 bytes received`

Interpretacion:

- detener `xbee-agent` no recupera la camara una vez que ya entro en estado fallido
- esto sugiere una lectura mas precisa:
  - la actividad/reintentos XBee podria contribuir a disparar la falla
  - pero, una vez caida, la camara queda trabada y no se destraba solo parando el agente

## Correccion 2026-04-15: no atribuir esta recuperacion al reinicio de `docker-adam-1`

Contexto corregido:

- tras la noche con la camara en estado `camera unavailable`, el usuario reinicio la Raspberry
- despues del reboot completo, la camara ya habia vuelto a responder
- mas tarde se ejecuto `docker restart docker-adam-1`

Evidencia que obliga a corregir la atribucion:

- la recuperacion ya habia sido observada despues del reboot completo del host
- el reinicio de `docker-adam-1` ocurrio despues, con el sistema ya levantado
- por lo tanto, ese reinicio del contenedor no sirve como evidencia de causalidad para esa recuperacion puntual

Resultado correctamente interpretado:

- `docker-adam-1` volvio a `Up`
- se observaron respuestas sanas en:
  - `GET /api/health?probe=1`
  - `GET /api/camera/still?quality=70`
- pero esas respuestas no demuestran que el reinicio de `docker-adam-1` haya sido la causa de la recuperacion en ese episodio

Interpretacion corregida:

- en este episodio, la recuperacion debe atribuirse al reboot completo de la Raspberry, no al reinicio posterior de `docker-adam-1`
- queda pendiente una prueba controlada futura, sin reboot previo, para saber si reiniciar solo `adam` puede o no recuperar la camara en alguna caida

## Actualizacion 2026-04-15: prueba preparada con imagenes XBee a 1 intento

Objetivo:

- aislar si la condicion sospechosa depende de reintentos prolongados de imagen, sin tocar alarmas

Cambio aplicado en el repositorio:

- se agrego el parametro runtime `ARU_XBEE_IMAGE_MAX_ATTEMPTS`
- se dejo configurado en `1` dentro de `src/adam/config/runtime.json`
- las alarmas XBee permanecen en `5` intentos

Alcance de este cambio:

- afecta solo capturas enviadas por XBee
- no deshabilita XBee
- no modifica el flujo de alarmas

Nota operativa importante:

- los contenedores actuales no montan el codigo fuente Python; solo montan `config` y `tmp`
- por eso, para que la nueva logica quede activa, no basta con reiniciar servicios
- hace falta reconstruir y recrear al menos:
  - `docker-adam-1`
  - `docker-celery-1`
  - `docker-xbee-agent-1`

Resultado de activacion:

- se reconstruyeron y recrearon `adam`, `celery` y `xbee-agent`
- la configuracion efectiva quedo en:
  - `xbee_enabled=true`
  - `send_captures=true`
  - `send_alarms=true`
  - `image_mode=full`
  - `image_max_attempts=1`

## Actualizacion 2026-04-15: la camara volvio a caer aun con `image_max_attempts=1`

Hallazgos observados:

- el probe actual volvio a dar:
  - `status=warning`
  - `camera_ready=false`
- `GET /api/camera/still?quality=70` devolvio `500`

Linea de tiempo relevante:

- ultima imagen valida: `foto_20260415_135451.avif`
  - `captured_at = 2026-04-15 13:54:51 -05`
- esa captura tuvo:
  - `xbee_attempts = 1`
  - `xbee_status = failed`
  - `xbee_last_error = receipt_timeout`
  - `xbee_last_attempt_at = 2026-04-15 13:57:32 -05`
- el siguiente ciclo arranco a `2026-04-15 14:14:59 -05`
- entre `14:15:11` y `14:15:24 -05` fallo el `still preflight`
- se encolo alarma `Camera unavailable` a `14:15:24 -05`

Patron observado en `adam`:

- `rpicam-still agoto timeout tras 8.0s`
- fallback con Picamera2 tambien fallo
- `Camera frontend has timed out!`

Interpretacion:

- esta prueba debilita fuertemente la hipotesis especifica de que la camara solo se cae por una cadena larga de reintentos de imagen
- en esta corrida, las imagenes salieron con `max_attempts=1`, sin reintentos posteriores
- aun asi, la camara volvio a caer
- ademas, la caida no ocurrio durante un reintento sostenido:
  - el ultimo `receipt_timeout` de imagen fue a `13:57:32 -05`
  - la caida aparecio recien en el siguiente ciclo, a `14:15 -05`

Lectura actualizada:

- la hipotesis "muchos reintentos XBee de imagen tumban la camara" queda muy debilitada
- si XBee participa, tendria que ser de una forma mas indirecta que "varios retries en cadena"
- el patron inmediato sigue siendo de camara / libcamera / CSI / hardware entrando en timeout

## Actualizacion 2026-04-15: nueva prueba con imagenes XBee deshabilitadas y alarmas activas

Objetivo:

- aislar por completo el envio de imagenes XBee
- mantener activo solo el envio de alarmas

Configuracion aplicada por runtime:

- `xbee_enabled=true`
- `send_captures=false`
- `send_alarms=true`
- `image_mode=full`
- `image_max_attempts=1`

Interpretacion de esta prueba:

- las futuras capturas ya no deberian generar trafico XBee de imagen
- las alarmas `Camera unavailable` y similares si seguiran enviandose por XBee
- si la camara vuelve a caer en esta condicion, la hipotesis de que el envio de imagen sea el disparador principal queda aun mas debilitada

## Actualizacion 2026-04-16: se agrego instrumentacion fina antes de volver a `send_captures=true`

Objetivo:

- volver a probar `send_captures=true`, pero con trazas suficientes para saber en que fase exacta se rompe el flujo

Cambios aplicados en codigo:

- en `capture.py`:
  - log de inicio del ciclo con snapshot XBee efectivo
  - log de `still` exitoso con `size_bytes` y `elapsed_ms`
  - log de conversion a AVIF con tamaños y tiempo
  - log de persistencia en DB con `capture_id`
  - log de como queda despachada la captura hacia XBee
- en `tasks/xbee.py`:
  - log de inicio del envio con `capture_id`, `attempt/max_attempts`, modo, formato, tamano de archivo y `ack_timeout`
  - log de transcode/preparacion de thumbnail o full
  - log de `receipt` con `image_ok`, `reason`, `missing_chunks` y `corrupt_chunks`
  - log de exito o fallo con `phase` y `elapsed_ms`
- en `xbee/sender.py`:
  - log de inicio del stream con `bytes_total`, `chunk_size` y `chunks_total`
  - log del `receipt` final o del timeout de receipt
- en `xbee/agent.py`:
  - log de arranque con snapshot de configuracion efectiva
  - log al seleccionar una captura para enviar

Despliegue:

- se recompilaron y recrearon `docker-adam-1`, `docker-celery-1` y `docker-xbee-agent-1`
- se verifico que la camara quedo sana despues del rebuild:
  - `camera_ready=true`

Configuracion efectiva para la nueva prueba:

- `xbee_enabled=true`
- `send_captures=true`
- `send_alarms=true`
- `image_mode=full`
- `image_max_attempts=1`

Interpretacion:

- la nueva prueba vuelve a poner el sistema en su modo funcional esperado
- pero ahora, si la camara vuelve a caer, deberia quedar claro si el flujo estaba:
  - en `still preflight`
  - en captura/convertido AVIF
  - en `image_capture`
  - en `image_start` / `image_chunk` / `image_end`
  - esperando `receipt`
  - o solo actualizando estado en DB

## Actualizacion 2026-04-16: revision de logs desde las 12:10 con `send_captures=true`

Contexto de la prueba:

- desde las `2026-04-16 12:10 -05`
- `send_captures=true`
- `send_alarms=true`
- `image_max_attempts=1`
- instrumentacion fina activa en captura y XBee

Capturas observadas en la API entre `12:10` y `15:00 -05`:

- `12:25:43` - `c0ff545e-0a83-48e0-9708-8dd201ae96ad`
- `12:46:03` - `b49a8c66-201c-46df-bed1-3a3d7a93739c`
- `13:06:26` - `6749d8d5-9391-44e0-baf3-660a77bee7aa`
- `13:26:56` - `57ba8c46-9b6e-4f8d-b0db-a302df617b73`
- `13:47:26` - `c97d78ee-c212-4fdd-ba4a-eb36d92c7b81`
- `14:07:55` - `41ce30cb-4df0-4a8d-9743-53d9d5dcbcbc`
- `14:28:16` - `978a4e2d-b7ef-4b71-8cb1-d867aebe4638`
- `14:48:47` - `55a28f42-8629-4bad-a222-9f2b32b8e790`

Resultado XBee de esas capturas:

- `12:25` fallo por `end_without_start`
- `12:46` termino `confirmed`
- `13:06` fallo por `receipt_timeout`
- `13:26` fallo por `missing_and_corrupt_chunks`
- `13:47` fallo por `Timeout escribiendo al puerto serial /dev/serial0`
- `14:07` fallo por `receipt_timeout`
- `14:28` fallo por `end_without_start`
- `14:48` termino `confirmed`

Hallazgo XBee mas llamativo en esta ventana:

- a `2026-04-16 13:47 -05`, durante el envio de `c97d78ee-c212-4fdd-ba4a-eb36d92c7b81`, el `xbee-agent` cayo en:
  - `RuntimeError: Timeout escribiendo al puerto serial /dev/serial0`
  - fase registrada: `send_full_file_stream`

Linea de tiempo de la caida dura de camara:

- `15:08:55 -05`: `celery` programa el ciclo `eb9f7765-fc94-4923-b46d-aa36341a7616`
- `15:09:03 -05`: `adam` registra por primera vez:
  - `rpicam-still agoto timeout tras 8.0s`
  - `Camera frontend has timed out!`
- `15:09:07 -05`: primer timeout del `still preflight` en `celery`
- `15:09:20 -05`: segundo timeout del `still preflight`
- `15:09:20 -05`: se encola alarma `Camera unavailable`
- `15:09:20 -05`: la tarea termina como:
  - `skipped: camera still unavailable`

Evento posterior a las `15:29 -05`:

- `15:29:05 -05`: se programa el siguiente ciclo `4da2c718-cfec-4add-aabb-4089bb73f84b`
- `15:29:13 -05`: `adam` vuelve a mostrar:
  - `rpicam-still agoto timeout tras 8.0s`
  - `Camera frontend has timed out!`
- `15:29:17` y `15:29:30 -05`: el `still preflight` vuelve a fallar dos veces
- `15:29:30 -05`: nueva alarma `Camera unavailable`

Interpretacion de esta revision:

- la caida dura real de la camara empezo a las `15:09 -05`, no a las `15:29 -05`
- el evento de `15:29` no fue una primera caida nueva; fue otro ciclo chocando contra una camara que ya venia fallando desde `15:09`
- la caida siguio ocurriendo antes de mover el motor, durante `still preflight`
- hubo actividad XBee problematica en las horas previas, incluyendo errores de `receipt`, `missing/corrupt chunks` y un timeout real escribiendo al puerto serial
- la correlacion con `send_captures=true` sigue siendo fuerte
- pero no quedo demostrado un disparo instantaneo del tipo:
  - "se cayo la camara exactamente cuando ocurrio el ultimo error serial"
- esta corrida tambien muestra que el problema no depende solo de "muchos reintentos", porque `image_max_attempts=1` seguia activo

Lectura tecnica actualizada:

- `send_captures=true` sigue siendo el principal sospechoso operativo
- el mecanismo exacto sigue abierto:
  - podria ser el flujo de envio de imagen en general
  - podria ser alguna interaccion indirecta entre serial/XBee y la pila de camara
  - o podria seguir existiendo un problema de fondo en la capa camara/libcamera/CSI que se manifiesta mas cuando el sistema opera con envios de imagen reales

## Plan actual

Objetivo inmediato:

- seguir probando el sistema en su modo real (`send_captures=true`)
- pero evitar perder la proxima recaida por reiniciar demasiado pronto

Plan para la proxima caida dura:

1. No reiniciar la Raspberry apenas aparezca `Camera unavailable`.
2. Confirmar en ese momento:
   - `/api/health?probe=1`
   - `/api/camera/still?quality=70`
3. Guardar de inmediato la ventana de logs de:
   - `docker-adam-1`
   - `docker-celery-1`
   - `docker-xbee-agent-1`
4. Revisar tambien logs del host/kernel alrededor del minuto exacto de la caida para buscar:
   - mensajes CSI/libcamera
   - errores del UART/serial
   - undervoltage o algun evento del sistema base
5. Hacer una escalera de recuperacion limpia:
   - detener solo `docker-xbee-agent-1`
   - probar otra vez `health?probe=1` y `still`
   - si no revive, reiniciar solo `docker-adam-1`
   - volver a probar `health?probe=1` y `still`
   - solo si sigue igual, hacer reboot completo de la Raspberry

Lo que esta prueba deberia responder:

- si `xbee-agent` solo correlaciona con la caida o tambien ayuda a sostenerla
- si reiniciar solo `adam` puede o no recuperar la camara en una caida real sin reboot previo
- si existe evidencia a nivel host que no aparece en los logs de Docker

Decision operativa provisional:

- si este patron se repite varias veces mas con `send_captures=true`, ya habra evidencia suficiente para tratar el envio de capturas XBee como condicion de riesgo real en produccion, aunque el mecanismo exacto no quede totalmente cerrado

## Actualizacion 2026-04-16: recaida observada en vivo a las 15:49

Contexto:

- el sistema seguia en:
  - `send_captures=true`
  - `send_alarms=true`
  - `image_max_attempts=1`
- se dejaron abiertos logs en vivo de:
  - `docker-celery-1`
  - `docker-adam-1`
  - `docker-xbee-agent-1`
- tambien se consulto salud de la camara antes y despues del evento

Linea de tiempo observada en vivo:

- `15:49:15 -05`: `celery` programa el ciclo `7ccdbd75-4e70-4a9c-b865-fa9494c5afc6`
- `15:49:15 -05`: inicia `Capture cycle start ... send_captures=True send_alarms=True image_max_attempts=1`
- `15:49:15 -05`: comienza `Verificando still image antes de mover motor`
- `15:49:23 -05`: `adam` registra:
  - `rpicam-still agoto timeout tras 8.0s`
- `15:49:27 -05`: primer timeout del `still preflight` en `celery`
- `15:49:31 -05`: fallback con Picamera2 tambien falla
- `15:49:39 -05`: nuevo intento de `rpicam-still` vuelve a fallar
- `15:49:40 -05`: segundo timeout del `still preflight`
- `15:49:40 -05`: se encola `Camera unavailable`
- `15:49:40 -05`: la tarea termina como:
  - `skipped: camera still unavailable`

Estado de salud inmediatamente despues:

- `GET /api/health?probe=1` devolvio:
  - `status=warning`
  - `message=Camara detectada pero no responde`
  - `camera_ready=false`
  - `active_camera=null`

Lo nuevo que aporta esta observacion:

- en la ventana inmediata previa a `15:49`, `docker-xbee-agent-1` no estaba enviando imagenes
- desde `15:00 -05` solo se observan envios de alarmas:
  - `15:09:20 -05`
  - `15:29:30 -05`
  - `15:49:40 -05`
- por lo tanto, en esta recaida puntual no habia trafico activo de imagen XBee en paralelo al fallo del `still preflight`

Revision del host alrededor del fallo:

- `journalctl -k` entre `15:48:30` y `15:50:10 -05` no mostro:
  - `undervoltage`
  - errores UART/serial
  - un mensaje nuevo del kernel distinto al de CSI
- lo que si aparece repetidamente es:
  - `rp1-cfe 1f00110000.csi: Using a link rate of 900 Mbps`

Interpretacion actualizada:

- esta recaida vuelve a confirmar que el fallo nace en la ruta de camara/CSI durante `still preflight`
- no hubo evidencia de un disparo inmediato por trafico activo de imagen XBee en el minuto exacto de la falla
- esto debilita aun mas la hipotesis fuerte de:
  - "la camara se cae justo mientras XBee esta transmitiendo una imagen"
- pero no elimina la correlacion mas amplia de fondo:
  - con `send_captures=true` el sistema sigue entrando en este estado de forma repetida

Lectura practica despues de este evento:

- `send_captures=true` sigue siendo la condicion operativa sospechosa
- la causa inmediata del fallo sigue viendose como una caida del frontend de camara/libcamera/CSI
- la interaccion exacta entre esa caida y el subsistema XBee sigue abierta

## Actualizacion 2026-04-16: prueba de recuperacion escalonada despues de la falla de las 15:49

Objetivo:

- comprobar si la camara revive sin reboot del host cuando ya quedo en estado `camera_ready=false`

Paso 1: detener solo `docker-xbee-agent-1`

Resultado:

- `docker-xbee-agent-1` quedo detenido
- `GET /api/health?probe=1` siguio devolviendo:
  - `status=warning`
  - `camera_ready=false`
- `GET /api/camera/still?quality=70` siguio fallando por timeout:
  - `curl (28) Operation timed out after 20000 milliseconds with 0 bytes received`

Interpretacion:

- apagar `xbee-agent` no recupera la camara una vez que ya cayo

Paso 2: reiniciar solo `docker-adam-1`

Resultado:

- `docker-adam-1` reinicio correctamente
- despues del reinicio, la camara siguio fallando
- `GET /api/health?probe=1` siguio devolviendo:
  - `status=warning`
  - `camera_ready=false`
- `GET /api/camera/still?quality=70` devolvio:
  - `500`
- en los logs de `adam` reaparecio exactamente el mismo patron:
  - `rpicam-still agoto timeout tras 8.0s`
  - fallback con Picamera2 tambien fallido
  - `Camera frontend has timed out!`

Interpretacion:

- en esta recaida, reiniciar solo `adam` tampoco recupero la camara
- por lo tanto, para este incidente puntual:
  - detener `xbee-agent` no basta
  - reiniciar `adam` no basta
- el siguiente escalon de recuperacion pendiente, si se desea restaurar servicio, pasa a ser el reboot completo de la Raspberry

Lectura acumulada despues de esta prueba:

- la caida no depende de que `xbee-agent` siga vivo despues del fallo
- tampoco se resuelve en userspace reiniciando solo `adam`
- esto vuelve a empujar el problema hacia una capa mas baja:
  - frontend de camara/libcamera/CSI
  - estado atascado del subsistema de camara en el host

## Actualizacion 2026-04-16: reboot completo del host despues de la falla de las 15:49

Accion realizada:

- el usuario apago y encendio nuevamente la Raspberry

Estado observado despues del reboot:

- `docker-celery-1`: `Up`
- `docker-adam-1`: `Up`
- `docker-xbee-agent-1`: `Up`
- `docker-sensor-guardian-1`: `Up`
- `docker-postgres-1`: `Up (healthy)`
- `aq1_redis`: `Up`

Verificaciones funcionales despues del arranque:

- `GET /api/health?probe=1` devolvio:
  - `status=healthy`
  - `message=Sistema funcionando correctamente`
  - `camera_ready=true`
  - `active_camera=-100`
- `GET /api/camera/still?quality=70` devolvio:
  - `200`
  - `578862` bytes descargados

Evidencia adicional en logs:

- `docker-adam-1` mostro un arranque limpio
- en el log reciente aparece:
  - `GET /api/camera/still?quality=70` -> `200 OK`

Interpretacion:

- en esta recaida puntual, la camara solo se recupero con reboot completo del host
- ni detener `xbee-agent` ni reiniciar solo `adam` bastaron
- esto refuerza la hipotesis de un problema que queda atascado por debajo del contenedor `adam`, en una capa mas cercana al host/camara/CSI/libcamera
