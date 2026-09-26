# ================================================================================
# FILE: app/services/shift_tasks.py
# ================================================================================

import asyncio
import re
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func, update
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.core.config import SHIFT_KEYS
from app.models.user import User  # 👈 Добавлен недостающий импорт
from app.models.pvz import PVZ
from app.models.shift import Shift, ShiftRate
from app.models.common import StandaloneFine, SeasonalPrize
from app.schemas.shift import ShiftStats
from app.services.push import add_notification
from app.services.websocket import broadcast_pvz_shift_status, broadcast_data_update

def get_tz_offset_hours(tz_name: str | None) -> int:
    if not tz_name:
        return 3
    tz_lower = tz_name.lower()
    if "moscow" in tz_lower or "msk" in tz_lower: return 3
    if "samara" in tz_lower: return 4
    if "yekaterinburg" in tz_lower: return 5
    if "omsk" in tz_lower: return 6
    if "krasnoyarsk" in tz_lower or "novosibirsk" in tz_lower: return 7
    if "irkutsk" in tz_lower: return 8
    if "yakutsk" in tz_lower: return 9
    if "vladivostok" in tz_lower: return 10
    if "magadan" in tz_lower: return 11
    if "kamchatka" in tz_lower or "anadyr" in tz_lower: return 12
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.now(ZoneInfo(tz_name))
        return int(dt.utcoffset().total_seconds() / 3600)
    except Exception:
        return 3


def get_safe_tz(tz_name: str | None) -> timezone:
    return timezone(timedelta(hours=get_tz_offset_hours(tz_name)))


def format_season_text_ru(season_key: str) -> str:
    if not season_key:
        return ""
    parts = season_key.split("-")
    if len(parts) < 2:
        return season_key
    year, q_key = parts[0], parts[1]
    quarters_map = {"Q1": "I Квартал", "Q2": "II Квартал", "Q3": "III Квартал", "Q4": "IV Квартал"}
    q_name = quarters_map.get(q_key, q_key)
    
    role_name = ""
    if len(parts) >= 3:
        role = parts[2]
        if role == "main_employee": role_name = "Основной сотрудник"
        elif role == "additional_employee": role_name = "Дополнительный сотрудник"
            
    return f"{q_name} {year} ({role_name})" if role_name else f"{q_name} {year}"


def is_valid_timezone_name(tz_name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz_name)
        return True
    except Exception:
        pattern = re.compile(r"^[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+)+$")
        return bool(pattern.match(tz_name))


def localize_datetime(dt: datetime | None, tz_name: str | None) -> datetime | None:
    if not dt: return None
    if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_safe_tz(tz_name))


def get_rate_for_role(db: Session, role: str | None, pvz_id: int | None = None) -> int:
    role = role or "main_employee"
    
    # 1. Проверяем индивидуальную ставку конкретного ПВЗ
    if pvz_id:
        pvz = db.get(PVZ, pvz_id)
        if pvz:
            if role == "additional_employee" and pvz.additional_rate > 0:
                return pvz.additional_rate
            elif role != "additional_employee" and pvz.main_rate > 0:
                return pvz.main_rate

    # 2. Резервный fallback на общие настройки shift_rates
    rate_obj = db.scalar(select(ShiftRate).where(ShiftRate.role == role))
    return rate_obj.rate if rate_obj else 0


def shift_stats(obj) -> dict:
    return {k: getattr(obj, k, 0) for k in SHIFT_KEYS}


def _format_prize_history(p: SeasonalPrize, db: Session | None = None, users_tz: dict[int, str] | None = None) -> dict:
    tz_name = "Europe/Moscow"
    uid = getattr(p, "user_id", None)
    if users_tz is not None and uid in users_tz:
        tz_name = users_tz[uid] or "Europe/Moscow"
    elif db and uid:
        user_obj = db.get(User, uid)
        if user_obj and user_obj.timezone:
            tz_name = user_obj.timezone

    local_created = localize_datetime(p.created_at, tz_name) if p.created_at else None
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
        "date": local_created.strftime("%d.%m.%Y") if local_created else "",
        "start": local_created.strftime("%H:%M") if local_created else "",
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "sortDate": p.created_at.isoformat() if p.created_at else None,
        "status": "closed",
        "pvz": "Сезонная премия" if is_seasonal else "Премия"
    }


