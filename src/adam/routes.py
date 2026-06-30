import datetime as dt
import logging
from typing import Dict, Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from adam.db import get_db_session
from adam.db.repositories import ImageCaptureRepository
from adam.db.schemas import ImageCaptureListResponse, ImageCaptureRead
from adam.runtime_config import apply_runtime_updates
from adam.safety import get_safety_trip_state, reset_safety_trip
from adam.xbee.config import get_effective_xbee_config

logger = logging.getLogger(__name__)

router = APIRouter()

# Modelos Pydantic
class HealthResponse(BaseModel):
    status: str
    message: str
    cameras_detected: int
    active_camera: Optional[int]
    camera_ready: Optional[bool] = None


class XBeeConfigResponse(BaseModel):
    xbee_enabled: bool
    send_captures: bool
    send_alarms: bool
    image_mode: Literal["none", "thumbnail", "full"]
    image_max_attempts: int
    sources: Dict[str, str]


class XBeeConfigPatchRequest(BaseModel):
    xbee_enabled: Optional[bool] = None
    send_captures: Optional[bool] = None
    send_alarms: Optional[bool] = None
    image_mode: Optional[Literal["none", "thumbnail", "full"]] = None
    image_max_attempts: Optional[int] = Field(default=None, ge=1)


class SafetyStatusResponse(BaseModel):
    active: bool
    reason: Optional[str] = None
    source: Optional[str] = None
    tripped_at: Optional[str] = None
    current_limit_a: float
    guardian_poll_sec: float
    guardian_trigger_count: int
    guardian_alarm_enabled: bool


def _health_candidate_cameras(webcam_manager) -> list[int]:
    cameras = webcam_manager.get_candidate_cameras(fast=True)
    if cameras:
        return cameras
    return webcam_manager.detect_cameras()

@router.get("/api/health", response_model=HealthResponse)
async def health_check(request: Request, probe: bool = Query(default=False)):
    """Estado del sistema y diagnósticos"""
    webcam_manager = request.app.state.webcam_manager
    
    try:
        available_cameras = _health_candidate_cameras(webcam_manager)
        preferred_camera = webcam_manager.get_preferred_camera_id(available_cameras)
        camera_ready: Optional[bool] = None
        active_camera = webcam_manager.camera_index if webcam_manager.has_camera() else None
        if probe and preferred_camera is not None:
            if active_camera is None and not webcam_manager.initialize_camera(preferred_camera):
                camera_ready = False
            else:
                camera_ready = webcam_manager.get_single_frame(fresh=True) is not None
            if camera_ready:
                active_camera = webcam_manager.camera_index
            else:
                active_camera = None

        if not available_cameras:
            status = "warning"
            message = "No se detectaron cámaras"
        elif probe and camera_ready is False:
            status = "warning"
            message = "Cámara detectada pero no responde"
        else:
            status = "healthy"
            message = "Sistema funcionando correctamente"

        return HealthResponse(
            status=status,
            message=message,
            cameras_detected=len(available_cameras),
            active_camera=active_camera,
            camera_ready=camera_ready,
        )
    
    except Exception as e:
        logger.error(f"Error en health check: {e}")
        return HealthResponse(
            status="error",
            message=str(e),
            cameras_detected=0,
            active_camera=None,
            camera_ready=None,
        )

@router.get("/api/camera/info")
async def get_camera_info(request: Request) -> Dict[str, Any]:
    """Información de la cámara activa"""
    webcam_manager = request.app.state.webcam_manager
    
    try:
        info = webcam_manager.get_camera_info()
        if "error" in info:
            raise HTTPException(status_code=404, detail=info["error"])
        return info
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error obteniendo info de cámara: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/api/camera/still")
async def camera_still(request: Request, mode: Optional[str] = None, quality: int = 90):
    """Captura una imagen estática (opcional modo distinto)."""
    wm = request.app.state.webcam_manager
    if quality < 10 or quality > 100:
        raise HTTPException(status_code=400, detail="quality fuera de rango (10-100)")
    img = wm.capture_still(mode=mode, jpeg_quality=quality)
    if not img:
        raise HTTPException(status_code=500, detail="No se pudo capturar imagen")
    return Response(content=img, media_type="image/jpeg")


@router.get("/api/xbee/config", response_model=XBeeConfigResponse)
def get_xbee_config() -> XBeeConfigResponse:
    """Devuelve la configuración efectiva de envío por XBee."""
    return XBeeConfigResponse(**get_effective_xbee_config())


@router.patch("/api/xbee/config", response_model=XBeeConfigResponse)
def update_xbee_config(payload: XBeeConfigPatchRequest) -> XBeeConfigResponse:
    """Actualiza la configuración runtime de envío por XBee sin reiniciar."""
    updates: Dict[str, Any] = {}
    if payload.xbee_enabled is not None:
        updates["ARU_XBEE_ENABLED"] = payload.xbee_enabled
    if payload.send_captures is not None:
        updates["ARU_XBEE_SEND_CAPTURES"] = payload.send_captures
    if payload.send_alarms is not None:
        updates["ARU_XBEE_SEND_ALARMS"] = payload.send_alarms
    if payload.image_mode is not None:
        updates["ARU_XBEE_IMAGE_MODE"] = payload.image_mode
    if payload.image_max_attempts is not None:
        updates["ARU_XBEE_IMAGE_MAX_ATTEMPTS"] = payload.image_max_attempts

    if not updates:
        raise HTTPException(status_code=400, detail="No se enviaron cambios de configuración.")

    applied, errors = apply_runtime_updates(updates)
    if not applied:
        detail = errors or ["No se pudo aplicar la configuración XBee."]
        raise HTTPException(status_code=400, detail=detail)

    if errors:
        logger.warning("Configuración XBee aplicada con advertencias: %s", errors)

    return XBeeConfigResponse(**get_effective_xbee_config())


@router.get("/api/safety/status", response_model=SafetyStatusResponse)
def get_safety_status() -> SafetyStatusResponse:
    return SafetyStatusResponse(**get_safety_trip_state().to_dict())


@router.post("/api/safety/reset", response_model=SafetyStatusResponse)
def reset_safety_status() -> SafetyStatusResponse:
    state = reset_safety_trip()
    logger.warning("Safety trip reseteado manualmente.")
    return SafetyStatusResponse(**state.to_dict())


@router.get("/api/images", response_model=ImageCaptureListResponse)
def list_images(
    camera_id: Optional[str] = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    start_date: Optional[dt.datetime] = Query(default=None),
    end_date: Optional[dt.datetime] = Query(default=None),
    db: Session = Depends(get_db_session),
):
    """Listado paginado de metadatos de imágenes."""
    repository = ImageCaptureRepository(db)
    items = repository.list(
        offset=offset,
        limit=limit,
        camera_id=camera_id,
        start_date=start_date,
        end_date=end_date,
    )
    total = repository.count(
        camera_id=camera_id,
        start_date=start_date,
        end_date=end_date,
    )
    return ImageCaptureListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=items,
    )


@router.get("/api/images/{capture_id}", response_model=ImageCaptureRead)
def get_image_metadata(
    capture_id: UUID,
    db: Session = Depends(get_db_session),
):
    """Obtiene los metadatos de una imagen específica."""
    repository = ImageCaptureRepository(db)
    capture = repository.get(capture_id)
    if not capture:
        raise HTTPException(status_code=404, detail="Imagen no encontrada")
    return capture
