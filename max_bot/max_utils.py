import re
import json
import hmac
import hashlib
import aiohttp
from datetime import datetime, date, timedelta
from typing import Optional, Any
from max_config import BACKEND_URL, BOT_INTERNAL_KEY, logger, MAX_TOKEN, REUSE_TELEGRAM_ENDPOINTS

MONTH_NAMES_RU = {
    1: "Январь", 2: "Февраль", 3: "Март", 4: "Апрель",
    5: "Май", 6: "Июнь", 7: "Июль", 8: "Август",
    9: "Сентябрь", 10: "Октябрь", 11: "Ноябрь", 12: "Декабрь",
}

ROLE_MAP = {
    "user": "Пользователь",
    "employee": "Сотрудник",
    "manager": "Руководитель",
    "owner": "Собственник",
    "admin": "Администратор"
}

SHIFT_ROLE_MAP = {
    "main_employee": "Основной сотрудник",
    "additional_employee": "Дополнительный сотрудник"
}

STATUS_MAP = {
    "closed": "Закрыта",
    "forced_closed": "Принудительно закрыта",
    "auto_closed": "Автозакрытие",  # 👈 Добавлено
    "active": "Активна"
}

_session = None

def get_backend_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session

async def close_backend_session() -> None:
    global _session
    if _session and not _session.closed:
        await _session.close()

def format_rubles(val: Any) -> str:
    """Форматирует число в финансовый вид рублей до сотых (например: 1 234,56 ₽)."""
    try:
        f_val = float(val or 0.0)
        formatted = f"{f_val:,.2f}".replace(",", " ").replace(".", ",")
        return f"{formatted} ₽"
    except Exception:
        return "0,00 ₽"

def get_shift_hours(shift: dict) -> float:
    """Извлекает или вычисляет количество отработанных часов в смене."""
    if "total_hours" in shift and shift["total_hours"] is not None:
        try:
            val = float(shift["total_hours"])
            if val > 0:
                return val
        except (ValueError, TypeError):
            pass

    start_str = str(shift.get("start") or "").strip()
    end_str = str(shift.get("end") or "").strip()
    if start_str and end_str and ":" in start_str and ":" in end_str:
        try:
            sh, sm = map(int, start_str.split(":")[:2])
            eh, em = map(int, end_str.split(":")[:2])
            duration = (eh * 60 + em) - (sh * 60 + sm)
            if duration < 0:
                duration += 1440
            return round(duration / 60.0, 2)
        except Exception:
            pass

    return 0.0

def mask_card(card: Optional[str]) -> str:
    digits = re.sub(r"\D", "", card or "")
    if len(digits) >= 16:
        return f"{digits[:4]} {digits[4:8]} {digits[8:12]} {digits[12:]}".replace(digits[4:12], "**** ****")
    elif len(digits) >= 8:
        return f"{digits[:4]} **** **** {digits[-4:]}"
    return digits or "—"

def format_phone(phone_str: Optional[str]) -> str:
    if not phone_str: return "—"
    digits = re.sub(r"\D", "", phone_str)
    if not digits: return phone_str
    if len(digits) == 11 and digits.startswith(("7", "8")): digits = digits[1:]
    elif len(digits) > 11 and digits.startswith("7"): digits = digits[-10:]
    if len(digits) == 10: return f"+7 ({digits[0:3]}) {digits[3:6]}-{digits[6:8]}-{digits[8:10]}"
    return phone_str

def pluralize_boxes(count: int) -> str:
    n = abs(count) % 100
    n1 = n % 10
    if 10 < n < 20: return f"{count} коробок"
    if n1 == 1: return f"{count} коробка"
    if 1 < n1 < 5: return f"{count} коробки"
    return f"{count} коробок"

def parse_shift_date(raw_value: Any) -> Optional[date]:
    if not raw_value: return None
    value = str(raw_value).strip()
    formats = ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y", "%d.%m.%Y %H:%M:%S")
    for fmt in formats:
        try: return datetime.strptime(value.split("Z")[0].split("+")[0], fmt).date()
        except ValueError: pass
    return None

def month_key(dt: date) -> str: return f"{dt.year:04d}-{dt.month:02d}"

def month_label(month: str) -> str:
    try:
        year_str, month_str = month.split("-")
        return f"{MONTH_NAMES_RU.get(int(month_str), month_str)} {year_str}"
    except Exception: return month

