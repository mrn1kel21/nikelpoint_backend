from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.common import StandaloneFine, SeasonalPrize
from app.models.shift import Shift
from app.models.pvz import PVZ
from app.models.user import User
from app.schemas.common import IssueFineRequest, IssuePrizeRequest, AwardSeasonalPrizeRequest
from app.services.push import add_notification
from app.services.websocket import broadcast_data_update
from app.services.shift_tasks import _format_history, _format_prize_history

router = APIRouter(tags=["Fines & Prizes"])

# --- ШТРАФЫ ---

@router.get("/fines")
def get_unified_fines(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    month: str | None = Query(None),  # 👈 Фильтрация по месяцу
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    if scope == "my":
        standalone_fines = db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id)).all()
        shift_fines = db.scalars(select(Shift).where(Shift.user_id == u.id, Shift.fine_amount > 0)).all()
        out = [_format_history(f, False, db) for f in standalone_fines] + \
              [_format_history(s, True, db) for s in shift_fines if not any(sf.shift_id == s.id for sf in standalone_fines)]
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        if u.role in ("owner", "admin"):
            sf_query = select(Shift).where(Shift.fine_amount > 0)
            st_query = select(StandaloneFine)
        else:
            ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))).all()
                uids_set.update(uids)
            uids_list = list(uids_set)
            sf_query = select(Shift).where(Shift.fine_amount > 0, Shift.user_id.in_(uids_list))
            st_query = select(StandaloneFine).where(StandaloneFine.user_id.in_(uids_list))
        
        standalone_fines = db.scalars(st_query).all()
        associated_shift_ids = {f.shift_id for f in standalone_fines if f.shift_id is not None}
        if associated_shift_ids:
            sf_query = sf_query.where(~Shift.id.in_(list(associated_shift_ids)))
        shifts_with_fines = db.scalars(sf_query).all()
        out = [_format_history(f, False, db) for f in standalone_fines] + [_format_history(s, True, db) for s in shifts_with_fines]
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")
        standalone_fines = db.scalars(select(StandaloneFine)).all()
        associated_shift_ids = {f.shift_id for f in standalone_fines if f.shift_id is not None}
        legacy_shifts_query = select(Shift).where(Shift.fine_amount > 0)
        if associated_shift_ids:
            legacy_shifts_query = legacy_shifts_query.where(~Shift.id.in_(list(associated_shift_ids)))
        legacy_shifts = db.scalars(legacy_shifts_query).all()
        out = [_format_history(f, False, db) for f in standalone_fines] + [_format_history(s, True, db) for s in legacy_shifts]

    if month:
        out = [x for x in out if str(x.get("start_time") or x.get("created_at") or "").startswith(month)]

    def key_fn(x):
        if sort_by in ("amount", "fine_amount"):
            return float(x.get("fine_amount", 0) or x.get("amount", 0) or 0)
        elif sort_by in ("reason", "fine_reason"):
            return str(x.get("fine_reason", "") or x.get("reason", "") or "")
        elif sort_by in ("user", "userName", "user_full_name"):
            return str(x.get("userName", "") or "")
        elif sort_by in ("pvz", "pvz_name"):
            return str(x.get("pvz", "") or "")
        return x.get("created_at") or ""
        
    return sorted(out, key=key_fn, reverse=reverse)

@router.post("/fines")
def issue_fine(data: IssueFineRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    user = get_or_404(db, User, data.user_id)
    fine = StandaloneFine(user_id=user.id, user_full_name=user.full_name or user.login, amount=data.amount, reason=data.reason, shift_id=data.shift_id)
    db.add(fine)
    add_notification(db, bg_tasks, user.id, "Вам выписан штраф", f"Сумма: {data.amount} руб. Причина: {data.reason}", "error")
    db.commit()
    return fine

@router.delete("/fines/{f_id}")
def delete_fine(f_id: int, is_standalone: bool = True, bg_tasks: BackgroundTasks = None, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    if is_standalone:
        f = get_or_404(db, StandaloneFine, f_id)
        db.delete(f)
    else:
        s = get_or_404(db, Shift, f_id)
        s.fine_amount, s.fine_reason = 0, ""
    db.commit()
    return {"status": "success"}

# --- ПРЕМИИ ---

@router.get("/prizes")
def get_unified_prizes(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    month: str | None = Query(None),  # 👈 Фильтрация по месяцу
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    if scope == "my":
        prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.user_id == u.id)).all()
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        if u.role in ("owner", "admin"):
            prizes = db.scalars(select(SeasonalPrize)).all()
        else:
            ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))).all()
                uids_set.update(uids)
            prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.user_id.in_(list(uids_set)))).all()
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")
        prizes = db.scalars(select(SeasonalPrize)).all()

    out = [_format_prize_history(p, db) for p in prizes]

    if month:
        out = [x for x in out if str(x.get("created_at") or "").startswith(month)]
    
    def key_fn(x):
        if sort_by == "amount":
            return float(x.get("amount", 0) or 0)
        elif sort_by == "season":
            return str(x.get("season", "") or "")
        elif sort_by == "rank":
            return int(x.get("rank", 0) or 0)
        elif sort_by in ("user", "userName", "user_full_name"):
            return str(x.get("userName", "") or "")
        return x.get("created_at") or ""
    return sorted(out, key=key_fn, reverse=reverse)

@router.post("/prizes")
def issue_prize(data: IssuePrizeRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    user = get_or_404(db, User, data.user_id)
    prize = SeasonalPrize(
        user_id=user.id, user_full_name=user.full_name or user.login,
        season=data.season or "Премия", rank=data.rank or 0, amount=data.amount, congratulations=data.congratulations
    )
    db.add(prize)
    add_notification(db, bg_tasks, user.id, "🏆 Выплачена премия!", f"Вам начислена премия {data.amount} руб. Причина: {data.congratulations}", "success")
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return _format_prize_history(prize, db)

@router.delete("/prizes/{prize_id}")
def delete_prize(prize_id: int, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    prize = get_or_404(db, SeasonalPrize, prize_id)
    db.delete(prize)
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return {"status": "success"}

@router.post("/manager/award-prize")
def award_seasonal_prize(data: AwardSeasonalPrizeRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    target_user = get_or_404(db, User, data.user_id)
    existing = db.scalar(select(SeasonalPrize).where(SeasonalPrize.season == data.season, SeasonalPrize.rank == data.rank))
    if existing:
        raise HTTPException(400, f"Премия за {data.rank}-е место в сезоне {data.season} уже была выплачена")

    prize = SeasonalPrize(
        user_id=target_user.id, user_full_name=target_user.full_name or target_user.login,
        season=data.season, rank=data.rank, amount=data.amount, congratulations=data.congratulations
    )
    db.add(prize)
    add_notification(db, bg_tasks, target_user.id, "🏆 Получена сезонная премия!", f"Размер премии: {data.amount} руб. {data.congratulations}", "success")
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return {"status": "success", "prize_id": prize.id}