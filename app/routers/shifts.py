# ================================================================================
# FILE: app/routers/shifts.py
# ================================================================================

import os
from datetime import datetime, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user, get_current_admin, now_utc, ensure_utc
from app.models.shift import Shift, ShiftRate
from app.models.pvz import PVZ
from app.models.user import User
from app.models.common import StandaloneFine, SeasonalPrize
from app.schemas.shift import ShiftOut, ShiftOpenRequest, ShiftCloseRequest, ManualShiftRequest, UpdateShiftRatesRequest
from app.services.push import add_notification
from app.services.websocket import broadcast_pvz_shift_status, broadcast_data_update
from app.services.shift_tasks import get_rate_for_role, _format_history, _format_prize_history
from app.services.telegram import file_url

router = APIRouter(tags=["Shifts"])

@router.get("/shifts")
def get_unified_shifts(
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

    if scope == "my":
        shifts = db.scalars(select(Shift).where(Shift.user_id == u.id)).all()
        fines = db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id)).all()
        prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.user_id == u.id)).all()
        
        items = []
        for s in shifts:
            items.append((_format_history(s, True, db), s.start_time))
        for f in fines:
            items.append((_format_history(f, False, db), f.created_at))
        for p in prizes:
            items.append((_format_prize_history(p, db), p.created_at))
            
        def key_fn(x):
            dct, dt = x
            if sort_by in ("income", "calculated_salary"):
                return float(dct.get("income", 0) or dct.get("amount", 0) or 0)
            elif sort_by in ("fine_amount", "amount"):
                return float(dct.get("fine_amount", 0) or dct.get("amount", 0) or 0)
            elif sort_by in ("pvz", "pvz_name"):
                return str(dct.get("pvz", "") or "")
            elif sort_by in ("user", "userName", "user_full_name"):
                return str(dct.get("userName", "") or "")
            return dt or datetime.min.replace(tzinfo=timezone.utc)
            
        res = [x[0] for x in sorted(items, key=key_fn, reverse=reverse)]
        if month:
            res = [x for x in res if str(x.get("start_time") or x.get("created_at") or "").startswith(month) or str(x.get("date") or "").endswith(month)]
        return res

    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        stmt = select(Shift)
        if u.role == "manager":
            ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))).all()
                uids_set.update(uids)
            stmt = stmt.where(Shift.user_id.in_(list(uids_set)))
            
        sort_col_map = {
            "id": Shift.id,
            "created_at": Shift.created_at,
            "start_time": Shift.start_time,
            "date": Shift.start_time,
            "end_time": Shift.end_time,
            "income": Shift.income,
            "box_count": Shift.box_count,
            "fine_amount": Shift.fine_amount,
            "pvz": Shift.pvz_name,
            "pvz_name": Shift.pvz_name,
            "user": Shift.user_full_name,
            "userName": Shift.user_full_name,
            "user_full_name": Shift.user_full_name,
        }
        col = sort_col_map.get(sort_by, Shift.id)
        stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
        shifts = db.scalars(stmt).all()
        
        out = []
        for s in shifts:
            formatted = _format_history(s, True, db)
            if month:
                s_date = str(formatted.get("start_time") or formatted.get("created_at") or "")
                if not s_date.startswith(month):
                    continue
            out.append(formatted)
        return out

    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")
        shifts = db.scalars(select(Shift)).all()
        
        out = []
        for s in shifts:
            formatted = _format_history(s, True, db)
            if month:
                s_date = str(formatted.get("start_time") or formatted.get("created_at") or "")
                if not s_date.startswith(month):
                    continue
            out.append({
                **formatted,
                "total_hours": round(((ensure_utc(s.end_time) or now_utc()) - ensure_utc(s.start_time)).total_seconds()/3600, 2) if s.start_time else 0,
                "calculated_salary": s.income
            })
            
        def key_fn(x):
            if sort_by in ("income", "calculated_salary"):
                return float(x.get("income", 0) or x.get("amount", 0) or 0)
            elif sort_by in ("fine_amount", "amount"):
                return float(x.get("fine_amount", 0) or x.get("amount", 0) or 0)
            elif sort_by in ("pvz", "pvz_name"):
                return str(x.get("pvz", "") or "")
            elif sort_by in ("user", "userName", "user_full_name"):
                return str(x.get("userName", "") or "")
            return x.get("created_at") or ""
            
        return sorted(out, key=key_fn, reverse=reverse)

# --- СМЕНЫ ПВЗ ---