def safe_value(value: Any, default: str = "—") -> str:
    if value is None: return default
    text = str(value).strip()
    return text if text else default

def format_profile(user: dict, prizes_count: int = 0) -> str:
    role_en = user.get('role', 'user')
    role_ru = ROLE_MAP.get(role_en, role_en)
    
    phone_formatted = format_phone(user.get('phone'))
    card_formatted = mask_card(user.get('card_number'))

    has_active = user.get('has_active_shift', False)
    status_str = "🟢 На смене" if has_active else "⚪ Не работает"

    main_shifts = user.get('main_shifts_count', 0)
    add_shifts = user.get('additional_shifts_count', 0)
    if prizes_count == 0:
        p_list = user.get('seasonal_prizes', [])
        prizes_count = len(p_list) if isinstance(p_list, list) else 0

    return (
        "👤 <b>Профиль сотрудника</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        f"📎 <b>ID сотрудника:</b> <code>{safe_value(user.get('id'))}</code>\n"
        f"🔐 <b>Логин:</b> {safe_value(user.get('login'))}\n"
        f"🎭 <b>Роль:</b> {role_ru}\n"
        f"📌 <b>Текущий статус:</b> {status_str}\n\n"
        f"👨‍💼 <b>ФИО:</b> {safe_value(user.get('full_name'))}\n"
        f"🎂 <b>Дата рождения:</b> {safe_value(user.get('birth_date'))}\n"
        f"📞 <b>Телефон:</b> <code>{phone_formatted}</code>\n"
        f"🏠 <b>Адрес проживания:</b> {safe_value(user.get('address'))}\n\n"
        f"🌍 <b>Часовой пояс:</b> <code>{safe_value(user.get('timezone'), 'Europe/Moscow')}</code>\n\n"
        "📊 <b>Статистика активности:</b>\n"
        f"• Основных смен: {main_shifts}\n"
        f"• Дополнительных смен: {add_shifts}\n"
        f"• Наград / Премий: {prizes_count}\n\n"
        "💳 <b>Реквизиты для выплат:</b>\n"
        f"🏦 <b>Банк:</b> {safe_value(user.get('bank_name'))}\n"
        f"💳 <b>Карта:</b> <code>{card_formatted}</code>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        "ℹ️ <i>Изменение персональных данных доступно в личном кабинете на сайте.</i>"
    )

def verify_contact_hash(bot_token: str, vcf_info: str, received_hash: str) -> bool:
    clean_token = bot_token.replace("Bearer ", "").strip()
    vcf_crlf = vcf_info.replace("\\r\\n", "\r\n")
    if "\r\n" not in vcf_crlf and "\n" in vcf_crlf: vcf_crlf = vcf_crlf.replace("\n", "\r\n")
    calc_crlf = hmac.new(clean_token.encode('utf-8'), vcf_crlf.encode('utf-8'), hashlib.sha256).hexdigest()
    if hmac.compare_digest(calc_crlf, received_hash): return True
    vcf_lf = vcf_info.replace("\\r\\n", "\n").replace("\r\n", "\n")
    calc_lf = hmac.new(clean_token.encode('utf-8'), vcf_lf.encode('utf-8'), hashlib.sha256).hexdigest()
    return hmac.compare_digest(calc_lf, received_hash)

def extract_phone_from_vcf(vcf_info: str) -> Optional[str]:
    match = re.search(r"TEL[^:]*:(?:\+)?(\d+)", vcf_info)
    return re.sub(r"\D", "", match.group(1)) if match else None

async def fetch_profile(max_id: str) -> Optional[dict]:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    prefix = "telegram" if REUSE_TELEGRAM_ENDPOINTS else "max"
    session = get_backend_session()
    try:
        async with session.get(f"{BACKEND_URL}/auth/{prefix}/profile/{max_id}", headers=headers, timeout=5) as response:
            if response.status == 200: return await response.json()
    except Exception as exc: logger.error(f"fetch_profile error: {exc}")
    return None

async def fetch_shifts(max_id: str) -> list:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    prefix = "telegram" if REUSE_TELEGRAM_ENDPOINTS else "max"
    session = get_backend_session()
    try:
        async with session.get(f"{BACKEND_URL}/auth/{prefix}/shifts/{max_id}", headers=headers, timeout=5) as response:
            if response.status == 200:
                data = await response.json()
                return data if isinstance(data, list) else []
    except Exception as exc: logger.error(f"fetch_shifts error: {exc}")
    return []

