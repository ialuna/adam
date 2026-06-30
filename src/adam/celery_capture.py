"""CLI helper to launch the Celery worker/beat combo with `celerycapture`."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Sequence

from celery.__main__ import main as celery_main
from dotenv import load_dotenv

DEFAULT_ARGS = [
    "celery",
    "-A",
    "adam.celery_app:celery_app",
    "worker",
    "--beat",
]


def _load_env_file() -> None:
    project_root = Path(__file__).resolve().parents[2]
    env_path = project_root / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)


def _has_loglevel(args: Sequence[str]) -> bool:
    for arg in args:
        if arg == "-l" or arg.startswith("--loglevel"):
            return True
    return False


def main(argv: Sequence[str] | None = None) -> None:
    """
    Run Celery worker+beat with the same options as the long shell command.
    Extra CLI args are forwarded to Celery, so `celerycapture --loglevel=debug`
    continues to work as expected.
    """

    _load_env_file()
    loglevel = os.getenv("CELERY_LOGLEVEL", "info")
    user_args = list(argv) if argv is not None else sys.argv[1:]
    celery_args = [*DEFAULT_ARGS]
    if not _has_loglevel(user_args):
        celery_args.extend(["--loglevel", loglevel])
    celery_args.extend(user_args)

    # Celery CLI expects arguments via sys.argv; reuse its entrypoint.
    sys.argv = celery_args
    celery_main()


if __name__ == "__main__":
    main()