@router.get("/shift/pvz/{pvz_id}")
def get_pvz_shifts(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shifts = db.scalars(select(Shift).where(Shift.pvz_id == pvz_id, Shift.status == "active")).all()
    return {
        "main_employee": next((s for s in shifts if s.shift_role == "main_employee"), None), 
        "additional_employee": next((s for s in shifts if s.shift_role == "additional_employee"), None)
    }

@router.post("/shift/open", response_model=ShiftOut)
def open_shift(data: ShiftOpenRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, data.pvz_id)
    if db.scalar(select(Shift).where(Shift.user_id == u.id, Shift.status == "active")):
        raise HTTPException(400, "У вас уже есть активная смена")
    s = Shift(
        user_id=u.id,
        user_full_name=u.full_name or u.login,
        pvz_id=p.id,
        pvz_name=p.name,
        shift_role=data.shift_role,
        start_time=now_utc(),
        box_count=data.box_count if data.shift_role != "additional_employee" else 0
    )
    p.has_active_shift = True
    saved = save_obj(db, s)
    broadcast_pvz_shift_status(p.id, True)
    broadcast_data_update("leaderboard_updated")
    broadcast_data_update("shifts_updated")
    return saved

@router.post("/shift/close", response_model=ShiftOut)
def close_shift(
    data: ShiftCloseRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Штатное закрытие рабочей смены с сохранением всех метрик и расходников."""
    s = get_or_404(db, Shift, data.shift_id)
    if s.user_id != u.id or s.status == "closed":
        raise HTTPException(403, "Смена не найдена или уже закрыта")

    s.end_time = now_utc()
    s.status = "closed"

    # Расчет отработанных часов и дохода
    hours = max(0.0, (s.end_time - s.start_time).total_seconds() / 3600.0)
    rate = get_rate_for_role(db, s.shift_role)
    s.income = round(hours * rate, 2)

    # Сохраняем расходники, рейтинг и сменщика (для основного сотрудника)
    if s.shift_role != "additional_employee":
        s.rating = data.rating
        s.pkg_mailka = max(0, int(data.pkg_mailka or 0))
        s.pkg_medium = max(0, int(data.pkg_medium or 0))
        s.pkg_large = max(0, int(data.pkg_large or 0))
        s.tape = max(0, int(data.tape or 0))
        s.re_16_25 = max(0, int(data.re_16_25 or 0))
        s.re_25_40 = max(0, int(data.re_25_40 or 0))
        s.re_30_40 = max(0, int(data.re_30_40 or 0))
        s.re_50_60 = max(0, int(data.re_50_60 or 0))
        s.re_70_80 = max(0, int(data.re_70_80 or 0))
        s.next_staff_name = data.next_staff_name.strip() if data.next_staff_name else None
        s.next_staff_phone = data.next_staff_phone.strip() if data.next_staff_phone else None

    saved = save_obj(db, s)
    
    # Обновление статуса активности ПВЗ
    if p := db.get(PVZ, s.pvz_id):
        other_active_exists = db.scalar(
            select(Shift.id).where(
                Shift.pvz_id == p.id,
                Shift.status == "active",
                Shift.id != s.id
            ).limit(1)
        )
        p.has_active_shift = bool(other_active_exists)
        broadcast_pvz_shift_status(p.id, p.has_active_shift)
        
    # Уведомление сотрудника о завершении смены
    add_notification(
        db, bg_tasks, s.user_id,
        "Смена закрыта",
        f"Ваша смена на ПВЗ «{s.pvz_name}» успешно закрыта. Начислено: {s.income:,.2f} ₽".replace(",", " "),
        "success"
    )

    broadcast_data_update("leaderboard_updated")
    broadcast_data_update("shifts_updated")
    return saved

@router.post("/shift/force-close/{shift_id}", response_model=ShiftOut)
def force_close_shift(shift_id: int, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    s = get_or_404(db, Shift, shift_id)
    if s.status == "closed":
        raise HTTPException(400, "Смена закрыта")
    s.end_time = now_utc()
    s.status, s.rating = "forced_closed", 0.0
    hours = max(0.0, (s.end_time - s.start_time).total_seconds() / 3600.0)
    s.income = round(hours * get_rate_for_role(db, s.shift_role), 2)
    
    if p := db.get(PVZ, s.pvz_id):
        other_active_exists = db.scalar(select(Shift.id).where(Shift.pvz_id == p.id, Shift.status == "active", Shift.id != s.id).limit(1))
        p.has_active_shift = bool(other_active_exists)
        broadcast_pvz_shift_status(p.id, p.has_active_shift)
        
    add_notification(db, bg_tasks, s.user_id, "Смена закрыта принудительно", f"Ваша смена на ПВЗ «{s.pvz_name}» была закрыта.", "error")
    saved = save_obj(db, s)
    broadcast_data_update("leaderboard_updated")
    broadcast_data_update("shifts_updated")
    return saved

@router.get("/shift/active")
def get_active_shifts(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Shift).where(Shift.status == "active").order_by(Shift.start_time.desc())).all()

@router.get("/shift/active/{pvz_id}")
def get_active_shift_for_pvz(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    s = db.scalar(select(Shift).where(Shift.pvz_id == pvz_id, Shift.user_id == u.id, Shift.status == "active").order_by(Shift.start_time.desc()))
    return {"active": bool(s), "shift": s}

# --- ЛИДЕРБОРД / ТОП СОТРУДНИКОВ ---

@router.get("/shift/leaderboard")
def get_leaderboard(
    year: int | None = None,
    quarter: int | None = None,
    role: Literal["main_employee", "additional_employee"] = "main_employee",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    now = datetime.now(timezone.utc)
    cur_year = year or now.year
    cur_quarter = quarter or ((now.month - 1) // 3 + 1)

    start_date = datetime(cur_year, (cur_quarter - 1) * 3 + 1, 1, tzinfo=timezone.utc)
    if cur_quarter == 4:
        end_date = datetime(cur_year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end_date = datetime(cur_year, cur_quarter * 3 + 1, 1, tzinfo=timezone.utc)

    season_key = f"{cur_year}-Q{cur_quarter}-{role}"

    query = text("""
        SELECT 
            u.id, 
            u.full_name, 
            u.login, 
            u.avatar_path,
            (u.avatar_data IS NOT NULL) as has_avatar,
            u.avatar_updated_at,
            COALESCE(SUM(CASE WHEN s.status IN ('closed', 'forced_closed') THEN 1 ELSE 0 END), 0) as total_count
        FROM users u
        LEFT JOIN shifts s ON u.id = s.user_id AND s.shift_role = :role AND s.start_time >= :start_date AND s.start_time < :end_date
        WHERE u.is_active = true
        GROUP BY u.id
        ORDER BY total_count DESC, u.id ASC
    """)
    result = db.execute(query, {"role": role, "start_date": start_date, "end_date": end_date}).fetchall()
    
    backend_base = os.getenv("BACKEND_URL", "https://api.mrnikel.ru").rstrip("/")
    leaderboard_list = []

    for idx, row in enumerate(result):
        avatar_url = None
        if getattr(row, "has_avatar", False):
            v_param = int(row.avatar_updated_at.timestamp()) if row.avatar_updated_at else row.id
            avatar_url = f"{backend_base}/users/{row.id}/avatar?v={v_param}"
        elif row.avatar_path:
            avatar_url = file_url(row.avatar_path)

        leaderboard_list.append({
            "id": row.id,
            "full_name": row.full_name or row.login,
            "login": row.login,
            "avatar_url": avatar_url,
            "total_count": int(row.total_count),
            "rank": idx + 1
        })
    
    my_entry = next((item for item in leaderboard_list if item["id"] == u.id), None)

    prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.season == season_key)).all()
    prizes_map = {p.rank: {"amount": p.amount, "congratulations": p.congratulations, "user_id": p.user_id} for p in prizes}

    return {"leaderboard": leaderboard_list, "me": my_entry, "prizes": prizes_map}

# --- РУЧНЫЕ СМЕНЫ И УДАЛЕНИЕ ---

@router.post("/shifts/manual", response_model=ShiftOut)
def unified_manual_shift(
    data: ManualShiftRequest, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_manager_user), 
    db: Session = Depends(get_db)
):
    user, pvz = get_or_404(db, User, data.user_id), get_or_404(db, PVZ, data.pvz_id)
    if u.role == "manager" and pvz.manager_user_id != u.id:
        raise HTTPException(403, "Не ваш ПВЗ")
    
    s = Shift(
        user_id=user.id, 
        user_full_name=user.full_name or user.login, 
        pvz_id=pvz.id, 
        pvz_name=pvz.name, 
        shift_role=data.shift_role, 
        start_time=data.start_time, 
        end_time=data.end_time, 
        status="closed", 
        income=data.income, 
        box_count=0, 
        is_manual=True
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    
    add_notification(
        db, bg_tasks, user.id, "Добавлена ручная смена",
        f"Вам была добавлена смена на ПВЗ «{pvz.name}». Начислено: {data.income} руб.",
        "success"
    )
    broadcast_data_update("leaderboard_updated")
    broadcast_data_update("shifts_updated")
    return s

@router.delete("/shifts/{s_id}")
def unified_delete_shift(
    s_id: int, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_manager_user), 
    db: Session = Depends(get_db)
):
    s = get_or_404(db, Shift, s_id)
    if u.role == "manager":
        pvz = db.get(PVZ, s.pvz_id)
        if not pvz or pvz.manager_user_id != u.id:
            raise HTTPException(403, "Вы можете удалять смены только своих сотрудников")
    add_notification(db, bg_tasks, s.user_id, "Смена удалена", f"Смена на ПВЗ «{s.pvz_name}» удалена.", "error")
    db.delete(s)
    db.commit()
    broadcast_data_update("leaderboard_updated")
    broadcast_data_update("shifts_updated")
    return {"success": True}

# --- СТАВКИ СМЕН ---

@router.get("/shift/rates")
def get_shift_rates(db: Session = Depends(get_db)):
    return {
        "main_employee": get_rate_for_role(db, "main_employee"),
        "additional_employee": get_rate_for_role(db, "additional_employee")
    }

@router.put("/admin/shift-rates")
def update_shift_rates(data: UpdateShiftRatesRequest, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)):
    for role, rate in [("main_employee", data.main_employee), ("additional_employee", data.additional_employee)]:
        rate_obj = db.scalar(select(ShiftRate).where(ShiftRate.role == role))
        if rate_obj:
            rate_obj.rate = rate
        else:
            db.add(ShiftRate(role=role, rate=rate))
    db.commit()
    return {"status": "success", "main_employee": data.main_employee, "additional_employee": data.additional_employee}