# RFC: Sistema de Streaming de Webcam con FastAPI

**Versión:** 1.0  
**Fecha:** 2024  
**Estado:** Borrador  

## 1. Resumen Ejecutivo

Este documento describe la implementación de un sistema de streaming de video en tiempo real que permite acceder al feed de una webcam USB a través de una API REST construida con FastAPI. El proyecto utilizará `uv` como gestor de dependencias y OpenCV para el manejo de video.

## 2. Objetivos

### 2.1 Objetivo Principal
Desarrollar una API que permita:
- Detectar webcams USB conectadas al sistema
- Transmitir video en tiempo real a través de endpoints HTTP
- Proporcionar endpoints REST para gestión de cámaras

### 2.2 Objetivos Secundarios
- Gestión de múltiples cámaras
- Configuración de parámetros de video (resolución, FPS)
- Manejo robusto de errores y desconexiones

## 3. Arquitectura del Sistema

### 3.1 Componentes Principales

#### 3.1.1 Gestor de Cámaras (WebcamManager)
- **Responsabilidad:** Detección, inicialización y gestión de webcams
- **Funcionalidades:**
  - Detectar cámaras USB disponibles
  - Inicializar captura de video
  - Cambiar entre cámaras
  - Configurar parámetros de video

#### 3.1.2 API REST (FastAPI)
- **Responsabilidad:** Exponer endpoints para interactuar con el sistema
- **Endpoints propuestos:**
  ```
  GET  /video_feed          - Stream MJPEG de video
  GET  /api/cameras         - Lista cámaras disponibles  
  GET  /api/camera/info     - Info de cámara activa
  POST /api/camera/select   - Seleccionar cámara
  GET  /api/health         - Estado del sistema
  ```

#### 3.1.3 Procesador de Video
- **Responsabilidad:** Captura y codificación de frames
- **Funcionalidades:**
  - Captura continua de frames
  - Conversión a formato MJPEG
  - Optimización de calidad/rendimiento

### 3.2 Flujo de Datos

```
[Webcam USB] → [OpenCV Capture] → [Frame Processing] → [MJPEG Stream] → [FastAPI Response] → [Cliente API]
```

## 4. Especificaciones Técnicas

### 4.1 Tecnologías y Dependencias

#### 4.1.1 Gestor de Dependencias
- **uv:** Gestor de paquetes y entornos virtuales de Python
- **Ventajas:** Velocidad, resolución de dependencias, compatibilidad

#### 4.1.2 Dependencias Principales
```toml
[project]
dependencies = [
    "fastapi>=0.104.0",
    "uvicorn>=0.24.0", 
    "opencv-python>=4.8.0",
    "python-multipart>=0.0.6"
]
```

#### 4.1.3 Dependencias de Desarrollo
```toml
[project.optional-dependencies]
dev = [
    "pytest>=7.4.0",
    "pytest-asyncio>=0.21.0",
    "black>=23.0.0",
    "ruff>=0.1.0"
]
```

### 4.2 Formatos de Video

#### 4.2.1 Stream de Salida
- **Formato:** Motion JPEG (MJPEG)
- **Resolución por defecto:** 640x480
- **FPS por defecto:** 30
- **Content-Type:** `multipart/x-mixed-replace`

#### 4.2.2 Configuraciones Soportadas
| Resolución | FPS | Uso Recomendado |
|------------|-----|-----------------|
| 320x240    | 30  | Baja calidad    |
| 640x480    | 30  | Estándar        |
| 1280x720   | 30  | Alta calidad    |
| 1920x1080  | 15  | Full HD         |

## 5. Estructura del Proyecto

```
adam/
├── src/adam/
│   ├── __init__.py
│   ├── adam.py              # Archivo principal FastAPI
│   ├── camera_manager.py    # Gestión de cámaras
│   └── video_processor.py   # Procesamiento de video
├── docs/
│   ├── rfc-webcam-streaming.md
│   └── api-documentation.md
├── tests/
│   ├── test_camera_manager.py
│   └── test_api.py
├── pyproject.toml           # Configuración uv
└── README.md
```

## 6. APIs y Contratos

### 6.1 Endpoint de Video Stream
```http
GET /video_feed
Content-Type: multipart/x-mixed-replace; boundary=frame
```

### 6.2 API de Información
```json
GET /api/cameras
{
  "cameras": [
    {"id": 0, "name": "USB Camera", "active": true},
    {"id": 1, "name": "Integrated Camera", "active": false}
  ]
}
```

### 6.3 API de Configuración
```json
POST /api/camera/select
{
  "camera_id": 0,
  "resolution": [640, 480],
  "fps": 30
}
```

## 7. Consideraciones de Implementación

### 7.1 Manejo de Errores
- **Cámara no disponible:** Respuesta HTTP 404
- **Error de captura:** Respuesta HTTP 500  
- **Parámetros inválidos:** Respuesta HTTP 400
- **Reconexión automática:** Reintentos cada 5 segundos

### 7.2 Optimización de Rendimiento
- **Threading:** Captura de video en hilo separado
- **Buffer:** Gestión de buffer circular para frames
- **Compresión:** Ajuste dinámico de calidad JPEG

### 7.3 Seguridad
- **CORS:** Configuración para desarrollo local
- **Rate Limiting:** Prevenir abuse de endpoints
- **Validación:** Sanitización de parámetros de entrada

## 8. Plan de Desarrollo

### 8.1 Fase 1: Core Básico
- [ ] Configuración del proyecto con uv
- [ ] Detección básica de webcam
- [ ] Streaming MJPEG simple
- [ ] Endpoint básico de FastAPI

### 8.2 Fase 2: API Completa  
- [ ] Gestión de múltiples cámaras
- [ ] Endpoints de configuración
- [ ] Manejo de errores robusto
- [ ] Logging y monitoring

### 8.3 Fase 3: Optimización
- [ ] Mejoras de rendimiento
- [ ] Testing automatizado
- [ ] Documentación API completa
- [ ] Rate limiting y seguridad

## 9. Criterios de Aceptación

### 9.1 Funcionales
- ✅ Detecta automáticamente webcams USB
- ✅ Transmite video en tiempo real sin lag perceptible
- ✅ Permite cambiar entre cámaras disponibles
- ✅ API REST completamente funcional

### 9.2 No Funcionales
- ✅ Latencia < 100ms en red local
- ✅ Uso de CPU < 50% con una cámara activa
- ✅ Memoria estable (sin memory leaks)
- ✅ Startup time < 3 segundos

## 10. Riesgos y Mitigaciones

| Riesgo | Probabilidad | Impacto | Mitigación |
|--------|--------------|---------|------------|
| Drivers webcam incompatibles | Media | Alto | Testing con múltiples dispositivos |
| Alto uso de CPU | Alta | Medio | Optimización de codificación |
| Desconexión de cámara | Media | Medio | Reconexión automática |

## 11. Comandos de uv para el Proyecto

### 11.1 Inicialización
```bash
# Crear proyecto
uv init adam
cd adam

# Agregar dependencias principales
uv add fastapi uvicorn opencv-python python-multipart

# Agregar dependencias de desarrollo  
uv add --dev pytest pytest-asyncio black ruff
```

### 11.2 Ejecución
```bash
# Ejecutar servidor de desarrollo
uv run uvicorn src.adam.adam:app --reload --host 0.0.0.0 --port 8000

# Ejecutar tests
uv run pytest

# Formatear código
uv run black src/
uv run ruff check src/
```

---

**Próximos pasos:** Una vez aprobado este RFC, proceder con la implementación comenzando por la Fase 1.
