# Guía de uso de rutas con `curl`

Base de ejemplo: `BASE_URL=http://localhost:8076`. Sustituye `localhost` o el puerto si tu servicio corre en otra dirección.

En todos los comandos puedes definir la variable de entorno:

```bash
BASE_URL=http://localhost:8076
```

y luego usar `$BASE_URL` para evitar repetir la URL.

## Captura de imágenes

- **Captura estática con calidad personalizada**
  ```bash
  curl "$BASE_URL/api/camera/still?quality=95" -o still.jpg
  ```
  Parámetros opcionales:
  - `quality`: 10-100 (calidad JPEG, por defecto 90)
  - `mode`: modo de cámara específico para la captura

## Información de la cámara

- **Información detallada de la cámara activa**
  ```bash
  curl "$BASE_URL/api/camera/info"
  ```
  Devuelve información sobre la cámara activa: ID, resolución, FPS, modo activo, zoom, etc.

## Monitoreo del sistema

- **Chequeo de salud general**
  ```bash
  curl "$BASE_URL/api/health"
  ```
  Devuelve el estado del sistema, número de cámaras detectadas y cámara activa.

## Script rápido de ejemplo

```bash
BASE_URL=http://localhost:8076

# Verificar salud del sistema
curl "$BASE_URL/api/health"

# Obtener información de la cámara
curl "$BASE_URL/api/camera/info"

# Capturar una imagen estática
curl -o snapshot.jpg "$BASE_URL/api/camera/still?quality=90"
```

Este flujo verifica el sistema, obtiene información de la cámara y captura una imagen estática.
