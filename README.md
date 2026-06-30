# Aquaculture Data Analysis Mechanism
Aquaculture Data Analysis Mechanism
Aquatic Data Analysis Module
Análisis Digital del Área Marina
Automated Deep Assessment 


# Aquaculture Data Analysis Mechanism

Este proyecto está diseñado para la captura y análisis de datos acuícolas, principalmente mediante imágenes obtenidas de cámaras conectadas a una Raspberry Pi. Utiliza procesamiento asíncrono y almacenamiento temporal para gestionar las tareas de captura y análisis.

## Componentes Principales

- **Adam**: Aplicación principal escrita en Python, expone una API (usualmente con FastAPI) para la gestión y captura de imágenes. Se ejecuta en el puerto `8076`.
- **Celery**: Librería y servicio para la ejecución de tareas asíncronas y periódicas, como la captura automática de imágenes cada cierto intervalo. 
- **Redis**: Servicio externo usado como broker y backend para Celery, gestionando la cola de tareas y resultados. Se ejecuta en el puerto `6379`.
- **PostgreSQL**: Base de datos relacional que almacena los metadatos (ruta, calidad, timestamps) de cada imagen capturada por Celery.

## Flujo de Trabajo

1. **Captura de imágenes**: Adam expone una API para capturar imágenes desde la cámara IMX708.
2. **Tareas periódicas**: Celery ejecuta tareas programadas (por ejemplo, captura cada 3 minutos) usando Redis como intermediario.
3. **Almacenamiento temporal**: Las imágenes capturadas se guardan en carpetas configurables, accesibles por Adam y Celery.

## Instalación y Configuración

1. Instala los paquetes del sistema necesarios para la cámara y el entorno Python.
2. Configura la cámara IMX708 en tu Raspberry Pi editando `/boot/firmware/config.txt`.
3. Instala y ejecuta Redis (`sudo apt install redis-server`).
4. Configura las variables de entorno en `.env` o usando los valores por defecto:
   - `CELERY_BROKER_URL=redis://localhost:6379/0`
   - `CELERY_RESULT_BACKEND=redis://localhost:6379/0`
   - `CAPTURE_HOST=http://localhost:8076`
   - `CAPTURE_OUTPUT_DIR=src/adam/tmp`
   - `IMAGE_STORAGE_DIR=/src/adam/tmp`
   - `POSTGRES_HOST=postgres` dentro de la red interna de Docker
   - `POSTGRES_HOST=localhost` para ejecución manual o servicios con `network_mode: host`
   - `POSTGRES_PORT=5432`
   - `POSTGRES_DB=adam`
   - `POSTGRES_USER=adam`
   - `POSTGRES_PASSWORD=superseguro`
5. Ejecuta Adam y Celery según lo definido en `.docker/docker-compose.yml` o manualmente.

## Ejecución de Servicios con Docker

Los archivos Docker están ubicados en la carpeta `.docker/`. El stack levanta Adam, Celery, Redis y PostgreSQL. Para ejecutar los servicios:

```bash
cd .docker
docker compose up
```

Para ejecutar en segundo plano:
```bash
cd .docker
docker compose up -d
```

Para detener los servicios:
```bash
cd .docker
docker compose down
```

Para eliminar los volúmenes (incluyendo los datos de PostgreSQL):
```bash
cd .docker
docker compose down -v
```

## Consultar Metadatos de Imágenes

Cada captura registrada por Celery queda almacenada en PostgreSQL y expuesta por la API:

- `GET /api/images`: Lista paginada con filtros (`camera_id`, `start_date`, `end_date`).
- `GET /api/images/{id}`: Recupera la metadata completa de una captura específica.

Esto permite correlacionar las rutas físicas en `src/adam/tmp` con la información contextual (calidad, motor, timestamps).

## Ejecución de Servicios (manual)

- Adam: `python3 -m adam.adam`
- Celery Worker: `celery -A adam.celery_app:celery_app worker --beat --loglevel=info`
- Redis: Se ejecuta como servicio externo o contenedor Docker.

