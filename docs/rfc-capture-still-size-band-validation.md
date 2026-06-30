# RFC: Validación por Banda de Tamaño en Capturas Still

- Fecha: 2026-04-10
- Estado: Implementado
- Alcance: Descartar capturas still inválidas antes de persistirlas o enviarlas por XBee

## 1. Contexto
Durante las pruebas de campo se observó que el endpoint `/api/camera/still` a veces devuelve `200 OK`, pero la imagen resultante no es usable:

- Algunas capturas salen casi negras y pesan apenas unos pocos kilobytes.
- Otras capturas salen con ruido fuerte y pesan varios megabytes.
- Las capturas correctas se agrupan en una banda de tamaño mucho más estable.

Esto provoca dos problemas:

1. La tarea de captura acepta imágenes incorrectas como si fueran válidas.
2. Cuando una imagen ruidosa entra al flujo XBee en modo `full`, puede monopolizar el enlace durante mucho tiempo.

## 2. Hallazgos de la prueba
Capturas observadas el 2026-04-10:

- Negras: `4449 B`, `4609 B`, `5405 B`
- Correctas: `43976 B`, `44276 B`, `46957 B`
- Ruidosa: `2358216 B`

La banda útil está claramente separada de los dos extremos. Por eso se adopta una validación por tamaño:

- Fuera de banda por abajo: captura demasiado chica.
- Fuera de banda por arriba: captura demasiado grande.

## 3. Decisión
Agregar una validación de tamaño en `capture_single_image`, después de obtener el archivo final que se iba a persistir.

Si la captura cae fuera de banda:

1. Se descarta el archivo.
2. Se reintenta la toma hasta `2` veces adicionales.
3. Si después de los reintentos sigue fuera de banda, la captura se omite sin persistirla y sin despacharla por XBee.

La captura inválida no debe romper el ciclo completo; se trata como “no hubo foto válida”.

## 4. Configuración
Nuevos parámetros:

- `CAPTURE_VALIDATION_MIN_BYTES`
- `CAPTURE_VALIDATION_MAX_BYTES`
- `CAPTURE_VALIDATION_RETRIES`
- `CAPTURE_VALIDATION_RETRY_DELAY_SEC`

Valores por defecto usados en AVIF:

- `CAPTURE_VALIDATION_MIN_BYTES=20000`
- `CAPTURE_VALIDATION_MAX_BYTES=200000`
- `CAPTURE_VALIDATION_RETRIES=2`
- `CAPTURE_VALIDATION_RETRY_DELAY_SEC=0.5`

Notas:

- Si el formato final no es `avif`, los límites por defecto quedan desactivados y deben configurarse explícitamente.
- Los límites son conservadores: dejan pasar las capturas buenas observadas y bloquean las negras y la ruidosa detectadas en campo.

## 5. Flujo
1. Capturar still vía API.
2. Convertir al formato final si aplica.
3. Medir tamaño del archivo final.
4. Si está dentro de banda:
   - Persistir metadata.
   - Continuar con el flujo normal.
5. Si está fuera de banda:
   - Eliminar archivo.
   - Esperar el delay configurado.
   - Reintentar hasta agotar el límite.
6. Si no aparece una captura válida:
   - No persistir.
   - No enviar por XBee.
   - Continuar el ciclo devolviendo `skipped: capture out of band`.

## 6. Telemetría mínima
Cuando la captura sí termina siendo válida, se registra en metadata:

- `still_capture_attempts`
- `still_out_of_band_retries`
- `still_validation_min_bytes`
- `still_validation_max_bytes`
- `still_last_invalid_reason`
- `still_last_invalid_size_bytes`

Esto ayuda a distinguir si la foto buena salió en primer intento o tras uno o dos descartes.

## 7. Riesgos y límites
- La validación por bytes es una heurística operativa, no una garantía de calidad visual.
- Si la escena cambia mucho en el futuro, la banda puede necesitar ajuste.
- Este cambio contiene el síntoma operativo, pero no reemplaza una investigación aparte sobre la causa raíz de las capturas negras/ruidosas.

## 8. Próximos pasos
1. Observar durante campo si las capturas buenas siguen cayendo dentro de la banda.
2. Si aparecen falsos positivos, ajustar `min/max`.
3. Evaluar una mejora posterior en la captura still del IMX708 para reducir la probabilidad de fotos negras o ruidosas en origen.
