# RFC: Eliminación de la Recalibración Automática del Motor

- Fecha: 2026-04-10
- Estado: Implementado
- Alcance: Remover la recalibración automática periódica y su despliegue asociado

## 1. Contexto

El sistema incorporó un daemon de recalibración automática del motor (`motor-recalibration`) y un modo CLI `--recalibration-loop`.

En operación real se confirmó que esta recalibración periódica ya no se desea mantener. Además, al coexistir con el API de motor, aumentó la complejidad operativa y el riesgo de disputas sobre el controlador GPIO/PWM del motor.

## 2. Decisión

Se elimina por completo la recalibración automática.

Esto significa:

1. Ya no existirá el contenedor `motor-recalibration`.
2. Ya no existirá el modo `--recalibration-loop` en `adam.cli.motor_control`.
3. Ya no existirán los parámetros runtime exclusivos de recalibración automática.

## 3. Lo que sí permanece

No se elimina la calibración base del motor.

Se conserva:

- la calibración manual;
- la persistencia de `home_raw_angle`, `home_set_at` y `park_total_deg`;
- el uso de esa calibración persistida durante `capture_single_image` para mover el motor con encoder.

En otras palabras, se retira la recalibración periódica, pero no la referencia de calibración ya guardada.

## 4. Cambios implementados

Se removió:

- el servicio `motor-recalibration` de `docker-compose`;
- el flujo `_run_recalibration_once`;
- el flujo `_run_recalibration_loop`;
- la alarma de “recalibración automática completada”;
- los flags CLI `--recalibration-loop` y `--recalibration-loop-poll-sec`;
- los parámetros runtime:
  - `CAPTURE_MOTOR_RECALIBRATION_INTERVAL_HOURS`
  - `CAPTURE_MOTOR_RECALIBRATION_SKIP_BEFORE_CAPTURE_SEC`

## 5. Impacto esperado

- Menor complejidad de despliegue.
- Menor riesgo de contención del controlador del motor.
- Menor probabilidad de movimientos automáticos inesperados.
- El comportamiento de captura sigue dependiendo solo de la calibración persistida vigente.

## 6. Riesgos

- Si la referencia mecánica cambia con el tiempo, ya no habrá corrección automática periódica.
- Si en el futuro se necesita recalibrar, deberá hacerse manualmente.

## 7. Operación a partir de ahora

- Para mover en captura: se usa la calibración persistida actual.
- Para recalibrar: solo procedimiento manual.
- Para despliegue: no debe levantarse ningún servicio de recalibración automática.
