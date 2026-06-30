# RFC: Plataforma Dockerizada con PostgreSQL para Catálogo de Imágenes

**Versión:** 1.0  
**Fecha:** 2024  
**Estado:** Borrador  

## 1. Resumen Ejecutivo

Este documento define cómo contenedizar Adam y Celery junto con un servicio de PostgreSQL para persistir metadatos de las imágenes generadas periódicamente por Celery. El objetivo principal es conservar en una base de datos la ruta y la información contextual de cada captura, manteniendo los archivos físicos en un volumen compartido y accesible para la API.

## 2. Objetivos

### 2.1 Objetivo Principal
- Proveer una solución dockerizada que ejecute Adam, Celery, Redis y PostgreSQL, donde cada imagen capturada por Celery quede registrada en una tabla `image_captures` con su nombre de archivo, ruta y atributos relevantes.

### 2.2 Objetivos Secundarios
- Estandarizar la estructura de directorios para imágenes y exponerla como volumen compartido.
- Facilitar consultas posteriores desde la API (listados, filtros, estadísticas).
- Permitir auditoría básica (quién/qué tarea generó la imagen, calidad, timestamps).
- Habilitar migraciones reproducibles mediante Alembic o equivalente.

## 3. Alcance y Suposiciones

- Se parte del `docker-compose.yml` existente en `.docker/`.
- Adam continuará siendo la API FastAPI y Celery seguirá capturando imágenes vía `capture_single_image`.
- La ruta base de imágenes será `../src/adam/tmp` (host) montada como `/src/adam/tmp` en los contenedores.
- No se almacenarán blobs en PostgreSQL; solo metadatos y rutas relativas.
- Redis sigue siendo el broker/result backend. PostgreSQL **no** reemplaza a Redis.

## 4. Arquitectura Propuesta

```
┌──────────┐     ┌────────┐     ┌────────────┐
│  Camera  │ --> │  Adam  │ --> │ Shared Vol │
└──────────┘     └──┬─────┘     └────┬───────┘
                    │               │
            ┌───────▼───────┐       │
            │ Celery Worker │-------┘  (escribe imágenes)
            └───────┬───────┘
                    │ (INSERT)
            ┌───────▼────────┐
            │  PostgreSQL     │  (metadatos)
            └────────────────┘
```

### 4.1 Componentes

| Componente | Rol | Consideraciones |
|------------|-----|-----------------|
| Adam (FastAPI) | Expone APIs de captura y consulta de metadatos | Necesita credenciales de PostgreSQL para leer registros. |
| Celery Worker | Ejecuta `capture_single_image` y registra metadatos | Usa la misma imagen de Adam para compartir dependencias. |
| Redis | Broker/resultado | Configuración actual se mantiene. |
| PostgreSQL | Persistencia de metadatos | Servicio nuevo, con volumen dedicado para datos y backups. |
| Volumen imágenes | `/src/adam/tmp` | Montado en Adam y Celery para lectura/escritura. |

## 5. Diseño de Persistencia

### 5.1 Estructura de Directorios

- `src/adam/tmp/<año>/<mes>/<día>/foto_<timestamp>.jpg`
- Celery garantiza la creación de subdirectorios.
- El valor almacenado en BD será una ruta relativa (`<año>/<mes>/<día>/foto_...jpg`) más la ruta absoluta calculable (`/src/adam/tmp/<ruta_relativa>`).

### 5.2 Esquema `image_captures`

| Campo | Tipo | Descripción |
|-------|------|-------------|
| `id` | `UUID` | PK generado por aplicación. |
| `filename` | `TEXT` | Nombre del archivo (`foto_20240312_101530.jpg`). |
| `relative_path` | `TEXT` | Ruta respecto a `/src/adam/tmp`. |
| `absolute_path` | `TEXT` | Ruta absoluta (para depuración). |
| `captured_at` | `TIMESTAMPTZ` | Fecha/hora en UTC de la captura. |
| `capture_task_id` | `TEXT` | ID de tarea Celery (`self.request.id`). |
| `camera_id` | `TEXT NULL` | Identificador lógico de cámara/motor. |
| `quality` | `SMALLINT` | Valor `CAPTURE_QUALITY`. |
| `metadata` | `JSONB` | Campos opcionales (motor, velocidad, notas). |

Índices recomendados:
- `idx_image_captures_captured_at`
- `idx_image_captures_camera_id`

### 5.3 Inserción desde Celery

