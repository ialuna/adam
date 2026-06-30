"""CLI para levantar un streaming MJPEG usando WebcamManager."""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import Response, StreamingResponse

from adam.camera_manager import WebcamManager
from adam.config_loader import load_yaml_config


DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8077

# Examples:
# python -m adam.cli.stream_camera
# python -m adam.cli.stream_camera --host 0.0.0.0 --port 8090
# python -m adam.cli.stream_camera --camera-id -100 --mode imx708_hdr --stream-fps 20

#URLs:  Stream MJPEG: http://0.0.0.0:8077/stream

def _load_env_file() -> None:
    project_root = Path(__file__).resolve().parents[3]
    env_path = project_root / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)


def _parse_resolution(raw: str) -> Tuple[int, int]:
    parts = raw.lower().replace("x", " ").split()
    if len(parts) != 2:
        raise ValueError("Formato de resolucion invalido. Usa 1920x1080.")
    return int(parts[0]), int(parts[1])


def _resolve_camera_id(
    manager: WebcamManager,
    *,
    requested: Optional[int],
    mode: Optional[str],
) -> int:
    if requested is not None:
        return requested
    if mode and mode.startswith("imx708_"):
        return manager.IMX708_ID
    if manager.imx708_supported:
        return manager.IMX708_ID
    return 0


def _resolve_imx708_mode(explicit_mode: Optional[str]) -> Optional[str]:
    if explicit_mode and explicit_mode.startswith("imx708_"):
        return explicit_mode.replace("imx708_", "", 1)
    if explicit_mode:
        return explicit_mode
    config = load_yaml_config("cameras/imx708.yaml") or {}
    configured_mode = config.get("mode")
    if isinstance(configured_mode, str) and configured_mode.strip():
        return configured_mode.strip()
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Levanta un servidor HTTP que expone un stream MJPEG.",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("CAMERA_STREAM_HOST", DEFAULT_HOST),
        help=f"Host del servidor (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("CAMERA_STREAM_PORT", str(DEFAULT_PORT))),
        help=f"Puerto del servidor (default: {DEFAULT_PORT}).",
    )
    parser.add_argument(
        "--stream-path",
        default="/stream",
        help="Ruta HTTP para el stream MJPEG (default: /stream).",
    )
    parser.add_argument(
        "--snapshot-path",
        default="/snapshot",
        help="Ruta HTTP para una imagen unica (default: /snapshot).",
    )
    parser.add_argument(
        "--stream-fps",
        type=int,
        default=int(os.getenv("CAMERA_STREAM_FPS", "15")),
        help="FPS objetivo del stream MJPEG (1-60).",
    )
    parser.add_argument(
        "--max-width",
        type=int,
        help="Ancho maximo del preview (resize antes de codificar JPEG).",
    )
    parser.add_argument(
        "--max-height",
        type=int,
        help="Alto maximo del preview (resize antes de codificar JPEG).",
    )
    parser.add_argument(
        "--camera-id",
        type=int,
        help="Indice de camara (0,1,...) o -100 para IMX708. Por defecto se autodetecta.",
    )
    parser.add_argument(
        "--mode",
        help=(
            "Modo de captura (ej: preview, hd_120fps, imx708_standard). "
            "Para IMX708, si se omite usa el modo del YAML."
        ),
    )
    parser.add_argument(
        "--zoom",
        type=float,
        help="Zoom digital (1.0 a 4.0).",
    )
    parser.add_argument(
        "--resolution",
        help="Resolucion override para OpenCV, formato 1920x1080.",
    )
    parser.add_argument(
        "--fps",
        type=int,
        help="FPS override para OpenCV.",
    )
    parser.add_argument(
        "--list-modes",
        action="store_true",
        help="Muestra los modos soportados y sale.",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> Optional[str]:
    if args.stream_fps < 1 or args.stream_fps > 60:
        return "--stream-fps debe estar entre 1 y 60"
    if args.zoom is not None and not (1.0 <= args.zoom <= 4.0):
        return "--zoom debe estar entre 1.0 y 4.0"
    if args.max_width is not None and args.max_width <= 0:
        return "--max-width debe ser mayor a 0"
    if args.max_height is not None and args.max_height <= 0:
        return "--max-height debe ser mayor a 0"
    if not args.stream_path:
        return "--stream-path no puede estar vacio"
    if not args.snapshot_path:
        return "--snapshot-path no puede estar vacio"
    return None


def _mjpeg_generator(manager: WebcamManager, *, stream_fps: int):
    boundary = b"--frame\r\n"
    while True:
        frame = manager.get_encoded_frame()
        if frame is None:
            frame = manager.get_single_frame(fresh=True)
        if frame:
            yield (
                boundary
                + b"Content-Type: image/jpeg\r\n"
                + f"Content-Length: {len(frame)}\r\n\r\n".encode()
                + frame
                + b"\r\n"
            )
        time.sleep(1 / max(1, stream_fps))


def main(argv: Optional[list[str]] = None) -> int:
    _load_env_file()
    parser = build_parser()
    args = parser.parse_args(argv)

    manager = WebcamManager()

    if args.list_modes:
        modes = manager.get_supported_modes()
        print("Modos disponibles:")
        for name, spec in modes.items():
            width = spec.get("width")
            height = spec.get("height")
            fps = spec.get("fps")
            print(f"- {name}: {width}x{height}@{fps}fps")
        return 0

    error = _validate_args(args)
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    try:
        resolution = _parse_resolution(args.resolution) if args.resolution else None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    camera_id = _resolve_camera_id(manager, requested=args.camera_id, mode=args.mode)
    if camera_id == manager.IMX708_ID:
        imx_mode = _resolve_imx708_mode(args.mode)
        if imx_mode:
            manager.imx708_mode = imx_mode

    if not manager.initialize_camera(camera_id):
        print("Error: no se pudo inicializar la camara.", file=sys.stderr)
        return 1

    if resolution or args.fps:
        manager.select_camera(camera_id, resolution=resolution, fps=args.fps)
    if args.mode and args.mode in manager.get_supported_modes():
        manager.set_mode(args.mode)
    if args.zoom is not None:
        manager.set_zoom(args.zoom)
    if args.max_width is not None:
        manager.preview_max_width = args.max_width
    if args.max_height is not None:
        manager.preview_max_height = args.max_height

    if not manager.start_streaming():
        print("Error: no se pudo iniciar el streaming de la camara.", file=sys.stderr)
        manager.cleanup()
        return 1

    stream_path = args.stream_path
    if not stream_path.startswith("/"):
        stream_path = f"/{stream_path}"
    snapshot_path = args.snapshot_path
    if not snapshot_path.startswith("/"):
        snapshot_path = f"/{snapshot_path}"

    app = FastAPI(title="Adam Camera Stream CLI", version="1.0.0")

    @app.get(stream_path)
    def stream():
        return StreamingResponse(
            _mjpeg_generator(manager, stream_fps=args.stream_fps),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    @app.get(snapshot_path)
    def snapshot():
        payload = manager.get_single_frame(fresh=True)
        if not payload:
            return Response(content=b"no_frame", status_code=503)
        return Response(content=payload, media_type="image/jpeg")

    stream_url = f"http://{args.host}:{args.port}{stream_path}"
    snapshot_url = f"http://{args.host}:{args.port}{snapshot_path}"
    print(f"Streaming MJPEG: {stream_url}")
    print(f"Snapshot: {snapshot_url}")

    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info", reload=False)
    finally:
        manager.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
