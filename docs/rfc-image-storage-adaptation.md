# RFC: Adaptación del flujo de guardado de imágenes

- Fecha: 2025-01-15
- Estado: Borrador
- Alcance: Estandarizar cómo guardamos imágenes localmente y en base de datos tomando como referencia `das-app`

## 1. Contexto
`das-app` captura frames de la cámara, los convierte a `numpy` y los procesa en `CountManager`. Cada captura se guarda como un `.jpg` en `count_dataset` y se genera un `.json` homónimo con el resultado del detector. Para enviar datos al backend, `UploadManager` arma un `multipart/form-data` con el archivo `image/jpeg` y metadatos serializados (`mediaAttributes`, `companyId`, `colonies`).  
En nuestro proyecto principal todavía no registramos detecciones, solo queremos alinear el manejo de archivos y enriquecer la metadata (rutas, `device_id`, `firmware_version`) que se guarda en Postgres.

## 2. Hallazgos en `das-app`
### Captura y guardado local (src/das_app/domain/count_manager.py)
- Conversión `RGB -> BGR` usando `cv2.cvtColor` antes de `cv2.imwrite` para mantener colores correctos.
- Nombre del archivo: `Compact_<timestamp>.jpg`, donde el timestamp está en UTC ISO8601 con sufijo `Z`. Esto evita colisiones y conserva trazabilidad.
- Directorio fijo `count_dataset` (configurable mediante `config.yaml` vía `registry.py`).
- JSON asociado comparte el mismo prefijo y contiene la respuesta completa del detector (`boxes`, `count`, `labels`, etc.).

### Serialización para detección (src/das_app/utils/utils_count.py)
- Dos caminos: `numpy_to_base64` y `numpy_to_bytes`.
- Siempre fuerza `RGB`, guarda en buffer `BytesIO` como `JPEG` y luego serializa (para bytes o base64).
- Peticiones HTTP (`c_count` / `c_count_typed`) envían `files={"file": ("image.jpeg", <bytes>, "image/jpeg")}`.

### Pipeline de subida (src/das_app/infra/upload)
- `collect_pairs` empareja cada `.jpg` con su `.json` homónimo.
- `UploadManager` abre la imagen con PIL solo para tamaño (`mediaAttributes`), lee el JSON en memoria y lo serializa como texto dentro de `colonies`.
- Payload `multipart/form-data` final:
  - Campo `image`: binario JPEG.
  - `mediaAttributes`: JSON string `{ "width": W, "height": H }`.
  - `companyId`: string.
  - `colonies`: JSON string con el contenido completo del `.json` local.
  - `adminpass` opcional si `auth_activate=false`.
- Cliente (`UploadClient`) maneja `Authorization: Bearer <JWT>` cuando la autenticación está activa.

## 3. Propuesta de adaptación
### 3.1 Guardado local
1. Mantener un directorio dedicado (p. ej. `count_dataset` o configurable en `.env`).
2. Generar nombres `DeviceAlias_<UTC ISO8601>.jpg` usando la misma normalización de `CountManager` para compatibilidad con pipelines existentes.
3. Convertir frames `numpy` a `RGB`, luego `cv2.imwrite(..., cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))` para que OpenCV escriba correctamente.
4. (Opcional) Mantener un `.json` homónimo si en el futuro guardamos predicciones, pero por ahora basta con registrar metadata ligera (timestamp, `deviceId`, motor, etc.) dentro de la propia base de datos.
5. Guardar los ficheros con `ensure_ascii=False` si se generan etiquetas localizadas más adelante.

### 3.2 Persistencia en base de datos
#### Estado actual en Adam
En este repositorio ya existe la tabla `image_captures` (modelo `ImageCapture`) con:
- `filename`, `relative_path`, `absolute_path`
- `captured_at`, `capture_task_id`, `camera_id`, `quality`
- `device_id`, `firmware_version`
- `capture_metadata` (JSON)

Equivalencias con el modelo sugerido originalmente en este RFC:
- `file_name` → `filename`
- `file_path` → `relative_path`

La propuesta para este proyecto es **extender `image_captures`** en vez de crear una nueva tabla `images`, para reducir migraciones y mantener compatibilidad con los endpoints `/api/images`.

#### Fase 1 (implementar ahora)
Extender `image_captures` con:
| Campo | Tipo | Nota |
| --- | --- | --- |
| `hash_sha256` | char(64) | Checksum del JPEG para integridad y detección de duplicados (indexado). |
| `media_attributes` | jsonb | `{ "width": W, "height": H }` para consultar sin abrir el archivo. |
| `file_format` | text | Por ahora `jpeg` (o derivable por extensión). |
| `file_source` | text | `local_camera` (futuro: `cloud_upload`, etc.). |

