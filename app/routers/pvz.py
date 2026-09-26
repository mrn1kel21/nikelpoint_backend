# ================================================================================
# FILE: app/routers/pvz.py
# ================================================================================

import json
import asyncio
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, BackgroundTasks, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select, and_
from sqlalchemy.orm import Session

from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user, now_utc, ensure_utc
from app.models.pvz import PVZ
from app.models.shift import Shift
from app.models.common import Notification, StoredFile
from app.models.user import User
from app.schemas.pvz import PVZOut, CreatePVZRequest, UpdatePVZRequest, ResolveAccessRequest
from app.services.push import add_notification
from app.services.websocket import broadcast_data_update, broadcast_pvz_shift_status

from app.services.wb_rating import (
    find_wb_id_by_address, get_single_wb_rating, sync_all_pvz_wb_ratings, search_wb_pickups
)

router = APIRouter(tags=["PVZ"])


def get_client_ip(req: Request) -> str:
    """Извлекает реальный IP клиента с учетом заголовков обратного прокси."""
    forwarded = req.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    real_ip = req.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return req.client.host if req.client else "127.0.0.1"


@router.get("/pvz", response_model=list[PVZOut])
def get_pvz_list(db: Session = Depends(get_db), u: User = Depends(get_current_user)):
    """Получение ПВЗ с учетом роли, назначений и временного доступа."""
    stmt = select(PVZ)

    # Админская страница должна видеть отключённые ПВЗ, чтобы их можно было вернуть.
    if u.role not in ("owner", "admin"):
        stmt = stmt.where(PVZ.is_active == True)

    if u.role == "manager":
        stmt = stmt.where(PVZ.manager_user_id == u.id)
    elif u.role not in ("owner", "admin"):
        allowed_ids = set(u.assigned_pvz_ids or [])
        
        # Если у сотрудника есть активный временный доступ (12 часов) к ПВЗ
        if u.selected_pvz_id and u.selected_pvz_expires_at:
            if now_utc() <= ensure_utc(u.selected_pvz_expires_at):
                allowed_ids.add(u.selected_pvz_id)

        if not allowed_ids:
            return []
        stmt = stmt.where(PVZ.id.in_(list(allowed_ids)))

    return db.scalars(stmt).all()


@router.post("/pvz", response_model=PVZOut)
async def create_pvz(data: CreatePVZRequest, db: Session = Depends(get_db), u: User = Depends(get_manager_user)):
    """Создание нового ПВЗ с авто-определением рейтинга Wildberries."""
    pvz_dict = data.model_dump()
    wb_id = pvz_dict.get("wb_id")

    # Если WB ID не задан вручную, пробуем найти по адресу точки
    if not wb_id and pvz_dict.get("address"):
        wb_id = await find_wb_id_by_address(pvz_dict["address"])
        if wb_id:
            pvz_dict["wb_id"] = wb_id

    # Если WB ID известен, сразу считываем свежий рейтинг
    if wb_id:
        rating = await get_single_wb_rating(wb_id)
        if rating is not None:
            pvz_dict["rating"] = rating
            pvz_dict["rating_updated_at"] = now_utc()

    pvz = save_obj(db, PVZ(**pvz_dict))
    broadcast_data_update("pvz_updated")
    return pvz


@router.put("/pvz/{pvz_id}", response_model=PVZOut)
async def update_pvz(pvz_id: int, data: UpdatePVZRequest, db: Session = Depends(get_db), u: User = Depends(get_manager_user)):
    """Обновление параметров ПВЗ."""
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id:
        raise HTTPException(403, "У вас нет прав на управление данным ПВЗ")

    dump = data.model_dump(exclude_unset=True)
    for k, v in dump.items():
        setattr(p, k, v)

    # Если обновился адрес или wb_id, актуализируем рейтинг
    if "wb_id" in dump and dump["wb_id"]:
        new_rating = await get_single_wb_rating(dump["wb_id"])
        if new_rating is not None:
            p.rating = new_rating
            p.rating_updated_at = now_utc()

    saved = save_obj(db, p)
    broadcast_data_update("pvz_updated")
    return saved