async def fetch_fines(max_id: str) -> list:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    prefix = "telegram" if REUSE_TELEGRAM_ENDPOINTS else "max"
    session = get_backend_session()
    try:
        async with session.get(f"{BACKEND_URL}/auth/{prefix}/fines/{max_id}", headers=headers, timeout=5) as response:
            if response.status == 200:
                data = await response.json()
                return data if isinstance(data, list) else []
    except Exception as exc: logger.error(f"fetch_fines error: {exc}")
    return []

async def fetch_prizes(max_id: str) -> list:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    prefix = "telegram" if REUSE_TELEGRAM_ENDPOINTS else "max"
    session = get_backend_session()
    try:
        async with session.get(f"{BACKEND_URL}/auth/{prefix}/prizes/{max_id}", headers=headers, timeout=5) as response:
            if response.status == 200:
                data = await response.json()
                if isinstance(data, list): return data
    except Exception as exc: logger.error(f"fetch_prizes error: {exc}")

    profile = await fetch_profile(max_id)
    if profile and isinstance(profile.get("seasonal_prizes"), list):
        return profile.get("seasonal_prizes", [])
    return []

async def bind_max_id_by_phone(phone: str, max_id: str) -> Optional[dict]:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    payload = {"phone": phone, "telegram_id": max_id} if REUSE_TELEGRAM_ENDPOINTS else {"phone": phone, "max_id": max_id}
    route = "telegram-bind-phone" if REUSE_TELEGRAM_ENDPOINTS else "max-bind-phone"
    session = get_backend_session()
    try:
        async with session.post(f"{BACKEND_URL}/auth/{route}", json=payload, headers=headers, timeout=5) as response:
            text_resp = await response.text()
            if response.status == 200:
                try: return json.loads(text_resp)
                except Exception: pass
    except Exception as exc: logger.error(f"[BACKEND BIND] error: {exc}")
    return None

def get_months_from_shifts(shifts: list[dict]) -> list[str]:
    months = set()
    for shift in shifts:
        dt = parse_shift_date(shift.get("date") or shift.get("start_time"))
        if dt: months.add(month_key(dt))
    return sorted(months, reverse=True)

def filter_shifts_by_month(shifts: list[dict], month: str) -> list[dict]:
    result = [s for s in shifts if (dt := parse_shift_date(s.get("date") or s.get("start_time"))) and month_key(dt) == month]
    result.sort(key=lambda item: (parse_shift_date(item.get("date") or item.get("start_time")) or date.min, safe_value(item.get("start"))), reverse=True)
    return result

def format_shift_details(shift: dict) -> str:
    raw_income = float(shift.get('income', 0.0) or 0.0)
    raw_fine = float(shift.get('fine_amount', 0.0) or 0.0)
    role_ru = SHIFT_ROLE_MAP.get(shift.get('shift_role') or "main_employee", "Основной сотрудник")
    status_ru = STATUS_MAP.get(shift.get('status') or "closed", "Закрыта")
    box_text = pluralize_boxes(int(shift.get('box_count', 0) or 0))
    next_phone_formatted = format_phone(shift.get('next_staff_phone'))

    text = (
        f"📅 <b>Детали смены: {safe_value(shift.get('date'))}</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        f"🏢 <b>ПВЗ:</b> {safe_value(shift.get('pvz'))}\n"
        f"🕒 <b>Время работы:</b> {safe_value(shift.get('start'))} - {safe_value(shift.get('end'))}\n"
        f"⏱ <b>Всего часов:</b> {get_shift_hours(shift)} ч.\n"
        f"💼 <b>Должность:</b> {role_ru}\n"
        f"📌 <b>Статус:</b> {status_ru}\n\n"
        f"💰 <b>Заработано:</b> {format_rubles(raw_income)}\n"
    )
    if raw_fine > 0:
        text += f"💸 <b>Штрафы:</b> {format_rubles(raw_fine)}\n💵 <b>Итоговая сумма:</b> {format_rubles(raw_income - raw_fine)}\n"
        
    text += (
        "\n📦 <b>Дополнительная информация</b>\n"
        f"• Принято с утра: {box_text}\n"
        f"• Рейтинг ПВЗ: {safe_value(shift.get('rating'), '—')}⭐\n\n"
        "📦 <b>Остатки пакетов и скотча:</b>\n"
        f"• Мелкие: {safe_value(shift.get('pkg_mailka'), '0')} | Средние: {safe_value(shift.get('pkg_medium'), '0')}\n"
        f"• Большие: {safe_value(shift.get('pkg_large'), '0')} | Скотч: {safe_value(shift.get('tape'), '0')}\n\n"
        "👥 <b>Сменщик:</b>\n"
        f"• ФИО: {safe_value(shift.get('next_staff_name'), 'Не назначен')}\n"
        f"• Телефон: <code>{next_phone_formatted}</code>"
    )
    return text

