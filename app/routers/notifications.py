from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status, Query, HTTPException
from sqlalchemy import select, delete, update
from sqlalchemy.orm import Session
from datetime import datetime, timezone

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user, verify_ws_token
from app.models.common import Notification, UserPushSubscription
from app.schemas.common import NotificationOut, PushSubscriptionModel, BulkDeleteRequest
from app.schemas.base import WSMessage
from app.services.websocket import manager, broadcast_data_update

router = APIRouter(tags=["Notifications & WS"])

@router.get("/notifications", response_model=list[NotificationOut])
def get_notifications(u = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Notification).where(Notification.user_id == u.id).order_by(Notification.created_at.desc())).all()

@router.put("/notifications/{n_id}/read", response_model=NotificationOut)
def mark_read(n_id: int, u = Depends(get_current_user), db: Session = Depends(get_db)):
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id: raise HTTPException(404)
    n.read = True
    db.commit()
    return n

@router.put("/notifications/read-all")
def mark_all_read(u = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(update(Notification).where(Notification.user_id == u.id, Notification.read == False).values(read=True))
    db.commit()
    return {"status": "ok"}

@router.delete("/notifications/all")
def delete_all_notifications(u = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(delete(Notification).where(Notification.user_id == u.id))
    db.commit()
    return {"status": "ok"}

@router.post("/notifications/bulk-delete")
def delete_bulk_notifications(req: BulkDeleteRequest, u = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(delete(Notification).where(Notification.user_id == u.id, Notification.id.in_(req.ids)))
    db.commit()
    return {"status": "ok"}

@router.delete("/notifications/{n_id}")
def delete_notification(n_id: int, u = Depends(get_current_user), db: Session = Depends(get_db)):
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id: raise HTTPException(403)
    db.delete(n)
    db.commit()
    return {"status": "ok"}

@router.post("/auth/push-subscribe")
def subscribe_push(sub: PushSubscriptionModel, u = Depends(get_current_user), db: Session = Depends(get_db)):
    existing_subs = db.scalars(select(UserPushSubscription).where(UserPushSubscription.user_id == u.id)).all()
    matched_sub = next((s for s in existing_subs if s.subscription_data.get("endpoint") == sub.endpoint), None)
            
    if matched_sub:
        matched_sub.subscription_data = sub.model_dump()
        db.commit()
    else:
        db.add(UserPushSubscription(user_id=u.id, subscription_data=sub.model_dump()))
        db.commit()
        
    return {"status": "subscribed"}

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

    welcome_msg = WSMessage(
        type="system",
        event="welcome",
        data={"message": f"Connected successfully as user {user_id}", "user_id": user_id},
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    await websocket.send_json(welcome_msg.model_dump())

    try:
        while True:
            data = await websocket.receive_text()
            if data.strip().lower() == "ping" or "ping" in data:
                await websocket.send_json({"type": "system", "event": "pong"})
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)
    except Exception:
        manager.disconnect(websocket, user_id)

@router.post("/notifications/test/{user_id}")
async def send_test_notification(user_id: int, payload: dict | None = None, u = Depends(get_manager_user)):
    msg = WSMessage(type="notification", event="test_notification", data=payload or {"text": "Test WS Notification"})
    await manager.send_to_user(user_id, msg)
    return {"status": "sent", "user_id": user_id}

@router.post("/broadcast")
async def broadcast_message(payload: dict | None = None, u = Depends(get_manager_user)):
    msg = WSMessage(type="notification", event="broadcast", data=payload or {"text": "Системное сообщение"})
    await manager.broadcast(msg)
    return {"status": "broadcasted"}