def _format_history(item: Shift | StandaloneFine, is_shift: bool, db: Session | None = None, users_cache: dict | None = None) -> dict:
    start_time_raw = item.start_time if is_shift else item.created_at
    end_time_raw = getattr(item, "end_time", None)

    # Автоопределение часового пояса пользователя
    tz_name = "Europe/Moscow"
    uid = getattr(item, "user_id", None)
    if users_cache is not None and uid in users_cache:
        tz_name = users_cache[uid] or "Europe/Moscow"
    elif db and uid:
        user_obj = db.get(User, uid)
        if user_obj and user_obj.timezone:
            tz_name = user_obj.timezone

    local_start = localize_datetime(start_time_raw, tz_name) if start_time_raw else None
    local_end = localize_datetime(end_time_raw, tz_name) if end_time_raw else None
    
    def format_iso(dt: datetime | None) -> str | None:
        if not dt:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()

    shift_date_str = None
    shift_pvz_name = None
    shift_start_time_iso = None
    shift_fines_list = []
    
    if not is_shift and db and getattr(item, "shift_id", None):
        shift = db.get(Shift, item.shift_id)
        if shift:
            shift_start_time_iso = format_iso(shift.start_time)
            s_local = localize_datetime(shift.start_time, tz_name)
            shift_date_str = s_local.strftime("%d.%m.%Y") if s_local else None
            shift_pvz_name = shift.pvz_name
    elif is_shift and db:
        sf_list = db.scalars(select(StandaloneFine).where(StandaloneFine.shift_id == item.id)).all()
        shift_fines_list = [
            {
                "id": f.id, 
                "amount": f.amount, 
                "reason": f.reason, 
                "created_at": format_iso(f.created_at)
            }
            for f in sf_list
        ]

    base = {
        "id": f"{'shift' if is_shift else 'fine'}-{item.id}", 
        "item_type": "shift" if is_shift else "fine",
        "user_id": item.user_id,
        "pvz": getattr(item, "pvz_name", "Штраф (Вне смены)"), 
        "date": local_start.strftime("%d.%m.%Y") if local_start else "", 
        "start": local_start.strftime("%H:%M") if local_start else "", 
        "end": local_end.strftime("%H:%M") if local_end else None,
        "start_time": format_iso(start_time_raw),
        "end_time": format_iso(end_time_raw),
        "created_at": format_iso(item.created_at) if hasattr(item, "created_at") else format_iso(start_time_raw),
        "income": getattr(item, "income", 0), 
        "userName": getattr(item, "user_full_name", None),
        "status": getattr(item, "status", "closed"), 
        "is_forced": False,
        "shift_role": getattr(item, "shift_role", None), 
        "rating": getattr(item, "rating", None),
        "fine_amount": getattr(item, "fine_amount", getattr(item, "amount", 0)), 
        "fine_reason": getattr(item, "fine_reason", getattr(item, "reason", "")),
        "is_manual": getattr(item, "is_manual", False) if is_shift else False,
        "shift_id": getattr(item, "shift_id", None),
        "shift_date": shift_date_str,
        "shift_pvz": shift_pvz_name,
        "shift_start_time": shift_start_time_iso,
        "fines": shift_fines_list,
        "box_count": getattr(item, "box_count", 0) or 0
    }
    return {**base, **(shift_stats(item) if is_shift else ShiftStats().model_dump())}


async def auto_close_expired_shifts():
    db = SessionLocal()
    closed_shifts_count = 0
    affected_pvz_ids = set()
    notifications_to_send = []

    try:
        # 1. Автоочистка истекших временных доступов сотрудников к ПВЗ (12 часов)
        now_dt = datetime.now(timezone.utc)
        db.execute(
            update(User)
            .where(
                User.selected_pvz_expires_at.isnot(None),
                User.selected_pvz_expires_at < now_dt
            )
            .values(selected_pvz_id=None, selected_pvz_expires_at=None)
        )

        # 2. Поиск активных смен
        active_shifts = db.scalars(select(Shift).where(Shift.status == "active")).all()
        for s in active_shifts:
            p = db.get(PVZ, s.pvz_id)
            tz_name = p.timezone if p and p.timezone else "Europe/Moscow"
            tz = get_safe_tz(tz_name)

            now_local = now_dt.astimezone(tz)
            start_local = s.start_time.astimezone(tz)

            # Если наступил следующий календарный день по местному времени ПВЗ
            if now_local.date() > start_local.date():
                midnight_local = datetime(
                    start_local.year, start_local.month, start_local.day, 
                    tzinfo=tz
                ) + timedelta(days=1)

                end_utc = midnight_local.astimezone(timezone.utc)
                s.end_time = end_utc
                s.status = "auto_closed"

                s.rating = p.rating if (p and p.rating is not None) else None

                hours = max(0.0, (end_utc - s.start_time).total_seconds() / 3600.0)
                rate = get_rate_for_role(db, s.shift_role, s.pvz_id)
                s.income = round(hours * rate, 2)

                closed_shifts_count += 1
                affected_pvz_ids.add(s.pvz_id)

                notifications_to_send.append({
                    "user_id": s.user_id,
                    "pvz_name": s.pvz_name
                })

        db.flush()

        # 3. Пересчет статуса активности для затронутых ПВЗ
        for pvz_id in affected_pvz_ids:
            p = db.get(PVZ, pvz_id)
            if p:
                active_count = db.scalar(
                    select(func.count(Shift.id)).where(
                        Shift.pvz_id == p.id,
                        Shift.status == "active"
                    )
                ) or 0
                p.has_active_shift = (active_count > 0)
                broadcast_pvz_shift_status(p.id, p.has_active_shift)

        # 4. Единый коммит всех изменений смен и статусов ПВЗ
        db.commit()

        # 5. Рассылка уведомлений и WebSocket-событий
        for notif in notifications_to_send:
            add_notification(
                db, None, notif["user_id"],
                "Смена автоматически закрыта",
                f"Ваша смена на ПВЗ «{notif['pvz_name']}» была автоматически закрыта в 00:00 по местному времени.",
                "info"
            )

        if closed_shifts_count > 0:
            broadcast_data_update("shifts_updated")
            broadcast_data_update("leaderboard_updated")
            broadcast_data_update("pvz_updated")

    except Exception as e:
        print("[AUTO-CLOSE] Ошибка при автозакрытии смен:", e)
        db.rollback()
    finally:
        db.close()


async def auto_close_shifts_loop():
    while True:
        try:
            await asyncio.sleep(60)
            await auto_close_expired_shifts()
        except asyncio.CancelledError:
            break
        except Exception as e:
            print("[AUTO-CLOSE] Ошибка в цикле автозакрытия:", e)