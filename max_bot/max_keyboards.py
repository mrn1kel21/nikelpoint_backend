from max_config import SITE_URL
from max_utils import month_label, format_rubles

def make_inline_keyboard(buttons: list[list[dict]]) -> list[dict]:
    """Сборка нативной структуры inline_keyboard для MAX."""
    return [
        {
            "type": "inline_keyboard",
            "payload": {
                "buttons": buttons
            }
        }
    ]

def main_menu_keyboard() -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "👤 Мой профиль", "payload": "my_profile"}],
        [{"type": "callback", "text": "📅 Мои смены", "payload": "my_shifts"}],
        [
            {"type": "callback", "text": "💸 Мои штрафы", "payload": "my_fines"},
            {"type": "callback", "text": "🏆 Мои премии", "payload": "my_prizes"}
        ],
        [{"type": "callback", "text": "💰 Расчётный лист", "payload": "salary_sheet"}]
    ]
    return make_inline_keyboard(buttons)

def site_keyboard() -> list[dict]:
    buttons = [
        [{"type": "link", "text": "🌐 Перейти на сайт", "url": SITE_URL}]
    ]
    return make_inline_keyboard(buttons)

def bind_keyboard(token: str) -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "🔄 Подключить аккаунт", "payload": f"confirm_bind:{token}"}],
        [{"type": "callback", "text": "⬅️ Назад", "payload": "back_to_start"}]
    ]
    return make_inline_keyboard(buttons)

def back_keyboard(callback_data: str = "back_to_start") -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "⬅️ Назад", "payload": callback_data}]
    ]
    return make_inline_keyboard(buttons)

def profile_keyboard() -> list[dict]:
    buttons = [
        [{"type": "link", "text": "🌐 Открыть сайт", "url": SITE_URL}],
        [{"type": "request_geo_location", "text": "📍 Обновить пояс по GPS"}],
        [{"type": "callback", "text": "⬅️ Назад", "payload": "back_to_start"}]
    ]
    return make_inline_keyboard(buttons)

def request_auth_keyboard() -> list[dict]:
    buttons = [
        [{"type": "request_contact", "text": "📱 Войти по номеру телефона"}],
        [{"type": "link", "text": "🌐 Перейти на сайт", "url": SITE_URL}]
    ]
    return make_inline_keyboard(buttons)

def months_keyboard(months: list[str]) -> list[dict]:
    buttons = []
    for month in months:
        buttons.append([{"type": "callback", "text": month_label(month), "payload": f"shifts_month:{month}"}])
    buttons.append([{"type": "callback", "text": "⬅️ Назад", "payload": "back_to_start"}])
    return make_inline_keyboard(buttons)

def shift_detail_keyboard(month: str, page: int) -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "⬅️ К списку смен", "payload": f"shifts_page:{month}:{page}"}]
    ]
    return make_inline_keyboard(buttons)

def shifts_list_keyboard(
    shifts: list[dict],
    month: str,
    page: int,
    total_pages: int
) -> list[dict]:
    buttons = []

    for shift in shifts:
        date_short = ".".join(shift["date"].split(".")[:2]) if "date" in shift else "—"
        income_str = format_rubles(shift.get('income', 0))
        buttons.append([
            {
                "type": "callback",
                "text": f"📅 {date_short} • {shift.get('pvz', 'ПВЗ')} • {income_str}",
                "payload": f"shift_detail:{shift['id']}:{month}:{page}"
            }
        ])

    nav_row = []
    if page > 0:
        nav_row.append({"type": "callback", "text": "⬅️ Назад", "payload": f"shifts_page:{month}:{page - 1}"})
    if page < total_pages - 1:
        nav_row.append({"type": "callback", "text": "➡️ Далее", "payload": f"shifts_page:{month}:{page + 1}"})
    
    if nav_row:
        buttons.append(nav_row)

    buttons.append([{"type": "callback", "text": "📅 К списку месяцев", "payload": "back_to_months"}])

    return make_inline_keyboard(buttons)

def fines_list_keyboard(
    fines: list[dict],
    page: int,
    total_pages: int
) -> list[dict]:
    buttons = []

    for fine in fines:
        location = fine.get("pvz_name") or "Вне смены"
        amount_str = format_rubles(fine.get("amount", 0) or fine.get("fine_amount", 0))
        buttons.append([
            {
                "type": "callback",
                "text": f"💸 {location} • {amount_str}",
                "payload": f"fine_detail:{fine['id']}:{page}"
            }
        ])

    nav_row = []
    if page > 0:
        nav_row.append({"type": "callback", "text": "⬅️ Назад", "payload": f"fines_page:{page - 1}"})
    if page < total_pages - 1:
        nav_row.append({"type": "callback", "text": "➡️ Далее", "payload": f"fines_page:{page + 1}"})
    
    if nav_row:
        buttons.append(nav_row)

    buttons.append([{"type": "callback", "text": "⬅️ Главное меню", "payload": "back_to_start"}])

    return make_inline_keyboard(buttons)

def fine_detail_keyboard(page: int) -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "⬅️ К списку штрафов", "payload": f"fines_page:{page}"}]
    ]
    return make_inline_keyboard(buttons)

def prizes_list_keyboard(
    prizes: list[dict],
    page: int,
    total_pages: int
) -> list[dict]:
    buttons = []

    for prize in prizes:
        amount_str = format_rubles(prize.get("amount", 0))
        season_title = prize.get("season", "Премия")
        buttons.append([
            {
                "type": "callback",
                "text": f"🏆 {season_title} • +{amount_str}",
                "payload": f"prize_detail:{prize['id']}:{page}"
            }
        ])

    nav_row = []
    if page > 0:
        nav_row.append({"type": "callback", "text": "⬅️ Назад", "payload": f"prizes_page:{page - 1}"})
    if page < total_pages - 1:
        nav_row.append({"type": "callback", "text": "➡️ Далее", "payload": f"prizes_page:{page + 1}"})
    
    if nav_row:
        buttons.append(nav_row)

    buttons.append([{"type": "callback", "text": "⬅️ Главное меню", "payload": "back_to_start"}])

    return make_inline_keyboard(buttons)

def prize_detail_keyboard(page: int) -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "⬅️ К списку премий", "payload": f"prizes_page:{page}"}]
    ]
    return make_inline_keyboard(buttons)

def salary_period_keyboard() -> list[dict]:
    buttons = [
        [{"type": "callback", "text": "📅 Текущий период", "payload": "salary_period:current"}],
        [{"type": "callback", "text": "📋 Прошлый период", "payload": "salary_period:previous"}],
        [{"type": "callback", "text": "⬅️ Назад", "payload": "back_to_start"}]
    ]
    return make_inline_keyboard(buttons)

def request_location_keyboard() -> list[dict]:
    buttons = [
        [{"type": "request_geo_location", "text": "🗺 Отправить мою геопозицию"}],
        [{"type": "callback", "text": "⬅️ Назад", "payload": "my_profile"}]
    ]
    return make_inline_keyboard(buttons)