## Estructura de Carpetas

- `src/adam/adam.py`: Lógica principal de la API.
- `src/adam/celery_app.py`: Configuración de Celery.
- `src/adam/tasks/capture.py`: Tareas de captura de imágenes.
- `src/adam/sensors/`: Integración del ADS1115 con sensor de voltaje y ACS712.

## Sensores de Voltaje y Corriente

Se integró un paquete reutilizable en `src/adam/sensors/` para leer:

- Voltaje por ADS1115 usando el canal `A0` y un `scale_factor` configurable.
- Corriente por ACS712 usando el canal `A1`, con calibración de punto cero.

La configuración por defecto está en `src/adam/config/sensors/sensors.yaml`.

### CLI de prueba

Si ejecutas desde el repositorio sin instalar el paquete:

```bash
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --once
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --calibrate-current
PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --show-config
```

Si el proyecto está instalado como paquete, también queda disponible:

```bash
adamsensors --once
```

## Guardian de Sobrecorriente

Se añadió un proceso dedicado `sensor-guardian` para monitorear los sensores en continuo y disparar un `safety trip` por sobrecorriente.

Importante: el guardian no usa un lector distinto. Reutiliza el mismo CLI [sensor_monitor.py](/home/id/cameraproyect/prueba/adam/src/adam/cli/sensor_monitor.py#L1) y el mismo stack `ADS1115Reader -> ElectrolysisSensorSuite` que usas manualmente cuando ejecutas `adamsensors`.

En Raspberry Pi 5, Blinka usa `lgpio` y abre `gpiochip` directamente. Por eso el contenedor `sensor-guardian` quedó con privilegios de hardware suficientes en `docker-compose.yml`.

- CLI manual: `adamguardian --once` o `PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --guardian --once`
- Compose: el servicio `sensor-guardian` quedó definido en `.docker/docker-compose.yml`
- API de estado: `GET /api/safety/status`
- Reset manual del latch: `POST /api/safety/reset`

Comportamiento:

- si la corriente supera el umbral configurado por `SAFETY_CURRENT_LIMIT_A`, el guardian activa `SAFETY_TRIP_ACTIVE`
- llama `POST /api/motor/stop`
- bloquea nuevos `forward/backward`
- impide nuevas capturas desde `celery`

La configuración base del guardian se define en `.env.example` y se aplica desde tu `.env`:

- `SAFETY_CURRENT_LIMIT_A=3.0`
- `SAFETY_GUARDIAN_POLL_SEC=0.5`
- `SAFETY_GUARDIAN_TRIGGER_COUNT=3`
- `SAFETY_GUARDIAN_ALARM_ENABLED=1`

Si necesitas un override sin tocar `.env`, `runtime.json` tambien puede definir:

- `SAFETY_CURRENT_LIMIT_A`
- `SAFETY_GUARDIAN_TRIGGER_COUNT`
- `SAFETY_TRIP_ACTIVE`

`runtime.json` sigue guardando ademas el latch del trip (`SAFETY_TRIP_*`). `SAFETY_GUARDIAN_POLL_SEC` y `SAFETY_GUARDIAN_ALARM_ENABLED` permanecen en `.env`.

La metadata detallada del evento de sobrecorriente (`current_a`, `voltage_v`, `power_w`, `trip_limit_a`) se envia por la alarma del guardian; no se persiste ya en `runtime.json`.

Por `config_update`, `SAFETY_TRIP_ACTIVE=false` funciona como reset remoto del latch. `SAFETY_TRIP_ACTIVE=true` activa un trip manual con `reason=manual safety trip` y `source=runtime-config`.

## Notas

- No se usa la librería `redis` directamente en el código, solo como servicio para Celery.
- Adam y Celery se comunican mediante Redis.
- El proyecto está preparado para ejecutarse en Raspberry Pi y aprovechar hardware específico de cámaras.
1. Instala los paquetes del sistema que exponen `libcamera` y `picamera2`:




![alt text](image.png)
