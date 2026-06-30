#!/usr/bin/env python3
"""
XBee Receiver para Raspberry Pi 5
Recibe datos JSON de múltiples ESP32 vía XBee y almacena en PostgreSQL
Autor: Apracom
Fecha: Diciembre 2025
"""

import json
import logging
import time
from pathlib import Path
import re
import os
import glob
import stat
import pwd
import grp

import serial

from ..database.config import DatabaseSettings
from ..database.postgres import PostgresDatabase

# ============================================
# CONFIGURACIÓN
# ============================================

# Serial XBee
# Default `auto` to avoid hardcoding ttyUSB0/1/2 (they can change across boots).
SERIAL_PORT = os.getenv("ARU_SERIAL_PORT", "auto").strip()
_BAUD_RAW = os.getenv("ARU_SERIAL_BAUD", "9600")
if _BAUD_RAW is None or _BAUD_RAW.strip() == "":
    BAUD_RATE = 9600
else:
    try:
        BAUD_RATE = int(_BAUD_RAW, 10)
    except ValueError as exc:
        raise ValueError(
            f"ARU_SERIAL_BAUD debe ser un entero (por ejemplo 9600). Valor recibido: {_BAUD_RAW!r}"
        ) from exc
_PARITY_NAME = os.getenv("ARU_SERIAL_PARITY", "none").strip().lower()
PARITY = {
    "none": serial.PARITY_NONE,
    "even": serial.PARITY_EVEN,
    "odd": serial.PARITY_ODD,
}.get(_PARITY_NAME, serial.PARITY_NONE)
BYTESIZE = serial.EIGHTBITS
STOPBITS = serial.STOPBITS_ONE
SERIAL_TIMEOUT = 1  # segundos

# ACK (para que el emisor no se quede esperando confirmación)
SEND_ACK = os.getenv("ARU_SEND_ACK", "1").strip().lower() not in {"0", "false", "no", "off"}
ACK_JSON = os.getenv("ARU_ACK_JSON", '{"ack":1}\n').encode("utf-8")
ACK_TEXT = os.getenv("ARU_ACK_TEXT", "ACK\n").encode("utf-8")

# DB export/sync (ESP32 -> receiver)
DB_SYNC_ON_START = os.getenv("ARU_DB_SYNC_ON_START", "0").strip().lower() in {"1", "true", "yes", "on"}
DB_SYNC_INTERVAL_SEC = int(os.getenv("ARU_DB_SYNC_INTERVAL_SEC", "0") or "0")
DB_SYNC_LIMIT = int(os.getenv("ARU_DB_SYNC_LIMIT", "20") or "20")
DB_SYNC_ACK = os.getenv("ARU_DB_SYNC_ACK", "1").strip().lower() not in {"0", "false", "no", "off"}
DB_REQUEST_TABLE = os.getenv("ARU_DB_REQUEST_TABLE", "").strip()
DB_REQUEST_TABLES = [t.strip() for t in os.getenv("ARU_DB_REQUEST_TABLES", "").split(",") if t.strip()]
DB_REQUEST_OFFSET = int(os.getenv("ARU_DB_REQUEST_OFFSET", "0") or "0")
DB_REQUEST_ALL = os.getenv("ARU_DB_REQUEST_ALL", "1").strip().lower() not in {"0", "false", "no", "off"}
DB_REQUEST_USE_CHECKPOINT = os.getenv("ARU_DB_REQUEST_USE_CHECKPOINT", "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}

# Base de datos
DB_SETTINGS = DatabaseSettings.from_env()
DB_DSN_LOG = f"postgresql://{DB_SETTINGS.user}@{DB_SETTINGS.host}:{DB_SETTINGS.port}/{DB_SETTINGS.name}"

# Logging
_LOG_LEVEL_RAW = os.getenv("ARU_LOG_LEVEL", "INFO").strip()
if _LOG_LEVEL_RAW.isdigit():
    LOG_LEVEL = int(_LOG_LEVEL_RAW, 10)
else:
    LOG_LEVEL = getattr(logging, _LOG_LEVEL_RAW.upper(), logging.INFO)
DATA_DIR = Path.home() / 'oxyflow_data'
LOG_PATH = str(DATA_DIR / 'xbee_receiver.log')

# ============================================
# CONFIGURACIÓN DE LOGGING
# ============================================

# Crear directorio de datos si no existe
DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=LOG_LEVEL,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler()
    ]
)

logger = logging.getLogger(__name__)

