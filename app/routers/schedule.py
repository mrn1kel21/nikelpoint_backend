from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.pvz import PVZ, PVZSchedule
from app.schemas.pvz import ScheduleUpdate
from app.services.websocket import broadcast_data_update

router = APIRouter(prefix="/schedule", tags=["Schedule"])

@router.get("/{p_id}/{y}/{m}")
def get_schedule(p_id: int, y: int, m: int, u = Depends(get_current_user), db: Session = Depends(get_db)):
    s = db.scalar(select(PVZSchedule).where(PVZSchedule.pvz_id == p_id, PVZSchedule.year == y, PVZSchedule.month == m))
    return {"data": s.data if s else None}

@router.post("/{p_id}/{y}/{m}")
def update_schedule(p_id: int, y: int, m: int, req: ScheduleUpdate, u = Depends(get_manager_user), db: Session = Depends(get_db)):
    if u.role == "manager":
        pvz = db.get(PVZ, p_id)
        if not pvz or pvz.manager_user_id != u.id: raise HTTPException(403, "Чужой ПВЗ")
    s = db.scalar(select(PVZSchedule).where(PVZSchedule.pvz_id == p_id, PVZSchedule.year == y, PVZSchedule.month == m))
    if s: s.data = req.data
    else: db.add(PVZSchedule(pvz_id=p_id, year=y, month=m, data=req.data))
    db.commit()
    broadcast_data_update("schedule_updated")
    return {"status": "ok"}