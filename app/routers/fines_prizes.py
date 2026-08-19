from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.common import StandaloneFine, SeasonalPrize
from app.models.pvz import PVZ
from app.models.user import User
from app.schemas.common import IssueFineRequest, IssuePrizeRequest, AwardSeasonalPrizeRequest
from app.services.push import add_notification
from app.services.websocket import broadcast_data_update

router = APIRouter(tags=["Fines & Prizes"])

def _format_prize_history(p: SeasonalPrize, db: Session | None = None) -> dict:
    is_seasonal = bool(p.rank and p.rank > 0 and p.season and p.season != "Премия")
    return {
        "id": f"prize-{p.id}",
        "item_type": "prize",
        "user_id": p.user_id,
        "userName": p.user_full_name,
        "amount": p.amount,
        "congratulations": p.congratulations,
        "season": p.season if is_seasonal else "Премия",
        "rank": p.rank if is_seasonal else 0,
        "is_seasonal": is_seasonal,
        "date": p.created_at.strftime("%d.%m.%Y") if p.created_at else "",
        "start": p.created_at.strftime("%H:%M") if p.created_at else "",
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "sortDate": p.created_at.isoformat() if p.created_at else None,
        "status": "closed",
        "pvz": "Сезонная премия" if is_seasonal else "Премия"
    }

# --- ШТРАФЫ ---

@router.get("/fines")
def get_fines(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id)).all()

@router.post("/fines")
def issue_fine(data: IssueFineRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    user = get_or_404(db, User, data.user_id)
    fine = StandaloneFine(user_id=user.id, user_full_name=user.full_name or user.login, amount=data.amount, reason=data.reason, shift_id=data.shift_id)
    db.add(fine)
    add_notification(db, bg_tasks, user.id, "Вам выписан штраф", f"Сумма: {data.amount} руб. Причина: {data.reason}", "error")
    db.commit()
    return fine

@router.delete("/fines/{f_id}")
def delete_fine(f_id: int, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    f = get_or_404(db, StandaloneFine, f_id)
    db.delete(f)
    db.commit()
    return {"status": "success"}

# --- ПРЕМИИ ---

@router.get("/prizes")
def get_unified_prizes(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    month: str | None = None,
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