def build_salary_sheet(shifts: list[dict], fines: list[dict], prizes: list[dict], period_type: str) -> str:
    now = datetime.now()
    if period_type == "current":
        start_date = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end_date = (datetime(now.year + 1, 1, 1) if now.month == 12 else datetime(now.year, now.month + 1, 1)) - timedelta(days=1)
        title = "💰 <b>Текущий расчетный период</b>"
    else:
        start_date = datetime(now.year - 1, 12, 1) if now.month == 1 else datetime(now.year, now.month - 1, 1)
        end_date = datetime(now.year, now.month, 1) - timedelta(days=1)
        title = "📋 <b>Предыдущий расчетный период</b>"

    total_income, total_fines, total_prizes, total_hours, shifts_count = 0.0, 0.0, 0.0, 0.0, 0
    start_d, end_d = start_date.date(), end_date.date()
    standalone_shift_ids = set()

    for fine in fines:
        fine_date = parse_shift_date(fine.get("created_at") or fine.get("date"))
        if fine_date and start_d <= fine_date <= end_d:
            total_fines += float(fine.get("amount", 0) or fine.get("fine_amount", 0) or 0)
            if s_id := fine.get("shift_id"): standalone_shift_ids.add(int(s_id))

    for prize in prizes:
        prize_date = parse_shift_date(prize.get("created_at") or prize.get("date"))
        if prize_date and start_d <= prize_date <= end_d:
            total_prizes += float(prize.get("amount", 0) or prize.get("prize_amount", 0) or 0)

    for shift in shifts:
        shift_date = parse_shift_date(shift.get("date") or shift.get("start_time"))
        if shift_date and start_d <= shift_date <= end_d:
            total_income += float(shift.get("income", 0.0) or 0.0)
            total_hours += get_shift_hours(shift)
            shifts_count += 1
            if not (s_id := shift.get("id")) or int(s_id) not in standalone_shift_ids:
                total_fines += float(shift.get("fine_amount", 0) or 0)

    payout = total_income + total_prizes - total_fines

    return (
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        f"📅 <b>Интервал:</b> {start_date.strftime('%d.%m.%Y')} — {end_date.strftime('%d.%m.%Y')}\n"
        f"📊 <b>Количество смен:</b> {shifts_count}\n"
        f"⏱ <b>Отработанные часы:</b> {round(total_hours, 2)} ч.\n\n"
        "💵 <b>Финансовые показатели:</b>\n"
        f"• Начисления за смены: +{format_rubles(total_income)}\n"
        f"• Премии и поощрения: +{format_rubles(total_prizes)}\n"
        f"• Выписанные штрафы: -{format_rubles(total_fines)}\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        "✅ <b>К выплате (итого):</b>\n"
        f"👉 <b>{format_rubles(payout)}</b>"
    )

async def get_timezone_by_coords(lat: float, lon: float) -> Optional[str]:
    url = f"https://timeapi.io/api/TimeZone/coordinate?latitude={lat}&longitude={lon}"
    session = get_backend_session()
    try:
        async with session.get(url, timeout=5) as response:
            if response.status == 200: return (await response.json()).get("timeZone")
    except Exception as e: logger.error(f"Error fetching timezone: {e}")
    return None

async def update_profile_timezone(max_id: str, tz_name: str) -> bool:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    prefix = "telegram" if REUSE_TELEGRAM_ENDPOINTS else "max"
    session = get_backend_session()
    try:
        async with session.post(f"{BACKEND_URL}/auth/{prefix}/update-timezone/{max_id}", json={"timezone": tz_name}, headers=headers, timeout=5) as response:
            return response.status == 200
    except Exception as exc: logger.error(f"update_profile_timezone error: {exc}")
    return False