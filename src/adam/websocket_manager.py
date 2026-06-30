import asyncio
import logging
from typing import Set, Optional
from fastapi import WebSocket

logger = logging.getLogger(__name__)

class WebSocketManager:
    def __init__(self, camera_manager):
        self.camera_manager = camera_manager
        self.active_connections: Set[WebSocket] = set()
        self.streaming_task = None
        self.is_streaming = False
        self.target_fps: int = 30  # FPS por defecto
    
    async def connect(self, websocket: WebSocket):
        """Conecta un nuevo cliente WebSocket"""
        await websocket.accept(subprotocol=None)
        # Enviar mensaje inicial simple (texto)
        await websocket.send_text("connected")
        self.active_connections.add(websocket)
        logger.info(f"Cliente WebSocket conectado. Total: {len(self.active_connections)}")
        
        # Iniciar streaming si es el primer cliente
        if len(self.active_connections) == 1 and not self.is_streaming:
            await self.start_streaming()
    
    def disconnect(self, websocket: WebSocket):
        """Desconecta un cliente WebSocket"""
        self.active_connections.discard(websocket)
        logger.info(f"Cliente WebSocket desconectado. Total: {len(self.active_connections)}")
        
        # Detener streaming si no hay más clientes
        if len(self.active_connections) == 0 and self.is_streaming:
            asyncio.create_task(self.stop_streaming())
    
    async def start_streaming(self):
        """Inicia el streaming por WebSocket"""
        if self.is_streaming:
            return
        
        if not self.camera_manager.has_camera():
            if not self.camera_manager.ensure_camera_open():
                logger.error("No hay cámara disponible para streaming WebSocket")
                return
        
        # Asegurar que el streaming de cámara esté activo
        if not self.camera_manager.is_streaming:
            success = self.camera_manager.start_streaming()
            if not success:
                logger.error("No se pudo iniciar captura de cámara")
                return
        
        self.is_streaming = True
        self.streaming_task = asyncio.create_task(self._stream_frames_binary())
        logger.info("🎥 Streaming WebSocket binario iniciado")

    async def stop_streaming(self):
        """Detiene el streaming por WebSocket"""
        if not self.is_streaming:
            return
        
        self.is_streaming = False
        if self.streaming_task:
            self.streaming_task.cancel()
            try:
                await self.streaming_task
            except asyncio.CancelledError:
                pass
        
        logger.info("🛑 Streaming WebSocket detenido")
    
    async def _stream_frames_binary(self):
        """Envía frames JPEG como mensajes binarios (sin JSON/base64)."""
        frame_count = 0
        while self.is_streaming and self.active_connections:
            try:
                frame_bytes = self.camera_manager.get_encoded_frame()
                if frame_bytes:
                    # Enviar el mismo frame a todos los clientes
                    disconnected = set()
                    for ws in self.active_connections.copy():
                        try:
                            await ws.send_bytes(frame_bytes)
                        except Exception as e:
                            logger.debug(f"Cliente desconectado en envío: {e}")
                            disconnected.add(ws)
                    for ws in disconnected:
                        self.disconnect(ws)
                    frame_count += 1
                await asyncio.sleep(1 / max(1, self.target_fps))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error en streaming binario: {e}")
                await asyncio.sleep(0.1)
        self.is_streaming = False
        logger.info("🛑 Streaming WebSocket binario terminado")

    async def handle_command(self, websocket: WebSocket, data: str):
        """Procesa comandos simples (texto plano JSON opcional)."""
        try:
            import json
            msg = json.loads(data)
        except:
            msg = {"action": data}

        action = msg.get("action")
        if action == "ping":
            await websocket.send_text("pong")
        elif action == "fps":
            new_fps = int(msg.get("value", self.target_fps))
            if 1 <= new_fps <= 60:
                self.target_fps = new_fps
                await websocket.send_text(f"fps_set:{new_fps}")
            else:
                await websocket.send_text("error:fps_range")
        elif action == "camera_info":
            info = self.camera_manager.get_camera_info()
            await websocket.send_json({"type": "camera_info", "data": info})
        elif action == "stop":
            await websocket.send_text("stopping")
            await self.stop_streaming()
        else:
            await websocket.send_text("unknown_action")

# Singleton
websocket_manager: Optional[WebSocketManager] = None

def get_websocket_manager(camera_manager):
    global websocket_manager
    if websocket_manager is None:
        websocket_manager = WebSocketManager(camera_manager)
    return websocket_manager
