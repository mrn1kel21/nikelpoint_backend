import asyncio
import re
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.pvz import PVZ
from app.models.shift import Shift, ShiftRate
from app.services.push import add_notification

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
        return 0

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

def get_rate_for_role(db: Session, role: str | None) -> int:
    role = role or "main_employee"
    rate_obj = db.scalar(select(ShiftRate).where(ShiftRate.role == role))
    return rate_obj.rate if rate_obj else 0

async def auto_close_expired_shifts():
    db = SessionLocal()
    try:
        active_shifts = db.scalars(select(Shift).where(Shift.status == "active")).all()
        for s in active_shifts:
            p = db.get(PVZ, s.pvz_id)
            tz_name = p.timezone if p and p.timezone else "Europe/Moscow"
            tz = get_safe_tz(tz_name)
            
            now_local = datetime.now(timezone.utc).astimezone(tz)
            start_local = s.start_time.astimezone(tz)
            
            if now_local.date() > start_local.date():
                midnight_local = datetime(
                    start_local.year, start_local.month, start_local.day, 
                    tzinfo=tz
                ) + timedelta(days=1)
                
                end_utc = midnight_local.astimezone(timezone.utc)
                s.end_time = end_utc
                s.status = "closed"
                
                hours = max(0.0, (end_utc - s.start_time).total_seconds() / 3600.0)
                rate = get_rate_for_role(db, s.shift_role)
                s.income = round(hours * rate, 2)
                
                if p:
                    active_count = db.scalar(
                        select(text("count(*)")).select_from(Shift).where(
                            Shift.pvz_id == p.id,
                            Shift.status == "active",
                            Shift.id != s.id
                        )
                    )
                    p.has_active_shift = bool(active_count)
                
                add_notification(
                    db, None, s.user_id,
                    "Смена автоматически закрыта",
                    f"Ваша смена на ПВЗ «{s.pvz_name}» была автоматически закрыта в 00:00 по местному времени.",
                    "info"
                )
        db.commit()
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