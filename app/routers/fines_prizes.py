from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.common import StandaloneFine, SeasonalPrize
from app.models.user import User
from app.schemas.common import IssueFineRequest, IssuePrizeRequest, AwardSeasonalPrizeRequest
from app.services.push import add_notification

router = APIRouter(tags=["Fines & Prizes"])

@router.get("/fines")
def get_fines(u = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id)).all()

@router.post("/fines")
def issue_fine(data: IssueFineRequest, bg_tasks: BackgroundTasks, u = Depends(get_manager_user), db: Session = Depends(get_db)):
    user = get_or_404(db, User, data.user_id)
    fine = StandaloneFine(user_id=user.id, user_full_name=user.full_name or user.login, amount=data.amount, reason=data.reason, shift_id=data.shift_id)
    db.add(fine)
    add_notification(db, bg_tasks, user.id, "Вам выписан штраф", f"Сумма: {data.amount} руб. Причина: {data.reason}", "error")
    db.commit()
    return fine

@router.delete("/fines/{f_id}")
def delete_fine(f_id: int, bg_tasks: BackgroundTasks, u = Depends(get_manager_user), db: Session = Depends(get_db)):
    f = get_or_404(db, StandaloneFine, f_id)
    db.delete(f)
    db.commit()
    return {"status": "success"}