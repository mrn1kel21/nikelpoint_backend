# ================================================================================
# FILE: app/routers/notifications.py
# ================================================================================

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status, Query, HTTPException
from sqlalchemy import select, delete, update
from sqlalchemy.orm import Session

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user, verify_ws_token
from app.models.common import Notification, UserPushSubscription
from app.models.user import User
from app.schemas.common import NotificationOut, PushSubscriptionModel, BulkDeleteRequest
from app.schemas.base import WSMessage
from app.services.websocket import manager, broadcast_data_update

router = APIRouter(tags=["Notifications & WS"])


# --- МАРШРУТЫ УВЕДОМЛЕНИЙ ---

@router.get("/notifications", response_model=list[NotificationOut])
def get_notifications(
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Получение всех уведомлений текущего пользователя, отсортированных по дате."""
    return db.scalars(
        select(Notification)
        .where(Notification.user_id == u.id)
        .order_by(Notification.created_at.desc())
    ).all()


@router.put("/notifications/read-all")
def mark_all_read(
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Пометить все уведомления пользователя как прочитанные."""
    db.execute(
        update(Notification)
        .where(Notification.user_id == u.id, Notification.read == False)
        .values(read=True)
    )
    db.commit()
    return {"status": "ok"}


@router.delete("/notifications/all")
def delete_all_notifications(
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Удаление всех уведомлений текущего пользователя."""
    db.execute(delete(Notification).where(Notification.user_id == u.id))
    db.commit()
    return {"status": "ok"}


@router.post("/notifications/bulk-delete")
def delete_bulk_notifications(
    req: BulkDeleteRequest,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Массовое удаление выбранных уведомлений по их ID."""
    if req.ids:
        db.execute(
            delete(Notification).where(
                Notification.user_id == u.id,
                Notification.id.in_(req.ids)
            )
        )
        db.commit()
    return {"status": "ok"}


@router.put("/notifications/{n_id}/read", response_model=NotificationOut)
def mark_read(
    n_id: int,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Пометить конкретное уведомление как прочитанное."""
    n = get_or_404(db, Notification, n_id, "Уведомление не найдено")
    if n.user_id != u.id:
        raise HTTPException(status_code=403, detail="Доступ к данному уведомлению запрещен")

    n.read = True
    db.commit()
    db.refresh(n)
    return n


@router.delete("/notifications/{n_id}")
def delete_notification(
    n_id: int,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Удаление конкретного уведомления пользователя."""
    n = get_or_404(db, Notification, n_id, "Уведомление не найдено")
    if n.user_id != u.id:
        raise HTTPException(status_code=403, detail="Доступ к данному уведомлению запрещен")

    db.delete(n)
    db.commit()
    return {"status": "ok"}


# --- WEB PUSH ПОДПИСКИ ---

@router.post("/auth/push-subscribe")
def subscribe_push(
    sub: PushSubscriptionModel,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Регистрация подписки на Web Push уведомления браузера/устройства."""
    existing_subs = db.scalars(
        select(UserPushSubscription).where(UserPushSubscription.user_id == u.id)
    ).all()
    
    matched_sub = next(
        (s for s in existing_subs if s.subscription_data.get("endpoint") == sub.endpoint),
        None
    )

    if matched_sub:
        matched_sub.subscription_data = sub.model_dump()
        db.commit()
    else:
        db.add(UserPushSubscription(user_id=u.id, subscription_data=sub.model_dump()))
        db.commit()

    return {"status": "subscribed"}


# --- WEBSOCKET И СИСТЕМНЫЕ ОПОВЕЩЕНИЯ ---

@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str | None = Query(None)):
    """Точка подключения WebSocket клиентов для получения уведомлений в реальном времени."""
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
            if "ping" in data.lower():
                await websocket.send_json({
                    "type": "system",
                    "event": "pong",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                })
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)
    except Exception:
        manager.disconnect(websocket, user_id)


@router.post("/notifications/test/{user_id}")
async def send_test_notification(
    user_id: int,
    payload: dict | None = None,
    u: User = Depends(get_manager_user)
):
    """Тестовая отправка WebSocket-уведомления пользователю (для руководителей и администраторов)."""
    msg = WSMessage(
        type="notification",
        event="test_notification",
        data=payload or {"text": "Тестовое WebSocket уведомление"}
    )
    await manager.send_to_user(user_id, msg)
    return {"status": "sent", "user_id": user_id}


@router.post("/broadcast")
async def broadcast_message(
    payload: dict | None = None,
    u: User = Depends(get_manager_user)
):
    """Широковещательная рассылка системного сообщения всем подключенным клиентам."""
    msg = WSMessage(
        type="notification",
        event="broadcast",
        data=payload or {"text": "Системное сообщение платформы"}
    )
    await manager.broadcast(msg)
    return {"status": "broadcasted"}