# ============================================
# NORMALIZACIÓN DE MAC
# ============================================

_MAC_HEX_12_RE = re.compile(r"^[0-9a-fA-F]{12}$")


def normalize_mac(value: str | None) -> str | None:
    """Normaliza MAC a formato AA:BB:CC:DD:EE:FF cuando es posible."""
    if value is None:
        return None
    value = str(value).strip()
    if value == "":
        return None

    hex_only = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(hex_only) == 12 and _MAC_HEX_12_RE.match(hex_only):
        hex_only = hex_only.upper()
        return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))

    return value

# ============================================
# DIAGNÓSTICO DE DISPOSITIVOS SERIAL
# ============================================


def _describe_device_path(path: str) -> str:
    try:
        if not path:
            return "(vacío)"

        if path.strip().lower() == "auto":
            return "auto"

        device = Path(path)
        if not device.exists():
            candidates = (
                sorted(glob.glob("/dev/ttyUSB*"))
                + sorted(glob.glob("/dev/ttyACM*"))
                + sorted(glob.glob("/dev/serial/by-id/*"))
            )
            suffix = f" (disponibles: {', '.join(candidates)})" if candidates else " (no hay candidatos en /dev)"
            return f"{path} no existe{suffix}"

        st = device.stat()
        mode = stat.filemode(st.st_mode)
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            owner = str(st.st_uid)
        try:
            group = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group = str(st.st_gid)
        return f"{path} ({mode} {owner}:{group})"
    except Exception as exc:
        return f"{path} (no se pudo inspeccionar: {exc})"


def _serial_candidates(port_spec: str) -> list[str]:
    spec = (port_spec or "").strip()
    if spec.lower() in {"", "auto"}:
        patterns = ["/dev/serial/by-id/*", "/dev/ttyUSB*", "/dev/ttyACM*"]
    elif any(ch in spec for ch in "*?[]"):
        patterns = [spec]
    else:
        return [spec]

    candidates: list[str] = []
    for pattern in patterns:
        candidates.extend(sorted(glob.glob(pattern)))

    try:
        from serial.tools import list_ports

        candidates.extend(port.device for port in list_ports.comports())
    except Exception:
        pass

    seen: set[str] = set()
    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return unique


def _truthy_int(value: bool) -> int:
    return 1 if value else 0


# ============================================
# CLASE PRINCIPAL
# ============================================