@router.post("/pvz/{pvz_id}/sync-rating")
async def sync_single_pvz_rating(pvz_id: int, db: Session = Depends(get_db), u: User = Depends(get_manager_user)):
    """Принудительное обновление рейтинга ПВЗ из карт Wildberries."""
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id:
        raise HTTPException(403, "У вас нет прав на управление данным ПВЗ")

    # Если WB ID еще нет — пробуем найти по адресу
    if not p.wb_id and p.address:
        p.wb_id = await find_wb_id_by_address(p.address)

    if not p.wb_id:
        raise HTTPException(400, "Не указан WB ID пункта, и его не удалось определить автоматически по адресу.")

    rating = await get_single_wb_rating(p.wb_id)
    if rating is None:
        raise HTTPException(502, "Wildberries временно не вернул рейтинг для данного пункта.")

    p.rating = rating
    p.rating_updated_at = now_utc()
    db.commit()

    broadcast_data_update("pvz_updated")
    return {"status": "ok", "pvz_id": p.id, "wb_id": p.wb_id, "rating": p.rating}

@router.post("/pvz/sync-all-ratings")
async def sync_all_ratings_endpoint(u: User = Depends(get_manager_user)):
    """Массовая ручная синхронизация рейтингов всех ПВЗ."""
    asyncio.create_task(sync_all_pvz_wb_ratings())
    return {"status": "started", "message": "Фоновая синхронизация запущена"}


@router.get("/pvz/wb-lookup")
async def lookup_wb_points(
    query: str = Query(min_length=2, description="Поисковый запрос адреса или названия ПВЗ"),
    u: User = Depends(get_manager_user)
):
    """Поиск пункта выдачи на карте WB по названию/адресу (для быстрого выбора ID)."""
    return await search_wb_pickups(query)


@router.delete("/pvz/{pvz_id}")
def delete_pvz(pvz_id: int, db: Session = Depends(get_db), u: User = Depends(get_manager_user)):
    """Мягкое отключение ПВЗ."""
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id:
        raise HTTPException(403, "У вас нет прав на управление данным ПВЗ")

    p.is_active = False
    db.commit()
    broadcast_data_update("pvz_updated")
    return {"status": "deleted"}


