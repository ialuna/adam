import logging
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .camera_manager import WebcamManager, _imx708_lazy_init_enabled
from .db import init_db
from .routes import router
from .motor.motor import router as motor_router
from .websocket_manager import get_websocket_manager

# Configurar logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def _load_env_file() -> None:
    """Carga el archivo .env si existe para que los cambios se apliquen en cada arranque."""
    project_root = Path(__file__).resolve().parents[2]
    env_path = project_root / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)


_load_env_file()

IMAGE_STORAGE_DIR = Path(
    os.getenv(
        "IMAGE_STORAGE_DIR",
        os.getenv("CAPTURE_OUTPUT_DIR", str(Path(__file__).resolve().parent / "tmp")),
    )
).resolve()

# Instance global del gestor de cámaras
webcam_manager = WebcamManager()
ws_manager = get_websocket_manager(webcam_manager)


def _get_startup_cameras(manager: WebcamManager) -> list[int]:
    cameras = manager.get_candidate_cameras(fast=True)
    if cameras:
        return cameras
    return manager.detect_cameras()

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Gestión del ciclo de vida de la aplicación"""
    logger.info("Iniciando sistema de webcam (sin streaming automático)...")

    init_db()

    available_cameras = _get_startup_cameras(webcam_manager)
    preferred_camera = webcam_manager.get_preferred_camera_id(available_cameras)
    if preferred_camera is not None:
        if (
            preferred_camera == webcam_manager.IMX708_ID
            and _imx708_lazy_init_enabled()
        ):
            webcam_manager.prepare_imx708_idle()
            logger.info("IMX708 detectada; se inicializará bajo demanda.")
            webcam_manager.stream_enabled = False
        elif webcam_manager.initialize_camera(preferred_camera):
            logger.info(f"Cámara inicializada (idle): {preferred_camera}")
            # No iniciar streaming aquí
            webcam_manager.stream_enabled = False
        else:
            logger.warning("No se pudo inicializar la cámara")
    else:
        logger.warning("No se detectaron cámaras disponibles")
    
    yield
    
    # Cleanup al shutdown
    logger.info("Cerrando sistema...")
    webcam_manager.cleanup()

# Crear aplicación FastAPI
app = FastAPI(
    title="Webcam Streaming API",
    description="API REST para streaming de video desde webcam USB",
    version="1.0.0",
    lifespan=lifespan
)

# Configurar CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Incluir rutas
app.include_router(router)
app.include_router(motor_router)

# Hacer disponible el gestor de cámaras globalmente
app.state.webcam_manager = webcam_manager
app.state.websocket_manager = ws_manager
app.state.image_storage_dir = IMAGE_STORAGE_DIR

def _setup_signal_handlers():
    """Configura manejo de SIGINT/SIGTERM para cierre limpio."""
    def handler(signum, frame):
        logger.info(f"Recibida señal {signum}. Cerrando aplicación...")
        try:
            webcam_manager.cleanup()
        except Exception as e:
            logger.debug(f"Error en cleanup durante señal: {e}")
        sys.exit(0)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except Exception:
            pass

def main():
    """Función principal para ejecutar el servidor"""
    _setup_signal_handlers()  # Registrar handlers antes de iniciar servidor
    uvicorn.run(
        "adam.adam:app",
        host="0.0.0.0",
        port=8076,
        reload=True,  # Para cierre más suave usar reload=False
        log_level="info"
    )

if __name__ == "__main__":
    main()
