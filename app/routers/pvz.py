from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Request, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user, now_utc
from app.models.pvz import PVZ
from app.models.common import Notification
from app.models.user import User
from app.schemas.pvz import PVZOut, CreatePVZRequest, UpdatePVZRequest, ResolveAccessRequest
from app.services.push import add_notification

router = APIRouter(tags=["PVZ"])

@router.get("/pvz", response_model=list[PVZOut])
def get_pvz_list(db: Session = Depends(get_db), u = Depends(get_current_user)):
    stmt = select(PVZ).where(PVZ.is_active == True)
    if u.role == "manager":
        stmt = stmt.where(PVZ.manager_user_id == u.id)
    elif u.role not in ("owner", "admin"):
        if not u.assigned_pvz_ids: return []
        stmt = stmt.where(PVZ.id.in_(u.assigned_pvz_ids))
    return db.scalars(stmt).all()

@router.post("/pvz", response_model=PVZOut)
def create_pvz(data: CreatePVZRequest, db: Session = Depends(get_db), u = Depends(get_manager_user)):
    return save_obj(db, PVZ(**data.model_dump()))

@router.put("/pvz/{pvz_id}", response_model=PVZOut)
def update_pvz(pvz_id: int, data: UpdatePVZRequest, db: Session = Depends(get_db), u = Depends(get_manager_user)):
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id: raise HTTPException(403, "Чужой ПВЗ")
    for k, v in data.model_dump(exclude_unset=True).items(): setattr(p, k, v)
    return save_obj(db, p)

@router.delete("/pvz/{pvz_id}")
def delete_pvz(pvz_id: int, db: Session = Depends(get_db), u = Depends(get_manager_user)):
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id: raise HTTPException(403, "Чужой ПВЗ")
    p.is_active = False
    db.commit()
    return {"status": "deleted"}

@router.post("/pvz/ip-login/{pvz_id}")
def pvz_ip_login(pvz_id: int, req: Request, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, pvz_id)
    ip = req.client.host
    if ip not in [i.strip() for i in (p.allowed_ips or "").split(",")]: raise HTTPException(403, "IP не разрешён")
    if p.manager_user_id: 
        add_notification(db, bg_tasks, p.manager_user_id, "Новый вход в ПВЗ", f"Зафиксирован вход с IP {ip} на пункте «{p.name}».", "info")
    db.commit()
    return {"success": True, "ip": ip, "pvz_id": p.id}

@router.post("/pvz/request-access/{pvz_id}")
def request_pvz_access(pvz_id: int, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, pvz_id)
    if not p.manager_user_id: raise HTTPException(400, "У данного ПВЗ нет руководителя")
    
    n = add_notification(
        db, bg_tasks, p.manager_user_id, "Запрос доступа к ПВЗ", 
        f"Сотрудник {u.full_name or u.login} запрашивает доступ к пункту «{p.name}».", 
        "access_request", requester_id=u.id, pvz_id=p.id, status="pending"
    )
    return {"notification_id": n.id, "status": "pending"}

@router.get("/pvz/request-access/{pvz_id}/status")
def get_pvz_access_status(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = db.scalar(select(Notification).where(Notification.requester_id == u.id, Notification.pvz_id == pvz_id, Notification.type == "access_request").order_by(Notification.created_at.desc()))
    return {"status": n.status or "pending"} if n else {"status": "none"}

@router.post("/notifications/{n_id}/resolve")
def resolve_access(n_id: int, data: ResolveAccessRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id: raise HTTPException(403)
    if data.status not in {"approved", "rejected"}: raise HTTPException(400, "Invalid")
    
    n.status, n.read = data.status, True
    
    if n.type == "access_request" and n.requester_id and n.pvz_id:
        pvz_obj = db.get(PVZ, n.pvz_id)
        p_name = pvz_obj.name if pvz_obj else "ПВЗ"
        is_approved = data.status == "approved"
        
        add_notification(
            db, bg_tasks, n.requester_id, "Доступ предоставлен" if is_approved else "Доступ отклонен", 
            f"Ваш запрос на доступ к ПВЗ «{p_name}» был {'одобрено' if is_approved else 'отклонен руководством'}.", 
            "success" if is_approved else "error"
        )
        
        if is_approved and (req_u := db.get(User, n.requester_id)):
            req_u.selected_pvz_id, req_u.selected_pvz_expires_at = n.pvz_id, now_utc() + timedelta(hours=12)
            if pvz_obj and pvz_obj.timezone:
                req_u.timezone = pvz_obj.timezone
            
    db.commit()
    return {"status": "ok"}