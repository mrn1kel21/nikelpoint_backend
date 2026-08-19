import json
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status, Query
from sqlalchemy import select, delete, update
from sqlalchemy.orm import Session

from datetime import datetime, timedelta, timezone

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user, verify_ws_token
from app.models.common import Notification, UserPushSubscription
from app.schemas.common import NotificationOut, PushSubscriptionModel, BulkDeleteRequest
from app.schemas.base import WSMessage
from app.services.websocket import manager

router = APIRouter(tags=["Notifications & WS"])

@router.get("/notifications", response_model=list[NotificationOut])
def get_notifications(u = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Notification).where(Notification.user_id == u.id).order_by(Notification.created_at.desc())).all()

@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str | None = Query(None)):
    # 1. Принимаем WebSocket-соединение СРАЗУ, чтобы браузер не рвал связь
    await websocket.accept()

    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # 2. Проверяем токен
    try:
        user_id = verify_ws_token(token)
    except Exception as err:
        print(f"[WS-AUTH-ERROR] Ошибка авторизации WebSocket: {err}")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # 3. Добавляем в список активных подключений
    if user_id not in manager.active_connections:
        manager.active_connections[user_id] = []
    manager.active_connections[user_id].append(websocket)

    # Приветственное сообщение
    welcome_msg = WSMessage(
        type="system",
        event="welcome",
        data={"message": f"Connected successfully as user {user_id}", "user_id": user_id},
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    await websocket.send_json(welcome_msg.model_dump())

    # 4. Слушаем входящие ping-сообщения
    try:
        while True:
            data = await websocket.receive_text()
            if data.strip().lower() == "ping" or "ping" in data:
                await websocket.send_json({"type": "system", "event": "pong"})
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)
    except Exception:
        manager.disconnect(websocket, user_id)

@router.post("/broadcast")
async def broadcast_message(payload: dict | None = None, u = Depends(get_manager_user)):
    msg = WSMessage(type="notification", event="broadcast", data=payload or {"text": "Системное сообщение"})
    await manager.broadcast(msg)
    return {"status": "broadcasted"}