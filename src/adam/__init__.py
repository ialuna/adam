"""
Webcam Streaming API con FastAPI
Sistema para streaming de video desde webcam USB
"""

__version__ = "1.0.0"
__author__ = "Webcam Streaming API"


def main():
    """Función main que será llamada por el script"""
    from adam.adam import main as adam_main

    adam_main()


def __getattr__(name: str):
    if name in {"app", "webcam_manager"}:
        from .adam import app, webcam_manager

        return {"app": app, "webcam_manager": webcam_manager}[name]
    if name == "WebcamManager":
        from .camera_manager import WebcamManager

        return WebcamManager
    if name == "router":
        from .routes import router

        return router
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = ["main", "app", "webcam_manager", "WebcamManager", "router"]
