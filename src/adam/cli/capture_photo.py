"""CLI para inicializar la camara y capturar una foto usando WebcamManager."""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path
from typing import Optional, Tuple

from dotenv import load_dotenv

from adam.camera_manager import WebcamManager
from adam.config_loader import load_yaml_config

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "tmp"

# Examples:
# python -m adam.cli.capture_photo --list-modes
# python -m adam.cli.capture_photo --quality 90 --output-dir ./src/adam/tmp
# python -m adam.cli.capture_photo --camera-id -100 --mode imx708_hdr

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


def _write_file_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inicializa la camara y guarda una sola foto en disco.",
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
        "--quality",
        type=int,
        default=int(os.getenv("CAPTURE_QUALITY", "90")),
        help="Calidad JPEG (10-100). Default: CAPTURE_QUALITY o 90.",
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
        "--output-dir",
        type=Path,
        default=Path(os.getenv("CAPTURE_OUTPUT_DIR", str(DEFAULT_OUTPUT_DIR))),
        help="Directorio donde guardar la foto.",
    )
    parser.add_argument(
        "--filename",
        type=str,
        help="Nombre de archivo. Si se omite se usa foto_YYYYmmdd_HHMMSS.jpg.",
    )
    parser.add_argument(
        "--list-modes",
        action="store_true",
        help="Muestra los modos soportados y sale.",
    )
    return parser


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

    try:
        resolution = _parse_resolution(args.resolution) if args.resolution else None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.zoom is not None and not (1.0 <= args.zoom <= 4.0):
        print("Error: --zoom debe estar entre 1.0 y 4.0", file=sys.stderr)
        return 2
    if args.quality < 10 or args.quality > 100:
        print("Error: --quality debe estar entre 10 y 100", file=sys.stderr)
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

    payload = manager.capture_still(mode=None, jpeg_quality=args.quality)
    if not payload:
        print("Error: no se pudo capturar la imagen.", file=sys.stderr)
        manager.cleanup()
        return 1

    timestamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = args.filename or f"foto_{timestamp}.jpg"
    output_path = args.output_dir / filename
    try:
        _write_file_bytes(output_path, payload)
    except OSError as exc:
        print(f"Error guardando archivo: {exc}", file=sys.stderr)
        manager.cleanup()
        return 1

    manager.cleanup()
    print(f"Foto guardada: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
