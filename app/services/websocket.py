import asyncio
from typing import Dict, List, Any
from datetime import datetime, timezone
from fastapi import WebSocket
from app.schemas.base import WSMessage

# Глобальная ссылка на главный Event Loop (устанавливается в main.py при старте)
MAIN_LOOP = None

class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[int, List[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, user_id: int):
        await websocket.accept()
        if user_id not in self.active_connections:
            self.active_connections[user_id] = []
        self.active_connections[user_id].append(websocket)

    def disconnect(self, websocket: WebSocket, user_id: int):
        if user_id in self.active_connections:
            if websocket in self.active_connections[user_id]:
                self.active_connections[user_id].remove(websocket)
            if not self.active_connections[user_id]:
                del self.active_connections[user_id]

    async def send_to_user(self, user_id: int, message: Dict[str, Any] | WSMessage):
        payload = message.model_dump() if isinstance(message, WSMessage) else message
        if user_id in self.active_connections:
            dead_sockets = []
            for connection in list(self.active_connections[user_id]):
                try:
                    await connection.send_json(payload)
                except Exception:
                    dead_sockets.append(connection)
            for ws in dead_sockets:
                self.disconnect(ws, user_id)

    async def broadcast(self, message: Dict[str, Any] | WSMessage):
        payload = message.model_dump() if isinstance(message, WSMessage) else message
        for user_id, connections in list(self.active_connections.items()):
            dead_sockets = []
            for connection in list(connections):
                try:
                    await connection.send_json(payload)
                except Exception:
                    dead_sockets.append(connection)
            for ws in dead_sockets:
                self.disconnect(ws, user_id)

manager = ConnectionManager()

async def heartbeat_loop():
    """Фоновый цикл отправки ping-пакетов каждые 30 секунд."""
    while True:
        try:
            await asyncio.sleep(30)
            ping_msg = WSMessage(
                type="system",
                event="ping",
                data={},
                timestamp=datetime.now(timezone.utc).isoformat()
            )
            await manager.broadcast(ping_msg)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print("[WS-HEARTBEAT] Ошибка в цикле хартбита:", e)

def broadcast_data_update(event_type: str = "data_updated", data: dict | None = None):
    """Безопасная отправка сигнала обновления данных из любого потока."""
    global MAIN_LOOP
    ws_payload = WSMessage(
        type="data_update",
        event=event_type,
        data=data or {},
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(manager.broadcast(ws_payload))
    except RuntimeError:
        if MAIN_LOOP and MAIN_LOOP.is_running():
            try:
                asyncio.run_coroutine_threadsafe(manager.broadcast(ws_payload), MAIN_LOOP)
            except Exception as err:
                print(f"[WS-BROADCAST-ERROR] {err}")

def broadcast_pvz_shift_status(pvz_id: int, has_active_shift: bool):
    """Уведомление об изменении статуса смены на ПВЗ."""
    global MAIN_LOOP
    ws_payload = WSMessage(
        type="pvz",
        event="shift_status_updated",
        data={
            "pvz_id": pvz_id,
            "has_active_shift": has_active_shift
        },
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(manager.broadcast(ws_payload))
    except RuntimeError:
        if MAIN_LOOP and MAIN_LOOP.is_running():
            try:
                asyncio.run_coroutine_threadsafe(manager.broadcast(ws_payload), MAIN_LOOP)
            except Exception as err:
                print(f"[WS-SHIFT-STATUS-ERROR] {err}")