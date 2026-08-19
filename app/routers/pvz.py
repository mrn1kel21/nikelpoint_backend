from fastapi import APIRouter, Depends, HTTPException, Request, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.pvz import PVZ
from app.models.common import Notification
from app.schemas.pvz import PVZOut, CreatePVZRequest, UpdatePVZRequest, ResolveAccessRequest
from app.services.push import add_notification

router = APIRouter(prefix="/pvz", tags=["PVZ"])

@router.get("", response_model=list[PVZOut])
def get_pvz_list(db: Session = Depends(get_db), u = Depends(get_current_user)):
    stmt = select(PVZ).where(PVZ.is_active == True)
    if u.role == "manager":
        stmt = stmt.where(PVZ.manager_user_id == u.id)
    elif u.role not in ("owner", "admin"):
        if not u.assigned_pvz_ids: return []
        stmt = stmt.where(PVZ.id.in_(u.assigned_pvz_ids))
    return db.scalars(stmt).all()

@router.post("", response_model=PVZOut)
def create_pvz(data: CreatePVZRequest, db: Session = Depends(get_db), u = Depends(get_manager_user)):
    return save_obj(db, PVZ(**data.model_dump()))

@router.put("/{pvz_id}", response_model=PVZOut)
def update_pvz(pvz_id: int, data: UpdatePVZRequest, db: Session = Depends(get_db), u = Depends(get_manager_user)):
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id: raise HTTPException(403, "Чужой ПВЗ")
    for k, v in data.model_dump(exclude_unset=True).items(): setattr(p, k, v)
    return save_obj(db, p)

@router.delete("/{pvz_id}")
def delete_pvz(pvz_id: int, db: Session = Depends(get_db), u = Depends(get_manager_user)):
    p = get_or_404(db, PVZ, pvz_id)
    if u.role == "manager" and p.manager_user_id != u.id: raise HTTPException(403, "Чужой ПВЗ")
    p.is_active = False
    db.commit()
    return {"status": "deleted"}

@router.post("/ip-login/{pvz_id}")
def pvz_ip_login(pvz_id: int, req: Request, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, pvz_id)
    ip = req.client.host
    if ip not in [i.strip() for i in (p.allowed_ips or "").split(",")]: raise HTTPException(403, "IP не разрешён")
    if p.manager_user_id: 
        add_notification(db, bg_tasks, p.manager_user_id, "Новый вход в ПВЗ", f"Вход с IP {ip} на пункте «{p.name}».", "info")
    db.commit()
    return {"success": True, "ip": ip, "pvz_id": p.id}