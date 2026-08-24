import asyncio
import aiohttp
from math import ceil
from aiogram import F, types
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest

from config import bot, dp, SHIFTS_PER_PAGE, BACKEND_URL, BOT_INTERNAL_KEY, logger
from utils import (
    fetch_profile, fetch_shifts, fetch_fines, fetch_prizes, format_profile, safe_value,
    get_months_from_shifts, filter_shifts_by_month, month_label, format_shift_details,
    build_salary_sheet, get_timezone_by_coords, update_profile_timezone, format_rubles
)
from keyboards import (
    main_menu_keyboard, site_keyboard, bind_keyboard, back_keyboard,
    profile_keyboard, months_keyboard, shift_detail_keyboard, shifts_list_keyboard,
    salary_period_keyboard, fines_list_keyboard, fine_detail_keyboard,
    prizes_list_keyboard, prize_detail_keyboard, request_location_keyboard
)

async def render_target(
    target: types.Message | types.CallbackQuery,
    text: str,
    reply_markup: types.InlineKeyboardMarkup | None = None,
) -> None:
    try:
        if isinstance(target, types.CallbackQuery):
            await target.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
            await target.answer()
        else:
            await target.answer(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramBadRequest as err:
        if "message is not modified" in str(err):
            if isinstance(target, types.CallbackQuery):
                await target.answer()
        else:
            logger.error(f"Render target TelegramBadRequest: {err}")
    except Exception as exc:
        logger.error(f"Render target error: {exc}")

async def show_start_screen(target: types.Message | types.CallbackQuery) -> None:
    telegram_id = str(target.from_user.id)
    profile = await fetch_profile(telegram_id)

    if profile:
        text = f"👋 Добро пожаловать, <b>{safe_value(profile.get('full_name'))}</b>!\n\nВаш Telegram-аккаунт успешно подключен к платформе NikelPoint."
        await render_target(target, text, main_menu_keyboard())
    else:
        text = "❌ <b>Ваш Telegram-аккаунт еще не привязан.</b>\n\nПожалуйста, перейдите на сайт и пройдите авторизацию для привязки мессенджера."
        await render_target(target, text, site_keyboard())

async def show_profile(target: types.Message | types.CallbackQuery) -> None:
    telegram_id = str(target.from_user.id)
    profile = await fetch_profile(telegram_id)

    if not profile:
        text = "❌ <b>Профиль не найден</b>\n\nПожалуйста, выполните привязку аккаунта в личном кабинете на веб-версии сайта."
        await render_target(target, text, back_keyboard())
        return

    await render_target(target, format_profile(profile), profile_keyboard())

async def show_months_menu(target: types.Message | types.CallbackQuery) -> None:
    telegram_id = str(target.from_user.id)
    shifts = await fetch_shifts(telegram_id)

    if not shifts:
        text = "📅 <b>История смен</b>\n\nУ вас пока нет зарегистрированных рабочих смен."
        await render_target(target, text, back_keyboard())
        return

    months = get_months_from_shifts(shifts)

    if not months:
        text = "📅 <b>История смен</b>\n\nНе удалось сегментировать данные по календарным месяцам."
        await render_target(target, text, back_keyboard())
        return

    text = "📅 <b>Выберите календарный период:</b>\n\nВыберите интересующий вас месяц из списка ниже:"
    await render_target(target, text, months_keyboard(months))

async def show_month_shifts(target: types.Message | types.CallbackQuery, month: str, page: int = 0) -> None:
    telegram_id = str(target.from_user.id)
    shifts = await fetch_shifts(telegram_id)
    month_shifts = filter_shifts_by_month(shifts, month)

    if not month_shifts:
        text = f"📅 <b>{month_label(month)}</b>\n\nЗа выбранный период рабочие смены отсутствуют."
        await render_target(target, text, back_keyboard("back_to_months"))
        return

    total_pages = ceil(len(month_shifts) / SHIFTS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start = page * SHIFTS_PER_PAGE
    end = start + SHIFTS_PER_PAGE
    page_items = month_shifts[start:end]

    text = (
        f"📅 <b>Смены за {month_label(month)}</b>\n"
        "Выберите конкретную дату для просмотра подробной информации:\n\n"
        f"📄 Страница {page + 1} из {total_pages}"
    )

    await render_target(
        target,
        text,
        shifts_list_keyboard(
            page_items,
            month,
            page,
            total_pages
        )
    )

async def show_fines_list(target: types.Message | types.CallbackQuery, page: int = 0) -> None:
    telegram_id = str(target.from_user.id)
    fines = await fetch_fines(telegram_id)

    if not fines:
        text = "💸 <b>Ваши штрафы</b>\n\nВ системе отсутствуют зарегистрированные удержания."
        await render_target(target, text, back_keyboard())
        return

    FINES_PER_PAGE = 5
    total_pages = ceil(len(fines) / FINES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start = page * FINES_PER_PAGE
    end = start + FINES_PER_PAGE
    page_items = fines[start:end]

    text = (
        "💸 <b>Ваши штрафы</b>\n"
        "Выберите штраф из списка для отображения подробной информации:\n\n"
        f"📄 Страница {page + 1} из {total_pages}"
    )

    await render_target(
        target,
        text,
        fines_list_keyboard(page_items, page, total_pages)
    )

async def show_prizes_list(target: types.Message | types.CallbackQuery, page: int = 0) -> None:
    telegram_id = str(target.from_user.id)
    prizes = await fetch_prizes(telegram_id)

    if not prizes:
        text = "🏆 <b>Ваши премии и поощрения</b>\n\nУ вас пока нет зафиксированных наград или премий."
        await render_target(target, text, back_keyboard())
        return

    PRIZES_PER_PAGE = 5
    total_pages = ceil(len(prizes) / PRIZES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start = page * PRIZES_PER_PAGE
    end = start + PRIZES_PER_PAGE
    page_items = prizes[start:end]

    text = (
        "🏆 <b>Ваши премии и награды</b>\n"
        "Выберите премию для отображения деталей начисления:\n\n"
        f"📄 Страница {page + 1} из {total_pages}"
    )

    await render_target(
        target,
        text,
        prizes_list_keyboard(page_items, page, total_pages)
    )

# === HANDLERS ===

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) >= 2:
        token = parts[1].strip()
        await message.answer(
            "Вы перешли по защищенной ссылке авторизации с сайта.\n\n"
            "Нажмите кнопку ниже, чтобы подтвердить привязку Telegram к вашей учетной записи.",
            reply_markup=bind_keyboard(token),
        )
        return
    await show_start_screen(message)

@dp.message(Command("profile"))
async def profile_command(message: types.Message):
    await show_profile(message)

@dp.message(Command("shifts"))
async def shifts_command(message: types.Message):
    await show_months_menu(message)

@dp.message(Command("fines"))
async def fines_command(message: types.Message):
    await show_fines_list(message, 0)

@dp.message(Command("prizes"))
async def prizes_command(message: types.Message):
    await show_prizes_list(message, 0)

@dp.callback_query(F.data == "my_profile")
async def my_profile(callback: types.CallbackQuery):
    await show_profile(callback)

@dp.callback_query(F.data == "my_shifts")
async def my_shifts(callback: types.CallbackQuery):
    await show_months_menu(callback)

@dp.callback_query(F.data == "my_fines")
async def my_fines(callback: types.CallbackQuery):
    await show_fines_list(callback, 0)

@dp.callback_query(F.data == "my_prizes")
async def my_prizes(callback: types.CallbackQuery):
    await show_prizes_list(callback, 0)

@dp.callback_query(F.data.startswith("fines_page:"))
async def fines_page(callback: types.CallbackQuery):
    try:
        page = int(callback.data.split(":")[1])
    except ValueError:
        await callback.answer("Ошибка перелистывания страниц", show_alert=True)
        return
    await show_fines_list(callback, page)

@dp.callback_query(F.data.startswith("prizes_page:"))
async def prizes_page(callback: types.CallbackQuery):
    try:
        page = int(callback.data.split(":")[1])
    except ValueError:
        await callback.answer("Ошибка перелистывания страниц", show_alert=True)
        return
    await show_prizes_list(callback, page)

@dp.callback_query(F.data == "back_to_start")
async def back_to_start(callback: types.CallbackQuery):
    await show_start_screen(callback)

@dp.callback_query(F.data == "back_to_months")
async def back_to_months(callback: types.CallbackQuery):
    await show_months_menu(callback)

@dp.callback_query(F.data.startswith("shifts_month:"))
async def shifts_month(callback: types.CallbackQuery):
    month = callback.data.split(":", 1)[1]
    await show_month_shifts(callback, month, 0)

@dp.callback_query(F.data.startswith("shifts_page:"))
async def shifts_page(callback: types.CallbackQuery):
    try:
        _, month, page_str = callback.data.split(":")
        page = int(page_str)
    except ValueError:
        await callback.answer("Ошибка обработки структуры данных страницы", show_alert=True)
        return
    await show_month_shifts(callback, month, page)

@dp.callback_query(F.data.startswith("confirm_bind:"))
async def process_binding(callback: types.CallbackQuery):
    token = callback.data.split(":", 1)[1]
    telegram_id = str(callback.from_user.id)

    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    payload = {"token": token, "telegram_id": telegram_id}
    timeout = aiohttp.ClientTimeout(total=12)

    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.post(f"{BACKEND_URL}/auth/telegram-bind", json=payload) as response:
                if response.status == 200:
                    res_data = await response.json()
                    name = safe_value(res_data.get("full_name"), "Сотрудник")
                    await callback.message.edit_text(
                        "🎉 <b>Успешно!</b>\n\n"
                        f"Аккаунт сотрудника <b>{name}</b> привязан к вашему Telegram.\n\n"
                        "Вы можете перейти в главное меню управления бота.",
                        parse_mode="HTML",
                        reply_markup=main_menu_keyboard(),
                    )
                    await callback.answer("Привязка выполнена!")
                    return
                try:
                    error_data = await response.json()
                    error_detail = safe_value(error_data.get("detail"), "Неизвестная ошибка")
                except Exception:
                    error_detail = "Неизвестная ошибка на сервере"

                await callback.message.edit_text(
                    f"❌ <b>Ошибка сопряжения аккаунта:</b>\n{error_detail}",
                    parse_mode="HTML", reply_markup=back_keyboard(),
                )
                await callback.answer("Ошибка", show_alert=True)
    except Exception as exc:
        logger.error(f"process_binding server communication error: {exc}")
        await callback.message.edit_text(
            "❌ <b>Не удалось связаться с удаленным сервером.</b>",
            parse_mode="HTML", reply_markup=back_keyboard(),
        )
        await callback.answer("Ошибка сервера", show_alert=True)

@dp.callback_query(F.data.startswith("shift_detail:"))
async def shift_detail(callback: types.CallbackQuery):
    try:
        _, shift_id, month, page = callback.data.split(":")
        page = int(page)
    except Exception:
        await callback.answer("Неверные аргументы обратного вызова", show_alert=True)
        return

    telegram_id = str(callback.from_user.id)
    shifts = await fetch_shifts(telegram_id)
    shift = next((s for s in shifts if str(s["id"]) == shift_id), None)

    if not shift:
        await callback.answer("Смена не найдена в базе данных", show_alert=True)
        return

    await render_target(
        callback,
        format_shift_details(shift),
        shift_detail_keyboard(month, page)
    )

@dp.callback_query(F.data.startswith("fine_detail:"))
async def fine_detail_handler(callback: types.CallbackQuery):
    try:
        _, fine_id_str, page_str = callback.data.split(":")
        fine_id = int(fine_id_str)
        page = int(page_str)
    except Exception:
        await callback.answer("Ошибка параметров детализации", show_alert=True)
        return

    telegram_id = str(callback.from_user.id)
    fines = await fetch_fines(telegram_id)
    fine = next((f for f in fines if str(f.get("id")) == str(fine_id)), None)

    if not fine:
        await callback.answer("Штраф не найден в системе", show_alert=True)
        return

    amount = float(fine.get("amount", 0) or fine.get("fine_amount", 0))

    text = (
        f"💸 <b>Штраф #{fine['id']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Сумма удержания:</b> {format_rubles(amount)}\n"
        f"📅 <b>Дата начисления:</b> {fine.get('created_at') or fine.get('date', '—')}\n"
        f"📝 <b>Причина:</b> <i>{fine.get('reason') or fine.get('fine_reason', '—')}</i>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "📌 <b>Детализация привязки:</b>\n"
    )
    if fine.get("shift_id"):
        text += (
            f"• Тип: Смена на ПВЗ\n"
            f"• Пункт: {fine.get('pvz_name', 'ПВЗ')}\n"
            f"• Смена от: {fine.get('shift_date', '—')}\n"
        )
    else:
        text += "• Тип: Начислено вне рабочей смены\n"
    
    text += "━━━━━━━━━━━━━━━━━━━━━━━━"

    await render_target(callback, text, fine_detail_keyboard(page))

@dp.callback_query(F.data.startswith("prize_detail:"))
async def prize_detail_handler(callback: types.CallbackQuery):
    try:
        _, prize_id_str, page_str = callback.data.split(":")
        prize_id = int(prize_id_str)
        page = int(page_str)
    except Exception:
        await callback.answer("Ошибка параметров детализации", show_alert=True)
        return

    telegram_id = str(callback.from_user.id)
    prizes = await fetch_prizes(telegram_id)
    prize = next((p for p in prizes if str(p.get("id")) == str(prize_id)), None)

    if not prize:
        await callback.answer("Премия не найдена в системе", show_alert=True)
        return

    amount = float(prize.get("amount", 0))
    rank = prize.get("rank", 0)
    rank_str = f" (#{rank} место)" if rank > 0 else ""

    text = (
        f"🏆 <b>Премия #{prize['id']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎉 <b>Категория:</b> {prize.get('season', 'Премия')}{rank_str}\n"
        f"💰 <b>Размер премии:</b> +{format_rubles(amount)}\n"
        f"📅 <b>Дата выплат:</b> {prize.get('created_at') or prize.get('date', '—')}\n"
        f"📝 <b>Повод / Поздравление:</b>\n<i>{prize.get('congratulations') or prize.get('reason', '—')}</i>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━"
    )

    await render_target(callback, text, prize_detail_keyboard(page))

@dp.callback_query(F.data == "salary_sheet")
async def salary_sheet_menu(callback: types.CallbackQuery):
    await render_target(
        callback,
        "💰 <b>Расчётные листы</b>\n\nВыберите расчетный период для вывода финансовой отчетности:",
        salary_period_keyboard()
    )

@dp.callback_query(F.data.startswith("salary_period:"))
async def salary_period(callback: types.CallbackQuery):
    period_type = callback.data.split(":")[1]
    telegram_id = str(callback.from_user.id)

    shifts = await fetch_shifts(telegram_id)
    fines = await fetch_fines(telegram_id)
    prizes = await fetch_prizes(telegram_id)

    if not shifts and not prizes:
        await render_target(
            callback,
            "❌ <b>Данные не найдены</b>\n\nЗа выбранный период рабочие смены и начисления отсутствуют.",
            back_keyboard("salary_sheet")
        )
        return

    text = build_salary_sheet(shifts, fines, prizes, period_type)
    await render_target(callback, text, back_keyboard("salary_sheet"))

@dp.callback_query(F.data == "update_timezone_gps")
async def ask_for_location(callback: types.CallbackQuery):
    await callback.message.answer(
        "📍 <b>Определение часового пояса</b>\n\n"
        "Нажмите кнопку ниже на клавиатуре смартфона, чтобы передать геопозицию. "
        "Бот определит ваш часовой пояс автоматически.",
        parse_mode="HTML",
        reply_markup=request_location_keyboard()
    )
    await callback.answer()

@dp.message(F.location)
async def handle_user_location(message: types.Message):
    lat = message.location.latitude
    lon = message.location.longitude

    status_msg = await message.answer("🔄 <i>Вычисляю часовой пояс по вашим координатам...</i>", parse_mode="HTML")
    
    detected_tz = await get_timezone_by_coords(lat, lon)
    
    if not detected_tz:
        await status_msg.edit_text(
            "❌ <b>Не удалось определить часовой пояс.</b>\n"
            "Пожалуйста, попробуйте позже или выполните вход на сайт для автосинхронизации.",
            parse_mode="HTML"
        )
        return

    success = await update_profile_timezone(str(message.from_user.id), detected_tz)
    
    if success:
        await status_msg.edit_text(
            "✅ <b>Часовой пояс успешно обновлен!</b>\n"
            f"Установлен регион: <code>{detected_tz}</code>\n\n"
            "Все временные метки в расчётах и сменах переведены на ваше местное время.",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard()
        )
    else:
        await status_msg.edit_text(
            "❌ Ошибка сохранения данных профиля на сервере.",
            parse_mode="HTML"
        )

async def main():
    logger.info("Бот успешно инициализирован и запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())