# ================================================================================
# FILE: app/routers/fines_prizes.py
# ================================================================================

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


def _check_manager_access_to_user(db: Session, manager: User, target_user_id: int):
    """Проверяет, имеет ли руководитель право управлять сотрудником."""
    if manager.role in ("owner", "admin"):
        return
    if manager.id == target_user_id:
        return

    managed_pvz_ids = db.scalars(
        select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == manager.id)
    ).all()
    if not managed_pvz_ids:
        raise HTTPException(status_code=403, detail="У вас нет активных управляемых ПВЗ")

    target_user = db.get(User, target_user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")

    user_pvz_ids = set(target_user.assigned_pvz_ids or [])
    if target_user.selected_pvz_id:
        user_pvz_ids.add(target_user.selected_pvz_id)

    if not user_pvz_ids.intersection(set(managed_pvz_ids)):
        raise HTTPException(
            status_code=403,
            detail="Вы можете управлять начислениями только сотрудников своих ПВЗ"
        )


# --- ШТРАФЫ ---

@router.get("/fines")
def get_unified_fines(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    month: str | None = Query(None),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    # 👇 ВОТ ЗДЕСЬ:
    users_tz = dict(db.execute(select(User.id, User.timezone)).all())

    if scope == "my":
        standalone_fines = db.scalars(
            select(StandaloneFine).where(StandaloneFine.user_id == u.id)
        ).all()
        shift_fines = db.scalars(
            select(Shift).where(Shift.user_id == u.id, Shift.fine_amount > 0)
        ).all()
        out = (
            [_format_history(f, False, db, users_tz) for f in standalone_fines] +
            [_format_history(s, True, db, users_tz) for s in shift_fines if not any(sf.shift_id == s.id for sf in standalone_fines)]
        )

    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ запрещен")

        if u.role in ("owner", "admin"):
            sf_query = select(Shift).where(Shift.fine_amount > 0)
            st_query = select(StandaloneFine)
        else:
            ids = db.scalars(
                select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)
            ).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(
                    select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))
                ).all()
                uids_set.update(uids)
            uids_list = list(uids_set)
            sf_query = select(Shift).where(Shift.fine_amount > 0, Shift.user_id.in_(uids_list))
            st_query = select(StandaloneFine).where(StandaloneFine.user_id.in_(uids_list))

        standalone_fines = db.scalars(st_query).all()
        associated_shift_ids = {f.shift_id for f in standalone_fines if f.shift_id is not None}
        if associated_shift_ids:
            sf_query = sf_query.where(~Shift.id.in_(list(associated_shift_ids)))
        shifts_with_fines = db.scalars(sf_query).all()
        out = (
            [_format_history(f, False, db, users_tz) for f in standalone_fines] +
            [_format_history(s, True, db, users_tz) for s in shifts_with_fines]
        )

    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ только для администраторов")

        standalone_fines = db.scalars(select(StandaloneFine)).all()
        associated_shift_ids = {f.shift_id for f in standalone_fines if f.shift_id is not None}
        legacy_shifts_query = select(Shift).where(Shift.fine_amount > 0)
        if associated_shift_ids:
            legacy_shifts_query = legacy_shifts_query.where(~Shift.id.in_(list(associated_shift_ids)))
        legacy_shifts = db.scalars(legacy_shifts_query).all()
        out = (
            [_format_history(f, False, db, users_tz) for f in standalone_fines] +
            [_format_history(s, True, db, users_tz) for s in legacy_shifts]
        )

    if month:
        m_clean = month.strip()
        parts = m_clean.split("-") if "-" in m_clean else []
        month_suffix = f".{parts[1].zfill(2)}.{parts[0]}" if len(parts) >= 2 else None

        out = [
            x for x in out
            if str(x.get("start_time") or x.get("created_at") or "").startswith(m_clean)
            or (month_suffix and month_suffix in str(x.get("date") or ""))
            or (x.get("date") and str(x.get("date")).endswith(m_clean))
        ]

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
def issue_fine(
    data: IssueFineRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Выписка штрафа с синхронизацией со сменой и уведомлением."""
    _check_manager_access_to_user(db, u, data.user_id)
    user = get_or_404(db, User, data.user_id, "Сотрудник не найден")

    fine = StandaloneFine(
        user_id=user.id,
        user_full_name=user.full_name or user.login,
        amount=data.amount,
        reason=data.reason.strip(),
        shift_id=data.shift_id
    )
    db.add(fine)

    # Если штраф привязан к конкретной смене — обновляем показатели смены
    if data.shift_id:
        shift = db.get(Shift, data.shift_id)
        if shift:
            shift.fine_amount = (shift.fine_amount or 0) + data.amount
            if not shift.fine_reason:
                shift.fine_reason = data.reason.strip()

    add_notification(
        db, bg_tasks, user.id,
        "Вам выписан штраф",
        f"Сумма: {data.amount:,.2f} ₽. Причина: {data.reason.strip()}".replace(",", " "),
        "error"
    )

    db.commit()
    db.refresh(fine)

    broadcast_data_update("fines_updated")
    broadcast_data_update("shifts_updated")

    return _format_history(fine, False, db)


@router.delete("/fines/{f_id}")
def delete_fine(
    f_id: int,
    is_standalone: bool | None = Query(None),
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Универсальная отмена и удаление штрафа без коллизий ID."""
    
    # 1. Если фронтенд явно запросил удаление отдельного штрафа (StandaloneFine)
    if is_standalone is True:
        fine_obj = db.get(StandaloneFine, f_id)
        if not fine_obj:
            raise HTTPException(status_code=404, detail="Штраф не найден")
        _check_manager_access_to_user(db, u, fine_obj.user_id)
        
        # Если штраф был привязан к смене, уменьшаем удержание в самой смене
        if fine_obj.shift_id:
            shift = db.get(Shift, fine_obj.shift_id)
            if shift:
                shift.fine_amount = max(0, (shift.fine_amount or 0) - fine_obj.amount)
                if shift.fine_amount == 0:
                    shift.fine_reason = ""
        db.delete(fine_obj)

    # 2. Если фронтенд явно запросил сброс штрафа старой смены (Shift)
    elif is_standalone is False:
        shift_obj = db.get(Shift, f_id)
        if not shift_obj or not shift_obj.fine_amount:
            raise HTTPException(status_code=404, detail="Смена с активным штрафом не найдена")
        _check_manager_access_to_user(db, u, shift_obj.user_id)
        
        shift_obj.fine_amount = 0
        shift_obj.fine_reason = ""

    # 3. Fallback: если фронтенд вызвал DELETE /fines/{id} без query-параметра
    else:
        fine_obj = db.get(StandaloneFine, f_id)
        if fine_obj:
            _check_manager_access_to_user(db, u, fine_obj.user_id)
            if fine_obj.shift_id:
                shift = db.get(Shift, fine_obj.shift_id)
                if shift:
                    shift.fine_amount = max(0, (shift.fine_amount or 0) - fine_obj.amount)
                    if shift.fine_amount == 0:
                        shift.fine_reason = ""
            db.delete(fine_obj)
        else:
            shift_obj = db.get(Shift, f_id)
            if shift_obj and shift_obj.fine_amount:
                _check_manager_access_to_user(db, u, shift_obj.user_id)
                shift_obj.fine_amount = 0
                shift_obj.fine_reason = ""
            else:
                raise HTTPException(status_code=404, detail="Штраф не найден")

    db.commit()

    broadcast_data_update("fines_updated")
    broadcast_data_update("shifts_updated")

    return {"status": "success"}


# --- ПРЕМИИ ---

@router.get("/prizes")
def get_unified_prizes(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    month: str | None = Query(None),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Получение единого списка премий."""
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    users_tz = dict(db.execute(select(User.id, User.timezone)).all())

    if scope == "my":
        prizes = db.scalars(
            select(SeasonalPrize).where(SeasonalPrize.user_id == u.id)
        ).all()
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ запрещен")

        if u.role in ("owner", "admin"):
            prizes = db.scalars(select(SeasonalPrize)).all()
        else:
            ids = db.scalars(
                select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)
            ).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(
                    select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))
                ).all()
                uids_set.update(uids)
            prizes = db.scalars(
                select(SeasonalPrize).where(SeasonalPrize.user_id.in_(list(uids_set)))
            ).all()
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ только для администраторов")
        prizes = db.scalars(select(SeasonalPrize)).all()

    out = [_format_prize_history(p, db, users_tz) for p in prizes]

    if month:
        m_clean = month.strip()
        parts = m_clean.split("-") if "-" in m_clean else []
        month_suffix = f".{parts[1].zfill(2)}.{parts[0]}" if len(parts) >= 2 else None

        out = [
            x for x in out
            if str(x.get("start_time") or x.get("created_at") or "").startswith(m_clean)
            or (month_suffix and month_suffix in str(x.get("date") or ""))
            or (x.get("date") and str(x.get("date")).endswith(m_clean))
        ]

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
def issue_prize(
    data: IssuePrizeRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Выплата премии сотруднику с уведомлением."""
    _check_manager_access_to_user(db, u, data.user_id)
    user = get_or_404(db, User, data.user_id, "Сотрудник не найден")

    prize = SeasonalPrize(
        user_id=user.id,
        user_full_name=user.full_name or user.login,
        season=data.season or "Премия",
        rank=data.rank or 0,
        amount=data.amount,
        congratulations=data.congratulations.strip()
    )
    db.add(prize)

    add_notification(
        db, bg_tasks, user.id,
        "🏆 Выплачена премия!",
        f"Вам начислена премия {data.amount:,.2f} ₽. Причина: {data.congratulations.strip()}".replace(",", " "),
        "success"
    )

    db.commit()
    db.refresh(prize)

    broadcast_data_update("prizes_updated")
    broadcast_data_update("leaderboard_updated")

    return _format_prize_history(prize, db)


@router.delete("/prizes/{prize_id}")
def delete_prize(
    prize_id: int,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Аннулирование выданной премии."""
    prize = get_or_404(db, SeasonalPrize, prize_id, "Премия не найдена")
    _check_manager_access_to_user(db, u, prize.user_id)

    db.delete(prize)
    db.commit()

    broadcast_data_update("prizes_updated")
    broadcast_data_update("leaderboard_updated")

    return {"status": "success"}


@router.post("/manager/award-prize")
def award_seasonal_prize(
    data: AwardSeasonalPrizeRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Награждение победителя сезонного лидерборда."""
    _check_manager_access_to_user(db, u, data.user_id)
    target_user = get_or_404(db, User, data.user_id, "Сотрудник не найден")

    existing = db.scalar(
        select(SeasonalPrize).where(
            SeasonalPrize.season == data.season,
            SeasonalPrize.rank == data.rank
        )
    )
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"Премия за {data.rank}-е место в сезоне {data.season} уже была выплачена"
        )

    prize = SeasonalPrize(
        user_id=target_user.id,
        user_full_name=target_user.full_name or target_user.login,
        season=data.season,
        rank=data.rank,
        amount=data.amount,
        congratulations=data.congratulations.strip()
    )
    db.add(prize)

    add_notification(
        db, bg_tasks, target_user.id,
        "🏆 Получена сезонная премия!",
        f"Размер премии: {data.amount:,.2f} ₽. {data.congratulations.strip()}".replace(",", " "),
        "success"
    )

    db.commit()
    db.refresh(prize)

    broadcast_data_update("prizes_updated")
    broadcast_data_update("leaderboard_updated")

    return {"status": "success", "prize_id": prize.id}