1. Tras guardar la imagen en disco, derivar `relative_path`.
2. Abrir conexión PostgreSQL usando pool (SQLAlchemy/asyncpg/psycopg).
3. Ejecutar `INSERT INTO image_captures (...) VALUES (...)`.
4. Retornar el registro (o al menos el `id`) para logging.

### 5.4 Lectura desde Adam

- Nuevos endpoints (`GET /api/images`, `GET /api/images/{id}`) consumirán PostgreSQL.
- Se podrán filtrar por rango de fechas, cámara, calidad o estado de procesamiento.

## 6. Configuración Docker Compose

### 6.1 Variables de Entorno

Agregar al `.env` y reutilizar en compose:
```
POSTGRES_HOST=postgres
POSTGRES_PORT=5432
POSTGRES_DB=adam
POSTGRES_USER=adam
POSTGRES_PASSWORD=superseguro
IMAGE_STORAGE_DIR=/src/adam/tmp
```

### 6.2 Servicio PostgreSQL

```yaml
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_DB: ${POSTGRES_DB}
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    ports:
      - "5432:5432"
    volumes:
      - pg-data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER} -d ${POSTGRES_DB}"]
      interval: 10s
      timeout: 5s
      retries: 5
```

### 6.3 Actualización de Servicios Existentes

- **Adam y Celery**
  - Añadir variables `POSTGRES_*` y `IMAGE_STORAGE_DIR`.
  - Montar `../src/adam/tmp:/src/adam/tmp`.
  - Dependencias: agregar `depends_on: [postgres, redis]`.
- **Red**: mantener la red por defecto o definir `networks: [backend]` para aislar servicios.
- **Volúmenes**: declarar `pg-data` y `images-data` (este último ya existe implícitamente; se puede formalizar para portabilidad).

## 7. Flujo de Datos y Eventos

1. Celery ejecuta `capture_single_image` cada N minutos.
2. La imagen se escribe en `/src/adam/tmp/<fecha>/`.
3. Celery construye un payload con ruta, parámetros y `self.request.id`.
4. Se inserta registro en PostgreSQL.
5. Adam expone endpoints para consultar.
6. Servicios externos pueden descargar la imagen conociendo el path relativo (vía endpoint que sirva archivos o a través de NFS compartido).

## 8. Plan de Implementación

| Fase | Actividades | Resultado |
|------|-------------|-----------|
| 1. Infraestructura Docker | Añadir servicio Postgres, variables y volúmenes. | `docker compose up` levanta los cuatro servicios. |
| 2. Persistencia en código | Crear módulo DB (SQLAlchemy o psycopg), modelo `ImageCapture`, repositorio y migraciones iniciales. | Tabla creada mediante Alembic. |
| 3. Integración Celery | Actualizar `capture_single_image` para registrar metadatos y manejar reintentos transitorios de BD. | Cada tarea produce un registro consistente. |
| 4. API de Consulta | Endpoints en Adam + filtros + paginación + pruebas. | Consumidores pueden listar y buscar imágenes. |
| 5. Observabilidad | Dashboard básico (Grafana/Loki opcional) y alertas sobre fallos de inserción. | Operación monitoreada. |

## 9. Operación y Seguridad

- **Backups**: Programar `pg_dump` diario del volumen `pg-data`.
- **Mantenimiento**: Rotar imágenes antiguas con script que respete registros en BD.
- **Credenciales**: Gestionar `POSTGRES_PASSWORD` vía `.env` y secret store en despliegues productivos.
- **TLS**: Opcional inicialmente; puede añadirse con reverse proxy externo.

## 10. Riesgos y Mitigaciones

| Riesgo | Impacto | Mitigación |
|--------|---------|------------|
| Saturación de disco por imágenes | Alto | Implementar política de retención + métricas de uso. |
| Fallo en BD detiene inserciones | Medio | Reintentos con backoff + alertas + cola de compensación. |
| Inconsistencia entre disco y BD | Medio | Scripts de reconciliación que comparen filesystem vs registros. |
| Coste operativo en Raspberry Pi | Medio | Evaluar recursos; permitir despliegue híbrido (API fuera del Pi). |

## 11. Checklist de Entregables

- [ ] `docs/rfc-docker-postgres-metadata.md` aprobado.
- [ ] `.env` y `docker-compose.yml` actualizados.
- [ ] Migración inicial creada (`alembic revision --autogenerate`).
- [ ] Pruebas unitarias/integración para repositorio de metadatos.
- [ ] Endpoint de listado documentado en `README.md`.
- [ ] Procedimiento de backup descrito en `docs/`.

---

**Próximos pasos:** Validar este RFC, crear la migración y actualizar los servicios dockerizados para iniciar la fase de implementación.