@router.post("/pvz/ip-login/{pvz_id}")
def pvz_ip_login(
    pvz_id: int,
    req: Request,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Вход на ПВЗ по разрешенному IP-адресу."""
    p = get_or_404(db, PVZ, pvz_id)
    ip = get_client_ip(req)
    
    allowed_ips = [i.strip() for i in (p.allowed_ips or "").split(",") if i.strip()]
    if not allowed_ips or ip not in allowed_ips:
        raise HTTPException(403, f"IP-адрес {ip} не входит в список доверенных для «{p.name}»")

    # Устанавливаем доступ на 12 часов и синхронизируем часовой пояс
    u.selected_pvz_id = p.id
    u.selected_pvz_expires_at = now_utc() + timedelta(hours=12)
    if p.timezone:
        u.timezone = p.timezone

    if p.manager_user_id and p.manager_user_id != u.id:
        add_notification(
            db, bg_tasks, p.manager_user_id, "Вход в ПВЗ по IP",
            f"Сотрудник {u.full_name or u.login} вошел с доверенного IP {ip} на пункте «{p.name}».",
            "info"
        )
        
    db.commit()
    broadcast_data_update("pvz_updated")
    return {"success": True, "ip": ip, "pvz_id": p.id}


@router.post("/pvz/request-access/{pvz_id}")
def request_pvz_access(
    pvz_id: int,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Запрос сотрудника на доступ к ПВЗ при отсутствии сети."""
    p = get_or_404(db, PVZ, pvz_id)
    if not p.manager_user_id:
        raise HTTPException(400, "У данного ПВЗ не назначен руководитель")

    n = add_notification(
        db, bg_tasks, p.manager_user_id, "Запрос доступа к ПВЗ",
        f"Сотрудник {u.full_name or u.login} запрашивает доступ к пункту «{p.name}».",
        "access_request", requester_id=u.id, pvz_id=p.id, status="pending"
    )
    return {"notification_id": n.id, "status": "pending"}


@router.get("/pvz/request-access/{pvz_id}/status")
def get_pvz_access_status(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Проверка текущего статуса запроса доступа с учетом 12-часового срока действия."""
    n = db.scalar(
        select(Notification)
        .where(
            Notification.requester_id == u.id,
            Notification.pvz_id == pvz_id,
            Notification.type == "access_request"
        )
        .order_by(Notification.created_at.desc())
    )
    if not n:
        return {"status": "none"}

    # Если доступ был одобрен, проверяем, активен ли он сейчас
    if n.status == "approved":
        if u.selected_pvz_id == pvz_id and u.selected_pvz_expires_at:
            if now_utc() <= ensure_utc(u.selected_pvz_expires_at):
                return {"status": "approved"}
        return {"status": "none"}

    return {"status": n.status or "pending"}


@router.get("/pvz/{pvz_id}/events")
async def get_pvz_events(
    pvz_id: int,
    request: Request,
    db: Session = Depends(get_db),
    u: User = Depends(get_current_user)
):
    """Эндпоинт реального времени (SSE), последних событий и статуса аудита/инвентаризации."""
    p = get_or_404(db, PVZ, pvz_id)

    accept = request.headers.get("accept", "")
    if "text/event-stream" in accept:
        async def event_generator():
            try:
                yield f"data: {json.dumps({'event': 'connected', 'pvz_id': pvz_id, 'has_active_shift': p.has_active_shift})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    await asyncio.sleep(15)
                    yield f"data: {json.dumps({'event': 'ping', 'timestamp': datetime.now(timezone.utc).isoformat()})}\n\n"
            except asyncio.CancelledError:
                pass

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    # Проверяем, сданы ли аудит и инвентаризация в текущем месяце для этого ПВЗ
    now = datetime.now(timezone.utc)
    start_of_month = datetime(now.year, now.month, 1, tzinfo=timezone.utc)

    has_audit = bool(
        db.scalar(
            select(StoredFile.id).where(
                StoredFile.pvz_id == pvz_id,
                StoredFile.report_type == "audit",
                StoredFile.created_at >= start_of_month
            ).limit(1)
        )
    )

    has_inventory = bool(
        db.scalar(
            select(StoredFile.id).where(
                StoredFile.pvz_id == pvz_id,
                StoredFile.report_type == "inventory",
                StoredFile.created_at >= start_of_month
            ).limit(1)
        )
    )

    shifts = db.scalars(
        select(Shift)
        .where(Shift.pvz_id == pvz_id)
        .order_by(Shift.start_time.desc())
        .limit(10)
    ).all()

    notifications = db.scalars(
        select(Notification)
        .where(Notification.pvz_id == pvz_id)
        .order_by(Notification.created_at.desc())
        .limit(10)
    ).all()

    events_list = []
    for s in shifts:
        events_list.append({
            "id": f"shift-{s.id}",
            "type": "shift",
            "title": f"Смена ({s.status})",
            "text": f"{s.user_full_name}: {s.shift_role or 'Сотрудник'}",
            "created_at": s.start_time.isoformat() if s.start_time else None
        })
    for notif in notifications:
        events_list.append({
            "id": f"notif-{notif.id}",
            "type": notif.type,
            "title": notif.title,
            "text": notif.text,
            "created_at": notif.created_at.isoformat() if notif.created_at else None
        })

    events_list.sort(key=lambda x: x.get("created_at") or "", reverse=True)

    return {
        "pvz_id": pvz_id,
        "has_active_shift": p.has_active_shift,
        "audit": not has_audit,          # True = аудит еще НЕ сдан в этом месяце (горит бейдж)
        "inventory": not has_inventory,  # True = инвентаризация еще НЕ сдана (горит бейдж)
        "events": events_list
    }


@router.post("/notifications/{n_id}/resolve")
def resolve_access(
    n_id: int,
    data: ResolveAccessRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Одобрение или отклонение руководителем запроса доступа к ПВЗ."""
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id:
        raise HTTPException(403, "У вас нет прав на обработку этого уведомления")
    if data.status not in {"approved", "rejected"}:
        raise HTTPException(400, "Некорректный статус решения")

    n.status, n.read = data.status, True

    if n.type == "access_request" and n.requester_id and n.pvz_id:
        pvz_obj = db.get(PVZ, n.pvz_id)
        p_name = pvz_obj.name if pvz_obj else "ПВЗ"
        is_approved = data.status == "approved"

        add_notification(
            db, bg_tasks, n.requester_id,
            "Доступ предоставлен" if is_approved else "Доступ отклонен",
            f"Ваш запрос на доступ к ПВЗ «{p_name}» был {'одобрен' if is_approved else 'отклонен руководством'}.",
            "success" if is_approved else "error"
        )

        if is_approved and (req_u := db.get(User, n.requester_id)):
            req_u.selected_pvz_id = n.pvz_id
            req_u.selected_pvz_expires_at = now_utc() + timedelta(hours=12)
            if pvz_obj and pvz_obj.timezone:
                req_u.timezone = pvz_obj.timezone

    db.commit()
    broadcast_data_update("pvz_updated")
    return {"status": "ok"}