import json
import asyncio
import anyio
from urllib.parse import urlparse
from datetime import datetime, timezone
from fastapi import BackgroundTasks
from sqlalchemy import select, delete
from sqlalchemy.orm import Session
from pywebpush import webpush, WebPushException

from app.core.config import VAPID_PRIVATE_KEY, VAPID_CLAIMS
from app.core.database import SessionLocal
from app.models.common import Notification, UserPushSubscription
from app.schemas.base import WSMessage
from app.services import websocket as ws_service

def send_web_push(subscription_info: dict, payload_data: dict, sub_id: int | None = None):
    try:
        endpoint = subscription_info.get("endpoint", "")
        parsed_url = urlparse(endpoint)
        audience = f"{parsed_url.scheme}://{parsed_url.netloc}"
        
        claims = VAPID_CLAIMS.copy()
        claims["aud"] = audience

        webpush(
            subscription_info=subscription_info,
            data=json.dumps(payload_data),
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims=claims
        )
    except WebPushException as ex:
        if sub_id and ex.response is not None and ex.response.status_code == 410:
            db = SessionLocal()
            try:
                db.execute(delete(UserPushSubscription).where(UserPushSubscription.id == sub_id))
                db.commit()
            except Exception:
                pass
            finally:
                db.close()

def dispatch_web_pushes(user_id: int, title: str, text: str, n_id: int, n_type: str):
    db = SessionLocal()
    try:
        subs = db.scalars(select(UserPushSubscription).where(UserPushSubscription.user_id == user_id)).all()
        for sub in subs:
            send_web_push(
                subscription_info=sub.subscription_data,
                payload_data={
                    "title": title,
                    "text": text,
                    "notificationId": n_id,
                    "type": n_type
                },
                sub_id=sub.id
            )
    except Exception as e:
        print(f"[PUSH-ERROR] Ошибка рассылки push-уведомлений: {e}")
    finally:
        db.close()

def add_notification(
    db: Session, 
    bg_tasks: BackgroundTasks | None, 
    user_id: int, 
    title: str, 
    text_data: str, 
    n_type: str = "info",
    requester_id: int | None = None,
    pvz_id: int | None = None,
    status: str | None = None,
    reject_reason: str | None = None  # 👈 Добавлено
) -> Notification:
    """Универсальный хелпер сохранения уведомления в БД, рассылки Push и WebSocket."""
    n = Notification(
        user_id=user_id,
        title=title,
        text=text_data,
        type=n_type,
        requester_id=requester_id,
        pvz_id=pvz_id,
        status=status,
        reject_reason=reject_reason   # 👈 Сохраняем в БД
    )
    db.add(n)
    db.commit()
    db.refresh(n)
    
    if bg_tasks:
        bg_tasks.add_task(dispatch_web_pushes, user_id, title, text_data, n.id, n_type)
    else:
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                loop.create_task(anyio.to_thread.run_sync(dispatch_web_pushes, user_id, title, text_data, n.id, n_type))
        except RuntimeError:
            pass

    ws_payload = WSMessage(
        type="notification",
        event="new_notification",
        data={
            "id": n.id,
            "title": title,
            "text": text_data,
            "type": n_type,
            "requester_id": requester_id,
            "pvz_id": pvz_id,
            "status": status,
            "reject_reason": reject_reason, # 👈 Передаем по WebSocket
            "created_at": n.created_at.isoformat() if n.created_at else None
        },
        timestamp=datetime.now(timezone.utc).isoformat()
    )

    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            loop.create_task(ws_service.manager.send_to_user(user_id, ws_payload))
            return n
    except RuntimeError:
        pass

    if ws_service.MAIN_LOOP and ws_service.MAIN_LOOP.is_running():
        try:
            asyncio.run_coroutine_threadsafe(ws_service.manager.send_to_user(user_id, ws_payload), ws_service.MAIN_LOOP)
        except Exception as ws_err:
            print(f"[WS-DISPATCH-ERROR] Ошибка отправки WebSocket: {ws_err}")

    return n