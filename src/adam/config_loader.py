import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

logger = logging.getLogger(__name__)


def _default_config_dir() -> Path:
    """
    Determina la carpeta de configuración.
    Prioriza la variable ADAM_CONFIG_DIR y, en su defecto,
    busca primero <raíz>/config y luego src/adam/config.
    """
    env_path = os.getenv("ADAM_CONFIG_DIR")
    if env_path:
        return Path(env_path).expanduser().resolve()

    project_root = Path(__file__).resolve().parents[2]
    legacy_dir = (project_root / "config").resolve()
    if legacy_dir.is_dir():
        return legacy_dir

    package_dir = (Path(__file__).resolve().parent / "config").resolve()
    return package_dir


def load_yaml_config(relative_path: str) -> Optional[Dict[str, Any]]:
    """
    Carga y parsea un archivo YAML ubicado en la carpeta de config.
    Retorna None si no existe o si hubo un error de parseo.
    """
    config_dir = _default_config_dir()
    yaml_path = (config_dir / relative_path).resolve()

    try:
        if not yaml_path.is_file():
            logger.info("Config YAML no encontrado: %s", yaml_path)
            return None
        with yaml_path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
            if not isinstance(data, dict):
                logger.warning("El YAML %s no contiene un objeto de nivel superior.", yaml_path)
                return None
            return data
    except Exception as exc:
        logger.error("No se pudo leer el config YAML %s: %s", yaml_path, exc)
        return None


def merge_nested_dict(base: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    """
    Mezcla recursivamente un diccionario dentro de otro.
    El diccionario base se modifica in-place y también se retorna.
    """
    for key, value in overrides.items():
        if (
            key in base
            and isinstance(base[key], dict)
            and isinstance(value, dict)
        ):
            merge_nested_dict(base[key], value)
        else:
            base[key] = value
    return base
