from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user, get_current_admin, now_utc
from app.models.shift import Shift, ShiftRate
from app.models.pvz import PVZ
from app.schemas.shift import ShiftOut, ShiftOpenRequest, ShiftCloseRequest, ManualShiftRequest, UpdateShiftRatesRequest
from app.services.push import add_notification
from app.services.websocket import broadcast_pvz_shift_status, broadcast_data_update
from app.services.shift_tasks import get_rate_for_role

router = APIRouter(tags=["Shifts"])

@router.get("/shifts")
def get_unified_shifts(scope: Literal["my", "managed", "all"] = "my", u = Depends(get_current_user), db: Session = Depends(get_db)):
    if scope == "my":
        return db.scalars(select(Shift).where(Shift.user_id == u.id).order_by(Shift.start_time.desc())).all()
    elif scope in ("managed", "all"):
        if u.role not in ("manager", "owner", "admin"): raise HTTPException(403)
        return db.scalars(select(Shift).order_by(Shift.start_time.desc())).all()

@router.post("/shift/open", response_model=ShiftOut)
def open_shift(data: ShiftOpenRequest, bg_tasks: BackgroundTasks, u = Depends(get_current_user), db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, data.pvz_id)
    if db.scalar(select(Shift).where(Shift.user_id == u.id, Shift.status == "active")): raise HTTPException(400, "У вас уже есть активная смена")
    s = Shift(user_id=u.id, user_full_name=u.full_name or u.login, pvz_id=p.id, pvz_name=p.name, shift_role=data.shift_role, start_time=now_utc(), box_count=data.box_count)
    p.has_active_shift = True
    saved = save_obj(db, s)
    broadcast_pvz_shift_status(p.id, True)
    broadcast_data_update("leaderboard_updated")
    return saved

@router.post("/shift/close", response_model=ShiftOut)
def close_shift(data: ShiftCloseRequest, bg_tasks: BackgroundTasks, u = Depends(get_current_user), db: Session = Depends(get_db)):
    s = get_or_404(db, Shift, data.shift_id)
    if s.user_id != u.id or s.status == "closed": raise HTTPException(403)
    s.end_time, s.status = now_utc(), "closed"
    hours = max(0.0, (s.end_time - s.start_time).total_seconds() / 3600.0)
    s.income = round(hours * get_rate_for_role(db, s.shift_role), 2)
    saved = save_obj(db, s)
    broadcast_data_update("leaderboard_updated")
    return saved

@router.get("/shift/active")
def get_active_shifts(u = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Shift).where(Shift.status == "active")).all()