from aiogram import types
from aiogram.utils.keyboard import InlineKeyboardBuilder
from config import SITE_URL
from utils import month_label, format_rubles

def main_menu_keyboard() -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="👤 Мой профиль", callback_data="my_profile")
    builder.button(text="📅 Мои смены", callback_data="my_shifts")
    builder.button(text="💸 Мои штрафы", callback_data="my_fines")
    builder.button(text="🏆 Мои премии", callback_data="my_prizes")
    builder.button(text="💰 Расчётный лист", callback_data="salary_sheet")
    builder.adjust(1, 1, 2, 1)
    return builder.as_markup()

def site_keyboard() -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🌐 Перейти на сайт", url=SITE_URL)
    return builder.as_markup()

def bind_keyboard(token: str) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🔄 Подключить аккаунт", callback_data=f"confirm_bind:{token}")
    builder.button(text="⬅️ Назад", callback_data="back_to_start")
    builder.adjust(1)
    return builder.as_markup()

def back_keyboard(callback_data: str = "back_to_start") -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⬅️ Назад", callback_data=callback_data)
    return builder.as_markup()

def profile_keyboard() -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🌐 Открыть сайт", url=SITE_URL)
    builder.button(text="📍 Обновить пояс по GPS", callback_data="update_timezone_gps")
    builder.button(text="⬅️ Назад", callback_data="back_to_start")
    builder.adjust(1)
    return builder.as_markup()

def months_keyboard(months: list[str]) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for month in months:
        builder.button(text=month_label(month), callback_data=f"shifts_month:{month}")
    builder.button(text="⬅️ Назад", callback_data="back_to_start")
    builder.adjust(1)
    return builder.as_markup()

def shift_detail_keyboard(month: str, page: int) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⬅️ К списку смен", callback_data=f"shifts_page:{month}:{page}")
    return builder.as_markup()

def shifts_list_keyboard(
    shifts: list[dict],
    month: str,
    page: int,
    total_pages: int
) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    for shift in shifts:
        date_short = ".".join(shift["date"].split(".")[:2]) if "date" in shift else "—"
        income_fmt = format_rubles(shift.get('income', 0))
        builder.button(
            text=f"📅 {date_short} • {shift.get('pvz', 'ПВЗ')} • {income_fmt}",
            callback_data=f"shift_detail:{shift['id']}:{month}:{page}"
        )
    builder.adjust(1)

    nav_builder = InlineKeyboardBuilder()
    if page > 0:
        nav_builder.button(text="⬅️ Назад", callback_data=f"shifts_page:{month}:{page - 1}")
    if page < total_pages - 1:
        nav_builder.button(text="➡️ Далее", callback_data=f"shifts_page:{month}:{page + 1}")
    
    if page > 0 or page < total_pages - 1:
        nav_builder.adjust(2 if (page > 0 and page < total_pages - 1) else 1)
        builder.attach(nav_builder)

    bottom_builder = InlineKeyboardBuilder()
    bottom_builder.button(text="📅 К списку месяцев", callback_data="back_to_months")
    bottom_builder.adjust(1)
    builder.attach(bottom_builder)

    return builder.as_markup()

def fines_list_keyboard(
    fines: list[dict],
    page: int,
    total_pages: int
) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    for fine in fines:
        location = fine.get("pvz_name") or "Вне смены"
        amount_fmt = format_rubles(fine.get("amount", 0) or fine.get("fine_amount", 0))
        builder.button(
            text=f"💸 {location} • {amount_fmt}",
            callback_data=f"fine_detail:{fine['id']}:{page}"
        )
    builder.adjust(1)

    nav_builder = InlineKeyboardBuilder()
    if page > 0:
        nav_builder.button(text="⬅️ Назад", callback_data=f"fines_page:{page - 1}")
    if page < total_pages - 1:
        nav_builder.button(text="➡️ Далее", callback_data=f"fines_page:{page + 1}")
    
    if page > 0 or page < total_pages - 1:
        nav_builder.adjust(2 if (page > 0 and page < total_pages - 1) else 1)
        builder.attach(nav_builder)

    bottom_builder = InlineKeyboardBuilder()
    bottom_builder.button(text="⬅️ Главное меню", callback_data="back_to_start")
    bottom_builder.adjust(1)
    builder.attach(bottom_builder)

    return builder.as_markup()

def fine_detail_keyboard(page: int) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⬅️ К списку штрафов", callback_data=f"fines_page:{page}")
    return builder.as_markup()

def prizes_list_keyboard(
    prizes: list[dict],
    page: int,
    total_pages: int
) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    for prize in prizes:
        amount_fmt = format_rubles(prize.get("amount", 0))
        season_title = prize.get("season", "Премия")
        builder.button(
            text=f"🏆 {season_title} • +{amount_fmt}",
            callback_data=f"prize_detail:{prize['id']}:{page}"
        )
    builder.adjust(1)

    nav_builder = InlineKeyboardBuilder()
    if page > 0:
        nav_builder.button(text="⬅️ Назад", callback_data=f"prizes_page:{page - 1}")
    if page < total_pages - 1:
        nav_builder.button(text="➡️ Далее", callback_data=f"prizes_page:{page + 1}")
    
    if page > 0 or page < total_pages - 1:
        nav_builder.adjust(2 if (page > 0 and page < total_pages - 1) else 1)
        builder.attach(nav_builder)

    bottom_builder = InlineKeyboardBuilder()
    bottom_builder.button(text="⬅️ Главное меню", callback_data="back_to_start")
    bottom_builder.adjust(1)
    builder.attach(bottom_builder)

    return builder.as_markup()

def prize_detail_keyboard(page: int) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⬅️ К списку премий", callback_data=f"prizes_page:{page}")
    return builder.as_markup()

def salary_period_keyboard() -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="📅 Текущий период", callback_data="salary_period:current")
    builder.button(text="📋 Прошлый период", callback_data="salary_period:previous")
    builder.button(text="⬅️ Назад", callback_data="back_to_start")
    builder.adjust(1)
    return builder.as_markup()

def request_location_keyboard() -> types.ReplyKeyboardMarkup:
    from aiogram.utils.keyboard import ReplyKeyboardBuilder
    r_builder = ReplyKeyboardBuilder()
    r_builder.button(text="🗺 Отправить мою геопозицию", request_location=True)
    return r_builder.as_markup(resize_keyboard=True, one_time_keyboard=True)