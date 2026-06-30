"""
Script sencillo que captura una foto cada N minutos usando la API /api/camera/still
expuesta por el servidor Adam. Utiliza `curl` para realizar las solicitudes, por lo
que no es necesario iniciar el stream de video para tomar las fotos.
"""
from __future__ import annotations

import argparse
import datetime as dt
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "tmp"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Captura fotos periódicas llamando a /api/camera/still vía curl "
            "(no requiere stream activo)."
        )
    )
    parser.add_argument(
        "--host",
        default="http://localhost:8076",
        help="URL base del servicio Adam (default: %(default)s)",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=90,
        help="Parámetro JPEG quality para la API (10-100, default: %(default)s)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=180,
        help="Intervalo en segundos entre capturas (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directorio donde guardar las fotos (default: {DEFAULT_OUTPUT_DIR})",
    )
    return parser.parse_args()


def build_url(host: str, quality: int) -> str:
    safe_host = host.rstrip("/")
    return f"{safe_host}/api/camera/still?quality={quality}"


def capture_photo(output_dir: Path, url: str) -> Path:
    timestamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = output_dir / f"foto_{timestamp}.jpg"
    cmd = ["curl", "-fsSL", "-o", str(filename), url]
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as exc:
        # Eliminar archivo incompleto y propagar el error
        if filename.exists():
            try:
                filename.unlink()
            except OSError:
                pass
        raise RuntimeError(f"curl falló (código {exc.returncode})") from exc
    return filename


def main() -> int:
    args = parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    url = build_url(args.host, args.quality)

    print(
        f"Iniciando captura periódica cada {args.interval}s contra {url}. "
        "Presiona Ctrl+C para detener."
    )

    try:
        while True:
            try:
                path = capture_photo(args.output_dir, url)
                now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"[{now}] Foto guardada: {path}")
            except Exception as exc:
                now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(f"[{now}] Error capturando foto: {exc}", file=sys.stderr)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nCaptura detenida por el usuario.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