class XBeeReceiver:
    def __init__(self):
        """Inicializar receptor XBee y base de datos"""
        self.serial = None
        self.serial_port: str | None = None
        self.db = PostgresDatabase(DB_SETTINGS)
        self.running = False
        self._last_db_sync_ts: float | None = None

    def send_ack(self, payload: bytes) -> None:
        if not SEND_ACK:
            return
        if not self.serial or not self.serial.is_open:
            return
        try:
            self.serial.write(payload)
        except serial.SerialException as exc:
            logger.error("Error enviando ACK: %s", exc)

    def send_json(self, payload: dict) -> None:
        if not self.serial or not self.serial.is_open:
            return
        raw = (json.dumps(payload) + "\n").encode("utf-8")
        try:
            self.serial.write(raw)
        except serial.SerialException as exc:
            logger.error("Error enviando serial: %s", exc)

    def request_db_sync(self, *, limit: int = DB_SYNC_LIMIT, ack: bool = DB_SYNC_ACK) -> None:
        """Pedir al ESP32 que exporte todas las tablas (db_export por chunks)."""
        payload = {"type": "db_sync", "limit": int(limit), "ack": _truthy_int(bool(ack))}
        logger.info("Solicitando db_sync: limit=%s ack=%s", payload["limit"], payload["ack"])
        self.send_json(payload)

    def request_db_request(
        self,
        *,
        table: str,
        limit: int = DB_SYNC_LIMIT,
        offset: int = 0,
        all_rows: bool = DB_REQUEST_ALL,
        ack: bool = DB_SYNC_ACK,
    ) -> None:
        """Pedir al ESP32 exportar una tabla específica."""
        payload = {
            "type": "db_request",
            "table": table,
            "limit": int(limit),
            "offset": int(offset),
            "all": bool(all_rows),
            "ack": _truthy_int(bool(ack)),
        }
        logger.info(
            "Solicitando db_request: table=%s limit=%s offset=%s all=%s ack=%s",
            table,
            payload["limit"],
            payload["offset"],
            payload["all"],
            payload["ack"],
        )
        self.send_json(payload)

    def _request_db_exports(self) -> None:
        """Send db_request/db_sync based on env configuration."""
        if DB_REQUEST_TABLES:
            for table in DB_REQUEST_TABLES:
                offset = DB_REQUEST_OFFSET
                if DB_REQUEST_USE_CHECKPOINT:
                    offset = self.db.get_db_export_checkpoint(table=table)
                self.request_db_request(table=table, limit=DB_SYNC_LIMIT, offset=offset)
            return

        if DB_REQUEST_TABLE:
            offset = DB_REQUEST_OFFSET
            if DB_REQUEST_USE_CHECKPOINT:
                offset = self.db.get_db_export_checkpoint(table=DB_REQUEST_TABLE)
            self.request_db_request(table=DB_REQUEST_TABLE, limit=DB_SYNC_LIMIT, offset=offset)
            return

        self.request_db_sync(limit=DB_SYNC_LIMIT)

    def init_serial(self):
        """Inicializar puerto serial con la configuración indicada."""
        last_exc: Exception | None = None
        candidates = _serial_candidates(SERIAL_PORT)

        if SERIAL_PORT.lower() in {"", "auto"}:
            logger.info("Seleccionando puerto serial automáticamente (candidatos=%s)", len(candidates))
        elif any(ch in SERIAL_PORT for ch in "*?[]"):
            logger.info("Buscando puertos serial con patrón %r (candidatos=%s)", SERIAL_PORT, len(candidates))
        else:
            logger.info("Abriendo serial: %s", _describe_device_path(SERIAL_PORT))

        for port in candidates or [SERIAL_PORT]:
            try:
                logger.info("Intentando serial: %s", _describe_device_path(port))
                self.serial = serial.Serial(
                    port=port,
                    baudrate=BAUD_RATE,
                    bytesize=BYTESIZE,
                    parity=PARITY,
                    stopbits=STOPBITS,
                    timeout=SERIAL_TIMEOUT,
                )
                self.serial_port = port
                self.serial.reset_input_buffer()  # Limpiar buffer de entrada
                logger.info(
                    "Serial abierto: %s @ %s baud %s%s%s",
                    port,
                    BAUD_RATE,
                    BYTESIZE,
                    _PARITY_NAME.upper()[:1],
                    int(STOPBITS),
                )
                return True
            except serial.SerialException as exc:
                last_exc = exc
                logger.warning("No se pudo abrir %s: %s", port, exc)

        logger.error("No se pudo inicializar el puerto serial")
        if last_exc is not None:
            logger.error("Último error: %s", last_exc)
        logger.error("UID/GID: %s/%s (grupos=%s)", os.geteuid(), os.getegid(), os.getgroups())
        logger.error("ARU_SERIAL_PORT=%r", SERIAL_PORT)
        logger.error("Candidatos: %s", ", ".join(candidates) if candidates else "(ninguno)")
        logger.error("Sugerencias:")
        logger.error("- En host: verifica `ls -l /dev/ttyUSB* /dev/ttyACM* /dev/serial/by-id/*`.")
        logger.error("- En Docker: el contenedor debe ver /dev (por ejemplo `--device` o bind-mount de /dev).")
        return False
    
    def init_database(self):
        """Inicializar base de datos PostgreSQL y crear tablas"""
        try:
            self.db.connect()
            logger.info(f"Base de datos inicializada: {DB_DSN_LOG}")
            return True
        except Exception as e:
            logger.error(f"Error inicializando base de datos: {e}")
            return False
    
    def update_device_status(self, device_mac, online=True):
        """Actualizar estado del dispositivo"""
        try:
            self.db.update_device_status(device_mac, online)
        except Exception as e:
            logger.error(f"Error actualizando dispositivo {device_mac}: {e}")
    
    def save_event(self, device_mac, timestamp_ms, data):
        """Guardar evento en base de datos"""
        try:
            self.db.save_event(device_mac, timestamp_ms, data)
            logger.info(f"[OK] Evento guardado: {device_mac} - {data.get('event_type')}")
        except Exception as e:
            logger.error(f"Error guardando evento: {e}")
    
    def save_sensor_reading(self, device_mac, timestamp_ms, data):
        """Guardar lectura de sensor en base de datos"""
        try:
            self.db.save_sensor_reading(device_mac, timestamp_ms, data)
            logger.info(f"[OK] Sensor guardado: {device_mac} - Temp={data.get('temp')}C DO={data.get('do')}mg/L")
        except Exception as e:
            logger.error(f"Error guardando sensor: {e}")
    
    def save_config(self, device_mac, timestamp_ms, data):
        """Guardar configuración en base de datos"""
        try:
            self.db.save_config(device_mac, timestamp_ms, data)
            logger.info(f"[OK] Config guardada: {device_mac} - ON={data.get('on_ms')}ms OFF={data.get('off_ms')}ms")
        except Exception as e:
            logger.error(f"Error guardando config: {e}")
    
    def save_heartbeat(self, device_mac, timestamp_ms, data):
        """Guardar heartbeat en base de datos"""
        try:
            self.db.save_heartbeat(device_mac, timestamp_ms, data)
            # Heartbeat silencioso (no log para no saturar)
        except Exception as e:
            logger.error(f"Error guardando heartbeat: {e}")

    def process_message(self, line) -> None:
        """Procesar una línea recibida."""
        try:
            raw_line = line

            # Limpiar espacios para parseo (sin alterar lo que se guarda como raw)
            line = line.strip()
            if not line or not line.startswith("{"):
                if line:
                    self.send_ack(ACK_TEXT)
                return

            # Parsear JSON
            msg = json.loads(line)
            raw_mac = msg.get('mac')
            device_mac = normalize_mac(raw_mac)
            timestamp_ms = msg.get('ts')
            msg_type = msg.get('type')
            data = msg.get('data', {})

            # Guardar SIEMPRE el JSON crudo tal cual llega
            try:
                self.db.save_raw_message(
                    raw_line=raw_line,
                    payload=msg,
                    device_mac=device_mac,
                    timestamp_ms=timestamp_ms,
                    msg_type=msg_type,
                    is_valid_json=True,
                    error=None,
                )
            except Exception as e:
                logger.error(f"Error guardando raw_message: {e}")

            # ACK por defecto para mensajes JSON (excepto db_export: ACK por chunk después de guardar)
            if msg_type != "db_export":
                self.send_ack(ACK_JSON)
            
            if not device_mac or not msg_type:
                if msg.get("id") is not None and raw_mac in (None, ""):
                    logger.warning("Mensaje usa campo legacy 'id'; envía 'mac' (MAC del ESP32) para identificar el dispositivo.")
                logger.warning(f"Mensaje incompleto: {line[:50]}")
                return
            
            # Actualizar estado del dispositivo como online
            self.update_device_status(device_mac, True)
            
            # Procesar según tipo
            if msg_type == 'event':
                self.save_event(device_mac, timestamp_ms, data)
            elif msg_type == 'sensor':
                self.save_sensor_reading(device_mac, timestamp_ms, data)
            elif msg_type == 'config':
                self.save_config(device_mac, timestamp_ms, data)
            elif msg_type == 'heartbeat':
                self.save_heartbeat(device_mac, timestamp_ms, data)
            elif msg_type == 'sync':
                logger.info(f"[OK] Sync request from {device_mac}")
            elif msg_type == "db_error":
                logger.error("DB error %s: %s", device_mac, data)
            elif msg_type == "db_export":
                table = data.get("table")
                rows = data.get("rows", [])
                offset = data.get("offset", 0)
                limit = data.get("limit", None)
                count = data.get("count", None)
                more = data.get("more", None)

                if not table:
                    logger.warning("db_export sin table: %s", line[:120])
                    return
                if not isinstance(rows, list):
                    logger.warning("db_export rows no es lista (table=%s): %r", table, type(rows))
                    return

                try:
                    self.db.save_db_export(
                        table=table,
                        device_mac=device_mac,
                        rows=rows,
                        timestamp_ms=timestamp_ms,
                        offset=offset,
                        limit=limit,
                        rows_count=count,
                        more=more,
                    )
                    if isinstance(offset, int):
                        self.db.advance_db_export_checkpoint(table=table, next_offset=offset + len(rows))
                except Exception as exc:
                    logger.error("Error guardando db_export (table=%s offset=%s): %s", table, offset, exc)
                    return

                # ACK por chunk después de persistir (recomendado por el nuevo protocolo)
                if DB_SYNC_ACK:
                    ack_payload = {"type": "db_ack", "table": table, "offset": offset}
                    self.send_json(ack_payload)
            else:
                logger.warning(f"Tipo de mensaje desconocido: {msg_type}")
        except json.JSONDecodeError as e:
            self.send_ack(ACK_TEXT)
            # Solo loguear si parece ser JSON (empieza con {)
            if line.lstrip().startswith("{"):
                try:
                    self.db.save_raw_message(
                        raw_line=raw_line if "raw_line" in locals() else line,
                        payload=None,
                        device_mac=None,
                        timestamp_ms=None,
                        msg_type=None,
                        is_valid_json=False,
                        error=str(e),
                    )
                except Exception as raw_exc:
                    logger.error(f"Error guardando raw_message inválido: {raw_exc}")
                logger.debug(f"JSON incompleto o corrupto: {line[:80]}")
        except Exception as e:
            logger.error(f"Error procesando mensaje: {e}")
            self.send_ack(ACK_TEXT)
    
    def run(self):
        """Loop principal - recibir y procesar mensajes"""
        if not self.init_database():
            logger.error("No se pudo inicializar la base de datos")
            return False

        if not self.init_serial():
            logger.error("No se pudo inicializar el puerto serial")
            return False

        # Solicitar export/sync de DB al ESP32 (solo si se habilita por env)
        if DB_SYNC_ON_START:
            self._request_db_exports()
            self._last_db_sync_ts = time.monotonic()
        
        logger.info("=" * 60)
        logger.info("XBee Receiver INICIADO")
        logger.info("Puerto: %s @ %s baud (parity=%s)", self.serial_port or SERIAL_PORT, BAUD_RATE, _PARITY_NAME)
        logger.info(f"Base de datos: {DB_DSN_LOG}")
        logger.info("Esperando mensajes...")
        logger.info("Presiona Ctrl+C para salir")
        logger.info("=" * 60)
        
        self.running = True
        reconnect_attempts = 0
        buffer = ""
        
        try:
            while self.running:
                try:
                    # Leer datos disponibles
                    if self.serial.in_waiting:
                        chunk = self.serial.read(self.serial.in_waiting).decode('utf-8', errors='replace')
                        buffer += chunk
                        
                        # Procesar líneas completas
                        while '\n' in buffer:
                            line, buffer = buffer.split('\n', 1)
                            if line.strip():
                                self.process_message(line)
                        
                        # Limitar tamaño del buffer para evitar acumulación
                        if len(buffer) > 2048:
                            logger.warning("Buffer overflow, limpiando...")
                            buffer = buffer[-1024:]  # Mantener últimos 1KB
                        
                        reconnect_attempts = 0  # Reset en comunicación exitosa
                    else:
                        time.sleep(0.05)  # Pequeña pausa para no saturar CPU

                    # Re-solicitar sync de manera periódica (opcional)
                    if DB_SYNC_INTERVAL_SEC > 0:
                        now = time.monotonic()
                        if self._last_db_sync_ts is None or (now - self._last_db_sync_ts) >= DB_SYNC_INTERVAL_SEC:
                            self._request_db_exports()
                            self._last_db_sync_ts = now
                        
                except serial.SerialException as e:
                    logger.error(f"Error serial: {e}")
                    reconnect_attempts += 1
                    
                    if reconnect_attempts < 10:
                        logger.info(f"Intentando reconectar... ({reconnect_attempts}/10)")
                        time.sleep(2)
                        try:
                            if self.serial:
                                self.serial.close()
                            if self.init_serial():
                                logger.info("[OK] Reconexion exitosa")
                                reconnect_attempts = 0
                        except:
                            pass
                    else:
                        logger.error("Máximo de reintentos alcanzado")
                        break
                    
        except KeyboardInterrupt:
            logger.info("\n\nDeteniendo receptor...")
        finally:
            self.cleanup()
        
        return True
    
    def cleanup(self):
        """Limpiar recursos al cerrar"""
        if self.serial and self.serial.is_open:
            self.serial.close()
            logger.info("Serial cerrado")
        
        if self.db:
            self.db.close()
        
        logger.info("Receptor detenido")

# ============================================
# FUNCIONES AUXILIARES
# ============================================

def check_offline_devices(timeout_minutes=2):
    """Marcar dispositivos como offline si no hay heartbeat reciente"""
    db = PostgresDatabase(DB_SETTINGS)
    try:
        updated = db.mark_offline_devices(timeout_minutes)
        if updated > 0:
            logger.warning(f"[!] {updated} dispositivo(s) marcado(s) como offline")
    except Exception as e:
        logger.error(f"Error verificando dispositivos offline: {e}")
    finally:
        db.close()

# ============================================
# ============================================
# PUNTO DE ENTRADA
# ============================================

def main():
    """Entry point usado por __main__ y scripts externos."""
    receiver = XBeeReceiver()
    receiver.run()


if __name__ == '__main__':
    main()