# ================================================================================
# FILE: app/routers/shifts.py
# ================================================================================

import os
import re
from datetime import datetime, timezone, timedelta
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
from app.schemas.shift import (
    ShiftOut, ShiftOpenRequest, ShiftCloseRequest, ManualShiftRequest,
    UpdateShiftRatesRequest, PvzShiftsResponse
)
from app.services.push import add_notification
from app.services.websocket import broadcast_pvz_shift_status, broadcast_data_update
from app.services.shift_tasks import get_rate_for_role, _format_history, _format_prize_history
from app.services.telegram import file_url

router = APIRouter(tags=["Shifts"])


def get_month_utc_bounds(month_str: str | None) -> tuple[datetime | None, datetime | None]:
    """
    Преобразует строку месяца ('YYYY-MM' или 'MM.YYYY') в границы UTC.
    Расширяет диапазон на 1 день в обе стороны для безопасного покрытия любых таймзон РФ (UTC+2...UTC+12).
    """
    if not month_str:
        return None, None
    m = month_str.strip()
    y, mon = None, None

    if "-" in m:
        parts = m.split("-")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            y, mon = int(parts[0]), int(parts[1])
    elif "." in m:
        parts = m.split(".")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            mon, y = int(parts[0]), int(parts[1])

    if not y or not mon or not (1 <= mon <= 12):
        return None, None

    start_dt = datetime(y, mon, 1, tzinfo=timezone.utc)
    if mon == 12:
        end_dt = datetime(y + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end_dt = datetime(y, mon + 1, 1, tzinfo=timezone.utc)

    # Буфер в 1 день нивелирует разницу таймзон при первичном отсеве в SQL
    return start_dt - timedelta(days=1), end_dt + timedelta(days=1)


@router.get("/shifts")
def get_unified_shifts(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    month: str | None = Query(None, description="Фильтр по месяцу: YYYY-MM или MM.YYYY"),
    limit: int = Query(500, ge=1, le=1000, description="Лимит записей на страницу"),
    offset: int = Query(0, ge=0, description="Смещение пагинации"),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")
    start_bound, end_bound = get_month_utc_bounds(month)

    # Локальная фильтрация для точного совпадения по дням с учетом часового пояса
    def matches_month(item_dict: dict, m: str | None) -> bool:
        if not m:
            return True
        m_clean = m.strip()

        start_iso = str(item_dict.get("start_time") or item_dict.get("created_at") or "")
        if start_iso.startswith(m_clean):
            return True

        date_str = str(item_dict.get("date") or "")
        if "-" in m_clean:
            parts = m_clean.split("-")
            if len(parts) >= 2:
                year, month_num = parts[0], parts[1].zfill(2)
                if f".{month_num}.{year}" in date_str:
                    return True
        elif "." in m_clean and date_str.endswith(m_clean):
            return True

        return False

    # -------------------------------------------------------------
    # 1. SCOPE = "my" (Смены текущего сотрудника)
    # -------------------------------------------------------------
    if scope == "my":
        # Таймзона только текущего пользователя (0 лишних запросов к users!)
        users_tz = {u.id: u.timezone or "Europe/Moscow"}

        shift_stmt = select(Shift).where(Shift.user_id == u.id)
        fine_stmt = select(StandaloneFine).where(StandaloneFine.user_id == u.id)
        prize_stmt = select(SeasonalPrize).where(SeasonalPrize.user_id == u.id)

        # Ограничение по датам на уровне SQL
        if start_bound and end_bound:
            shift_stmt = shift_stmt.where(Shift.start_time >= start_bound, Shift.start_time < end_bound)
            fine_stmt = fine_stmt.where(StandaloneFine.created_at >= start_bound, StandaloneFine.created_at < end_bound)
            prize_stmt = prize_stmt.where(SeasonalPrize.created_at >= start_bound, SeasonalPrize.created_at < end_bound)

        shifts = db.scalars(shift_stmt).all()
        fines = db.scalars(fine_stmt).all()
        prizes = db.scalars(prize_stmt).all()

        # Пакетная группировка штрафов для смен (решение N+1)
        fines_by_shift: dict[int, list] = {}
        for f in fines:
            if f.shift_id:
                fines_by_shift.setdefault(f.shift_id, []).append({
                    "id": f.id,
                    "amount": f.amount,
                    "reason": f.reason,
                    "created_at": f.created_at.isoformat() if f.created_at else None
                })

        items = []
        for s in shifts:
            # Передаем db=None, чтобы _format_history не выполнял вложенных SQL-запросов
            formatted = _format_history(s, True, None, users_tz)
            formatted["fines"] = fines_by_shift.get(s.id, [])

            total_h = 0.0
            if s.start_time:
                end_dt = ensure_utc(s.end_time) or now_utc()
                start_dt = ensure_utc(s.start_time)
                total_h = round((end_dt - start_dt).total_seconds() / 3600.0, 2)
            formatted["total_hours"] = total_h
            formatted["calculated_salary"] = s.income

            items.append((formatted, s.start_time or s.created_at))

        for f in fines:
            items.append((_format_history(f, False, None, users_tz), f.created_at))

        for p in prizes:
            items.append((_format_prize_history(p, None, users_tz), p.created_at))

        def key_fn_my(x):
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

        sorted_items = [x[0] for x in sorted(items, key=key_fn_my, reverse=reverse)]
        return [item for item in sorted_items if matches_month(item, month)]

    # -------------------------------------------------------------
    # 2. SCOPE = "managed" ИЛИ "all" (Смены руководителя / админа)
    # -------------------------------------------------------------
    stmt = select(Shift)

    if scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ запрещен")

        if u.role == "manager":
            managed_pvz_ids = db.scalars(
                select(PVZ.id).where(PVZ.manager_user_id == u.id, PVZ.is_active == True)
            ).all()

            uids_set = {u.id}
            if managed_pvz_ids:
                employee_uids = db.scalars(
                    select(User.id).where(
                        (User.assigned_pvz_ids.overlap(list(managed_pvz_ids))) |
                        (User.selected_pvz_id.in_(list(managed_pvz_ids)))
                    )
                ).all()
                uids_set.update(employee_uids)
                stmt = stmt.where(
                    (Shift.pvz_id.in_(list(managed_pvz_ids))) |
                    (Shift.user_id.in_(list(uids_set)))
                )
            else:
                stmt = stmt.where(Shift.user_id.in_(list(uids_set)))

    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ только для администраторов")

    # 2.1 Фильтрация по диапазону дат в SQL
    if start_bound and end_bound:
        stmt = stmt.where(Shift.start_time >= start_bound, Shift.start_time < end_bound)

    # 2.2 Сортировка на уровне SQL
    sort_col_map = {
        "id": Shift.id,
        "created_at": Shift.created_at,
        "start_time": Shift.start_time,
        "date": Shift.start_time,
        "end_time": Shift.end_time,
        "income": Shift.income,
        "calculated_salary": Shift.income,
        "box_count": Shift.box_count,
        "fine_amount": Shift.fine_amount,
        "pvz": Shift.pvz_name,
        "pvz_name": Shift.pvz_name,
        "user": Shift.user_full_name,
        "userName": Shift.user_full_name,
        "user_full_name": Shift.user_full_name,
    }
    col = sort_col_map.get(sort_by, Shift.start_time)
    stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())

    # 2.3 Пагинация в SQL
    stmt = stmt.limit(limit).offset(offset)
    shifts = db.scalars(stmt).all()

    if not shifts:
        return []

    # 2.4 Пакетная загрузка штрафов (1 запрос вместо N)
    shift_ids = [s.id for s in shifts]
    fines_by_shift = {}
    if shift_ids:
        fines_records = db.scalars(
            select(StandaloneFine).where(StandaloneFine.shift_id.in_(shift_ids))
        ).all()
        for f in fines_records:
            fines_by_shift.setdefault(f.shift_id, []).append({
                "id": f.id,
                "amount": f.amount,
                "reason": f.reason,
                "created_at": f.created_at.isoformat() if f.created_at else None
            })

    # 2.5 Выбираем таймзоны ТОЛЬКО для авторов смен текущей страницы
    user_ids = list({s.user_id for s in shifts})
    users_tz = dict(
        db.execute(select(User.id, User.timezone).where(User.id.in_(user_ids))).all()
    )

    # 2.6 Формирование ответа
    out = []
    for s in shifts:
        formatted = _format_history(s, True, None, users_tz)
        formatted["fines"] = fines_by_shift.get(s.id, [])

        total_h = 0.0
        if s.start_time:
            end_dt = ensure_utc(s.end_time) or now_utc()
            start_dt = ensure_utc(s.start_time)
            total_h = round((end_dt - start_dt).total_seconds() / 3600.0, 2)

        formatted["total_hours"] = total_h
        formatted["calculated_salary"] = s.income

        if matches_month(formatted, month):
            out.append(formatted)

    return out


# --- СМЕНЫ ПВЗ ---

@router.get("/shift/pvz/{pvz_id}", response_model=PvzShiftsResponse)
def get_pvz_shifts(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    shifts = db.scalars(
        select(Shift).where(Shift.pvz_id == pvz_id, Shift.status == "active")
    ).all()

    return {
        "main_employee": next((s for s in shifts if s.shift_role == "main_employee"), None),
        "additional_employee": next((s for s in shifts if s.shift_role == "additional_employee"), None)
    }


@router.post("/shift/open", response_model=ShiftOut)
def open_shift(
    data: ShiftOpenRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    p = get_or_404(db, PVZ, data.pvz_id, "ПВЗ не найден")
    if not p.is_active:
        raise HTTPException(400, "ПВЗ деактивирован")

    # Проверка прав доступа сотрудника к данному ПВЗ
    if u.role not in ("owner", "admin", "manager"):
        allowed_pvz_ids = set(u.assigned_pvz_ids or [])
        if u.selected_pvz_id and u.selected_pvz_expires_at:
            if now_utc() <= ensure_utc(u.selected_pvz_expires_at):
                allowed_pvz_ids.add(u.selected_pvz_id)
        if p.id not in allowed_pvz_ids:
            raise HTTPException(403, "У вас нет доступа к открытию смены на данном ПВЗ")

    if db.scalar(select(Shift.id).where(Shift.user_id == u.id, Shift.status == "active").limit(1)):
        raise HTTPException(400, "У вас уже есть активная смена")

    s = Shift(
        user_id=u.id,
        user_full_name=u.full_name or u.login,
        pvz_id=p.id,
        pvz_name=p.name,
        shift_role=data.shift_role,
        start_time=now_utc(),
        box_count=data.box_count if data.shift_role != "additional_employee" else 0  # 👈 сохранение приёмки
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
    """Штатное закрытие рабочей смены с фиксацией рейтинга и обновлением карточки ПВЗ."""
    s = get_or_404(db, Shift, data.shift_id, "Смена не найдена")
    if s.user_id != u.id or s.status in ("closed", "forced_closed", "auto_closed"):
        raise HTTPException(400, "Смена не найдена или уже закрыта")

    s.end_time = now_utc()
    s.status = "closed"

    start_dt = ensure_utc(s.start_time) or s.end_time
    hours = max(0.0, (s.end_time - start_dt).total_seconds() / 3600.0)
    rate = get_rate_for_role(db, s.shift_role, s.pvz_id)
    s.income = round(hours * rate, 2)

    # Сохраняем расходники, введенный рейтинг и сменщика
    if s.shift_role != "additional_employee":
        if data.rating is not None:
            clamped_rating = max(0.0, min(5.0, float(data.rating)))
            s.rating = clamped_rating
            if p := db.get(PVZ, s.pvz_id):
                p.rating = clamped_rating
                p.rating_updated_at = now_utc()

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
        broadcast_data_update("pvz_updated")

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
@router.post("/shifts/{shift_id}/force-close", response_model=ShiftOut)
def force_close_shift(
    shift_id: int,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Принудительное закрытие рабочей смены руководителем ПВЗ или администратором."""
    s = get_or_404(db, Shift, shift_id, "Смена не найдена")

    if s.status in ("closed", "forced_closed", "auto_closed"):
        raise HTTPException(400, "Смена уже завершена")

    if u.role == "manager":
        pvz = db.get(PVZ, s.pvz_id)
        if not pvz or pvz.manager_user_id != u.id:
            raise HTTPException(403, "Вы можете завершать смены только на своих управляемых ПВЗ")

    s.end_time = now_utc()
    s.status = "forced_closed"
    s.rating = 0.0

    start_dt = ensure_utc(s.start_time) or s.end_time
    hours = max(0.0, (s.end_time - start_dt).total_seconds() / 3600.0)
    pvz = db.get(PVZ, s.pvz_id)
    s.rating = pvz.rating if (pvz and pvz.rating is not None) else None
    rate = get_rate_for_role(db, s.shift_role, s.pvz_id)
    s.income = round(hours * rate, 2)

    # Пересчет статуса активности ПВЗ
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

    add_notification(
        db, bg_tasks, s.user_id,
        "Смена закрыта принудительно",
        f"Ваша смена на ПВЗ «{s.pvz_name}» была завершена руководителем. Начислено: {s.income:,.2f} ₽".replace(",", " "),
        "error"
    )

    saved = save_obj(db, s)
    broadcast_data_update("leaderboard_updated")
    broadcast_data_update("shifts_updated")
    return saved


@router.get("/shift/active")
@router.get("/shifts/active")
def get_active_shifts(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Возвращает список реально открытых смен."""
    stmt = select(Shift).where(Shift.status == "active")

    if u.role == "manager":
        managed_pvz_ids = db.scalars(
            select(PVZ.id).where(PVZ.manager_user_id == u.id, PVZ.is_active == True)
        ).all()
        if not managed_pvz_ids:
            return []
        stmt = stmt.where(Shift.pvz_id.in_(managed_pvz_ids))
    elif u.role not in ("owner", "admin"):
        stmt = stmt.where(Shift.user_id == u.id)

    return db.scalars(stmt.order_by(Shift.start_time.desc())).all()


@router.get("/shift/active/{pvz_id}")
def get_active_shift_for_pvz(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    s = db.scalar(
        select(Shift)
        .where(Shift.pvz_id == pvz_id, Shift.user_id == u.id, Shift.status == "active")
        .order_by(Shift.start_time.desc())
    )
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
            COALESCE(SUM(CASE WHEN s.status IN ('closed', 'forced_closed', 'auto_closed') THEN 1 ELSE 0 END), 0) as total_count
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
    user, pvz = get_or_404(db, User, data.user_id, "Сотрудник не найден"), get_or_404(db, PVZ, data.pvz_id, "ПВЗ не найден")
    if u.role == "manager" and pvz.manager_user_id != u.id:
        raise HTTPException(403, "У вас нет прав на данный ПВЗ")

    s = Shift(
        user_id=user.id,
        user_full_name=user.full_name or user.login,
        pvz_id=pvz.id,
        pvz_name=pvz.name,
        shift_role=data.shift_role,
        start_time=ensure_utc(data.start_time),
        end_time=ensure_utc(data.end_time),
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
@router.delete("/shift/{s_id}")
def unified_delete_shift(
    s_id: str,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Универсальное и безопасное удаление смены без ошибок валидации ID."""
    clean_id = re.sub(r"\D", "", str(s_id))
    if not clean_id:
        raise HTTPException(status_code=400, detail="Некорректный идентификатор смены")
    shift_id = int(clean_id)

    s = get_or_404(db, Shift, shift_id, "Смена не найдена")

    # Проверка прав доступа для руководителя
    if u.role == "manager" and s.user_id != u.id:
        managed_pvz_ids = set(db.scalars(
            select(PVZ.id).where(PVZ.manager_user_id == u.id)
        ).all())

        if s.pvz_id not in managed_pvz_ids:
            target_user = db.get(User, s.user_id)
            target_pvz_ids = set(target_user.assigned_pvz_ids or []) if target_user else set()
            if not target_pvz_ids.intersection(managed_pvz_ids):
                raise HTTPException(status_code=403, detail="Вы можете удалять смены только своих сотрудников")

    # 1. Отвязываем штрафы и файлы перед удалением
    db.execute(
        text("UPDATE standalone_fines SET shift_id = NULL WHERE shift_id = :shift_id"),
        {"shift_id": s.id}
    )
    db.execute(
        text("UPDATE stored_files SET shift_id = NULL WHERE shift_id = :shift_id"),
        {"shift_id": s.id}
    )

    # 2. Если смена была активной, пересчитываем статус работы ПВЗ
    pvz_id = s.pvz_id
    if s.status == "active":
        other_active = db.scalar(
            select(Shift.id).where(
                Shift.pvz_id == pvz_id,
                Shift.status == "active",
                Shift.id != s.id
            ).limit(1)
        )
        if pvz_obj := db.get(PVZ, pvz_id):
            pvz_obj.has_active_shift = bool(other_active)
            broadcast_pvz_shift_status(pvz_id, pvz_obj.has_active_shift)

    # 3. Отправляем уведомление сотруднику
    add_notification(
        db, bg_tasks, s.user_id,
        "Смена удалена",
        f"Смена на ПВЗ «{s.pvz_name}» удалена.",
        "error"
    )

    # 4. Удаляем смену
    db.delete(s)
    db.commit()

    # 5. Оповещаем клиентов по WebSocket
    broadcast_data_update("shifts_updated")
    broadcast_data_update("pvz_updated")
    broadcast_data_update("leaderboard_updated")

    return {"success": True, "deleted_id": shift_id}


# --- СТАВКИ СМЕН ---

@router.get("/shift/rates")
def get_shift_rates(db: Session = Depends(get_db)):
    return {
        "main_employee": get_rate_for_role(db, "main_employee"),
        "additional_employee": get_rate_for_role(db, "additional_employee")
    }


@router.put("/admin/shift-rates")
def update_shift_rates(
    data: UpdateShiftRatesRequest,
    db: Session = Depends(get_db),
    adm: str = Depends(get_current_admin)
):
    for role, rate in [("main_employee", data.main_employee), ("additional_employee", data.additional_employee)]:
        rate_obj = db.scalar(select(ShiftRate).where(ShiftRate.role == role))
        if rate_obj:
            rate_obj.rate = rate
        else:
            db.add(ShiftRate(role=role, rate=rate))
    db.commit()
    return {
        "status": "success",
        "main_employee": data.main_employee,
        "additional_employee": data.additional_employee
    }