# RFC: CLI de sensores ADS1115/ACS712 para lectura de voltaje y corriente

- Fecha: 2026-03-20
- Estado: Implementado
- Alcance: Adam (CLI de sensores, paquete `adam.sensors`, configuración YAML)

## 1. Contexto
Se necesitaba portar al proyecto Adam la lógica existente en `NexWaterNew` para leer:

- voltaje usando un `ADS1115`
- corriente usando un `ACS712`

El objetivo inicial fue habilitar una ruta de prueba local por CLI antes de integrar los sensores al flujo de Docker o a la API HTTP.

## 2. Objetivos
- Reutilizar la lógica de lectura del `ADS1115` y del `ACS712` dentro del proyecto principal.
- Exponer un CLI simple para:
  - mostrar una lectura única
  - monitorear varias lecturas
  - calibrar el punto cero del sensor de corriente
  - inspeccionar la configuración efectiva
- Centralizar la configuración en un archivo YAML del proyecto.
- Mantener compatibilidad con la versión actual de `adafruit-circuitpython-ads1x15`.

## 3. No objetivos
- Integrar todavía los sensores al contenedor Docker.
- Exponer todavía endpoints FastAPI para sensores.
- Persistir automáticamente la calibración desde el CLI.
- Implementar control PID o la lógica completa de electrólisis del proyecto antiguo.

## 4. Diseño e implementación
### 4.1 Componentes nuevos
Se implementaron los siguientes módulos:

- `src/adam/sensors/ads1115.py`: lector compartido del ADC, escaneo de direcciones `0x48` a `0x4B`, lectura por canal y diagnósticos.
- `src/adam/sensors/voltage.py`: lectura raw y escalado del canal de voltaje.
- `src/adam/sensors/current.py`: lectura del ACS712, sensibilidad por modelo (5A, 20A, 30A) y calibración de `zero_offset`.
- `src/adam/sensors/service.py`: fachada `ElectrolysisSensorSuite` para obtener un snapshot combinado de voltaje, corriente y potencia.
- `src/adam/cli/sensor_monitor.py`: CLI de operación manual.

### 4.2 Configuración
Se agregó `src/adam/config/sensors/sensors.yaml` con esta configuración base:

- `ads1115.address`: dirección fija opcional.
- `ads1115.addresses`: direcciones candidatas para el escaneo.
- `voltage.channel`: por defecto `A0`.
- `voltage.scale_factor`: factor de escalado del divisor de voltaje.
- `current.channel`: por defecto `A1`.
- `current.model`: por defecto `30` (ACS712-30A).
- `current.zero_offset`: offset manual opcional en voltios.
- `current.inverted`: invierte el signo de la corriente si el sensor está montado al revés.

La configuración tomada del proyecto antiguo fue:

- voltaje en `A0`
- corriente en `A1`
- factor de escala `8.0`
- modelo `ACS712-30A`

## 5. Compatibilidad con librerías
Durante la implementación se encontró un cambio relevante en `adafruit-circuitpython-ads1x15 3.x`:

- la API vieja exponía `ADS.P0`, `ADS.P1`, etc.
- la API nueva expone `Pin.A0`, `Pin.A1`, etc.

Por eso el adaptador local quedó preparado para resolver ambas variantes y evitar que el código dependa de una sola versión del driver.

## 6. Flujo de calibración de corriente
El CLI soporta calibración con `--calibrate-current`.

Flujo esperado:

1. dejar el ACS712 con `0 A` reales
2. ejecutar la calibración
3. capturar el `zero_offset` calculado
4. usar ese valor durante la sesión o fijarlo manualmente en YAML

Ejemplo:

```bash
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --calibrate-current --once
```

La calibración del CLI es actualmente **en memoria**. Si se ejecuta luego otro proceso nuevo sin `--calibrate-current`, el sistema vuelve al offset por defecto (`vcc/2`) salvo que `current.zero_offset` esté definido en el YAML.

## 7. Uso del CLI
### 7.1 Mostrar configuración
```bash
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --show-config
```

### 7.2 Leer una sola vez
```bash
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --once
```

### 7.3 Monitorear varias lecturas
```bash
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --iterations 10 --interval 1
```

### 7.4 Calibrar y luego leer
```bash
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --calibrate-current --iterations 10 --interval 1
```

### 7.5 Campos de salida
La salida humana del CLI incluye:

- `Vadc`: lectura raw del canal de voltaje
- `Vreal`: voltaje escalado
- `Vacs`: voltaje raw del ACS712
- `I`: corriente calculada en amperios
- `P`: potencia calculada

## 8. Consideraciones operativas
- Si `i2cdetect -y 1` no muestra nada, el problema es de cableado o alimentación, no del CLI.
- El `zero_offset` es un valor en **voltios**, no en amperios.
- El `zero_offset` correcto depende del hardware real, de la alimentación y de la orientación del sensor.
- En las pruebas manuales se observó que el offset real no coincidía con `vcc/2`, por lo que fue necesario calibrar el sensor y usar un `zero_offset` medido en la Raspberry de prueba.
- Si la corriente aparece con signo invertido, debe activarse `current.inverted: true`.

## 9. Dependencias
Se añadieron al proyecto:

- `adafruit-blinka`
- `adafruit-circuitpython-ads1x15`

Estas dependencias se sincronizan con `uv sync`.

## 10. Cambios en código
- `pyproject.toml`: nuevas dependencias y script `adamsensors`.
- `src/adam/sensors/`: nuevo paquete de sensores.
- `src/adam/cli/sensor_monitor.py`: CLI de pruebas.
- `src/adam/config/sensors/sensors.yaml`: configuración base.
- `src/adam/__init__.py`: import perezoso para no cargar toda la API al importar `adam`.
- `src/adam/test/test_sensors.py`: pruebas de conversión y snapshot.
- `src/adam/test/test_ads1115_compat.py`: prueba de compatibilidad con la API actual del driver Adafruit.

## 11. Riesgos y limitaciones
- La calibración no se persiste automáticamente.
- Un `zero_offset` incorrecto produce lecturas falsas de corriente.
- Un ACS712 de 30A tiene poca resolución relativa para corrientes pequeñas.
- Si el ADS1115 está alimentado a 3.3V, debe verificarse que la salida analógica del ACS712 nunca exceda el rango seguro de entrada del ADC.

## 12. Pruebas realizadas
- Pruebas unitarias del paquete de sensores y de compatibilidad con la librería Adafruit.
- Prueba manual de escaneo I2C y detección de dirección `0x48`.
- Prueba manual de calibración del ACS712.
- Prueba manual de lectura continua desde el CLI.

## 13. Siguientes pasos sugeridos
- Guardar automáticamente el `zero_offset` desde el CLI.
- Exponer una ruta `/api/sensors` en FastAPI.
- Integrar el flujo de sensores al contenedor Docker.
