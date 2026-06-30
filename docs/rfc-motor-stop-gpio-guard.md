# RFC: Parada temprana del motor por GPIO guard durante avance

- Fecha: 2026-03-06
- Estado: Implementado
- Alcance: Adam (tarea Celery de captura, CLI de prueba de motor)

## 1. Contexto
El flujo de captura activa el motor hacia adelante por un tiempo fijo, espera, toma una foto, espera y luego retrocede. Para proteger el avance se usan dos entradas digitales, GPIO 22 y 27 (en low por defecto). Si cualquiera pasa a high, el motor debe detenerse y el tiempo real de avance debe usarse para ajustar el retroceso.

## 2. Objetivos
- Leer GPIO 22 y 27 durante el avance.
- Detener el motor si cualquiera de los dos GPIO se encuentra en estado alto.
- Ajustar la duración del retroceso al tiempo real de avance cuando ocurra la detención por GPIO.
- Mantener el flujo de captura sin cambios de orden.

## 3. No objetivos
- Modificar el orden de la secuencia (avance, espera, foto, espera, retroceso).
- Cambiar el controlador de motor o el stack de GPIO.
- Implementar interrupciones o debounce por hardware/software en los GPIO.

## 4. Diseño e implementación
### 4.1 Lectura de GPIO durante avance
Se agrega un lector de GPIO basado en `gpiod` en la tarea de captura y en el CLI de prueba. Los GPIO se consultan en un loop con intervalo configurable. Si cualquiera de las entradas es alta, se invoca `POST /api/motor/stop`, se marca `stopped_early` y se calcula el tiempo real de avance para ajustar el retroceso.

### 4.2 Configuración
Nuevas variables de entorno (con defaults):
- `CAPTURE_MOTOR_GUARD_GPIO_A`: GPIO de entrada A (default 22).
- `CAPTURE_MOTOR_GUARD_GPIO_B`: GPIO de entrada B (default 27).
- `CAPTURE_MOTOR_GUARD_CHIP_NAME`: chip gpiod para el guard (default `gpiochip0`).
- `CAPTURE_MOTOR_GUARD_POLL_SEC`: intervalo de sondeo en segundos (mínimo efectivo 0.05).

### 4.3 Comportamiento ante fallos
Si el guard no se puede inicializar o falla la lectura, el avance vuelve al comportamiento por duración fija.

## 5. Cambios en código
- `src/adam/tasks/capture.py`: lector de GPIO guard, nuevos defaults/env y condición de parada por GPIO dentro de `_run_forward_with_gpio_guard`.
- `src/adam/cli/motor_control.py`: guard de GPIO y flag `--guard-poll-sec` para pruebas manuales.
- `src/adam/runtime_config.py`: whitelist de `CAPTURE_MOTOR_GUARD_POLL_SEC`.
- `docs/rfc-motor-stop-gpio-guard.md`: este documento.

## 6. Consideraciones y riesgos
- El guard de GPIO usa polling; la latencia depende de `CAPTURE_MOTOR_GUARD_POLL_SEC`.
- Si `gpiod` no está disponible o falla la inicialización, el guard se desactiva y el avance sigue por tiempo fijo.
- No hay debounce; entradas ruidosas podrían provocar paradas tempranas.

## 7. Pruebas
- No se ejecutaron pruebas automatizadas.
- Prueba manual recomendada: activar el avance con el guard habilitado y forzar GPIO 22 o 27 a high para verificar la detención y el ajuste del retroceso.