Notas:
- No se aplicará `UNIQUE(hash_sha256)` en esta fase: primero queremos **medir** cuántos duplicados reales existen y decidir la política (ignorar, enlazar o bloquear).
- No se almacenarán BLOBs en Postgres; se mantiene filesystem como fuente de verdad.

#### Fase 2 (cuando integremos subida a AWS)
- Añadir tracking de destino en `image_captures`:
  - `upload_status` (`pending`/`uploaded`/`failed`)
  - `uploaded_at` (timestamptz)
  - `storage_provider` (`s3`)
  - `s3_bucket`, `s3_key`, `s3_etag`, `s3_version_id` (text)
- Nueva tabla `upload_attempts` para auditoría/reintentos (provider, request_id, status_code, body/error, timestamps).
- Seguir usando filesystem + S3; **no** agregar `image_assets` (`bytea`) salvo requerimiento explícito de operación offline sin S3/FS confiable.

### 3.3 Flujo para APIs externas (Fase 2)
1. Reutilizar helper estilo `numpy_to_bytes` para crear buffers JPEG consistentes.
2. Construir payload `multipart/form-data` con las mismas claves que espera el backend (`image`, `mediaAttributes`, `companyId`); el campo `colonies` solo se enviará cuando exista un JSON de detecciones.
3. Almacenar la respuesta HTTP íntegra (status, body) en una tabla `upload_attempts` para auditoría.
4. Si necesitamos exponer las imágenes vía API propia, devolver URLs firmadas que lean desde `count_dataset` (o bucket) y adjuntar los metadatos almacenados en Postgres.

### 3.4 Sincronización local ↔ BD
#### Fase 1 (implementar ahora)
- Al guardar cada captura:
  1. Persistir el archivo JPEG en disco.
  2. Calcular `hash_sha256` del JPEG.
  3. (Opcional recomendado) Calcular `media_attributes` (ancho/alto).
  4. Insertar registro en BD con ruta + hash + metadatos operativos.

#### Fase 2 (cuando integremos subida a AWS)
- `UploadManager` (o equivalente) leerá desde la BD/FS y, al subir correctamente:
  - Actualizará el registro a `upload_status=uploaded`, seteará `uploaded_at` y guardará referencias S3 (`s3_bucket`, `s3_key`, `s3_etag`, `s3_version_id`).
  - Insertará filas en `upload_attempts` con la respuesta HTTP (status/body) o error, para auditoría y reintentos.

## 4. Plan de implementación
1. **Helpers compartidos**: mover lógica de conversión (`numpy_to_bytes/base64`) a un módulo común que ambos proyectos puedan importar, o replicarla respetando las mismas decisiones (JPEG, RGB, buffers en memoria).
2. **Configuración**: ampliar `config.yaml`/`.env` con claves `data_count_dir`, `delete_after_upload`, `company_id`, `api_endpoint`, `auth_activate`, `adminpass`.
3. **Esquema (Fase 1)**: extender `image_captures` con `hash_sha256`, `media_attributes`, `file_format`, `file_source` (y sus índices).
4. **Servicio de almacenamiento (Fase 1)**: crear un `ImageStorageService` que exponga `save_capture(frame) -> ImageRecord` y encapsule timestamp, rutas, hash y escritura.
5. **Backfill (Fase 1)**: script que recorra el directorio de capturas, calcule hashes/dimensiones y complete registros históricos.
6. **Subida (Fase 2)**: agregar tracking S3 + tabla `upload_attempts` y un job que gestione reintentos y actualice `upload_status`.

## 5. Riesgos y pendientes
- **Consistencia de colores**: cualquier pipeline que manipule el frame antes de `cv2.imwrite` debe mantener el espacio RGB para que el detector entregue resultados consistentes.
- **Tamaño de archivos**: JPEG con calidad por defecto puede ser grande; considerar parámetro `quality=90` si hace falta balancear.
- **Sincronización concurrente**: evitar subir/guardar simultáneamente el mismo archivo; usar locks o nombrar archivos con UUID adicional.
- **Compatibilidad con `colonies`**: pendiente hasta que incorporemos detecciones; hoy solo enviamos el archivo y metadatos mínimos.

## 6. Próximos pasos
1. Validar con el equipo backend si `colonies` será opcional o se omitirá definitivamente cuando no haya detecciones.
2. Confirmar la decisión de **no** guardar BLOBs en Postgres: filesystem como fuente de verdad + referencias (y futuro S3).
3. Definir la política de duplicados: solo detección (índice) vs deduplicación (unique/link/bloqueo) usando `hash_sha256`.
4. Crear migración para las columnas de Fase 1 (`hash_sha256`, `media_attributes`, `file_format`, `file_source`) e índices asociados.
5. (Fase 2) Definir el contrato de subida a AWS (naming de `s3_key`, reintentos) y el esquema final de `upload_attempts`.
