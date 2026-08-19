import json
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status, Query
from sqlalchemy import select, delete, update
from sqlalchemy.orm import Session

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
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    try:
        user_id = verify_ws_token(token)
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect(websocket, user_id)
    try:
        while True:
            data = await websocket.receive_text()
            if data.strip().lower() == "ping":
                await websocket.send_json({"type": "system", "event": "pong"})
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)

@router.post("/broadcast")
async def broadcast_message(payload: dict | None = None, u = Depends(get_manager_user)):
    msg = WSMessage(type="notification", event="broadcast", data=payload or {"text": "Системное сообщение"})
    await manager.broadcast(msg)
    return {"status": "broadcasted"}