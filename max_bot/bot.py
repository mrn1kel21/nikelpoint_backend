import asyncio
import aiohttp
import os
from math import ceil
import ssl      
import certifi  
from typing import Optional, Any

from certs_loader import init_russian_certs

init_russian_certs()

_ssl_context_cache = None
_shared_session = None

def get_ssl_context():
    global _ssl_context_cache
    if _ssl_context_cache is None:
        combined_pem = "/tmp/combined_ca_certs.pem"
        if os.path.exists(combined_pem):
            _ssl_context_cache = ssl.create_default_context(cafile=combined_pem)
        else:
            _ssl_context_cache = ssl.create_default_context(cafile=certifi.where())
    return _ssl_context_cache

def get_session() -> aiohttp.ClientSession:
    global _shared_session
    if _shared_session is None or _shared_session.closed:
        connector = aiohttp.TCPConnector(ssl=get_ssl_context())
        _shared_session = aiohttp.ClientSession(connector=connector)
    return _shared_session

async def close_session() -> None:
    global _shared_session
    if _shared_session and not _shared_session.closed:
        await _shared_session.close()
    try:
        from max_utils import close_backend_session
        await close_backend_session()
    except Exception:
        pass

from max_config import (
    MAX_TOKEN, BACKEND_URL, BOT_INTERNAL_KEY, logger, SHIFTS_PER_PAGE,
    FINES_PER_PAGE, PRIZES_PER_PAGE, MAX_API_URL, REUSE_TELEGRAM_ENDPOINTS
)
from max_utils import (
    fetch_profile, fetch_shifts, fetch_fines, fetch_prizes, format_profile, safe_value,
    get_months_from_shifts, filter_shifts_by_month, month_label, format_shift_details,
    build_salary_sheet, get_timezone_by_coords, update_profile_timezone,
    verify_contact_hash, extract_phone_from_vcf, bind_max_id_by_phone,
    get_backend_session, format_rubles
)
from max_keyboards import (
    main_menu_keyboard, site_keyboard, bind_keyboard, back_keyboard,
    profile_keyboard, months_keyboard, shift_detail_keyboard, shifts_list_keyboard,
    salary_period_keyboard, fines_list_keyboard, fine_detail_keyboard,
    prizes_list_keyboard, prize_detail_keyboard, request_auth_keyboard,
    request_location_keyboard
)

async def send_message_async(user_id: int, text: str, attachments: list = None) -> dict:
    url = f"{MAX_API_URL}/messages"
    params = {"user_id": user_id}
    headers = {
        "Authorization": MAX_TOKEN,
        "Content-Type": "application/json"
    }
    data = {
        "text": text,
        "format": "html"
    }
    if attachments is not None:
        data["attachments"] = attachments

    session = get_session()
    try:
        async with session.post(url, headers=headers, params=params, json=data) as resp:
            if resp.status >= 400:
                text_err = await resp.text()
                logger.error(f"MAX API Error {resp.status}: {text_err}")
            return await resp.json()
    except Exception as e:
        logger.error(f"Error sending MAX message: {e}")
        return {}

async def send_or_edit_message_async(user_id: int, text: str, attachments: list = None, mid: str = None) -> dict:
    if not mid:
        return await send_message_async(user_id, text, attachments)

    url = f"{MAX_API_URL}/messages"
    params = {
        "user_id": user_id,
        "message_id": mid
    }
    headers = {
        "Authorization": MAX_TOKEN,
        "Content-Type": "application/json"
    }
    
    data = {
        "text": text,
        "format": "html",
        "attachments": attachments if attachments is not None else []
    }

    session = get_session()
    try:
        async with session.put(url, headers=headers, params=params, json=data) as resp:
            if resp.status < 400:
                return await resp.json()
            
            text_err = await resp.text()
            logger.error(f"MAX API Edit Error {resp.status}: {text_err}")
            return await send_message_async(user_id, text, attachments)
    except Exception as e:
        logger.error(f"Error in send_or_edit_message_async: {e}")
        return await send_message_async(user_id, text, attachments)

async def get_updates_async() -> dict:
    url = f"{MAX_API_URL}/updates"
    headers = {
        "Authorization": MAX_TOKEN,
        "Content-Type": "application/json"
    }
    session = get_session()
    try:
        async with session.get(url, headers=headers) as resp:
            if resp.status == 200:
                return await resp.json()
    except Exception as e:
        logger.error(f"Error fetching MAX updates: {e}")
    return {}

async def show_start_screen(user_id: int, mid: str = None) -> None:
    profile = await fetch_profile(str(user_id))

    if profile:
        text = f"👋 Добро пожаловать, <b>{safe_value(profile.get('full_name'))}</b>!\n\nВаш аккаунт успешно подключен к платформе NikelPoint."
        await send_or_edit_message_async(user_id, text, main_menu_keyboard(), mid)
    else:
        text = (
            "❌ <b>Ваш аккаунт в MAX еще не привязан к системе.</b>\n\n"
            "Вы можете поделиться вашим подтвержденным номером в MAX с помощью кнопки ниже для быстрого входа, "
            "либо пройти авторизацию через личный кабинет на сайте."
        )
        await send_or_edit_message_async(user_id, text, request_auth_keyboard(), mid)

async def show_profile(user_id: int, mid: str = None) -> None:
    profile = await fetch_profile(str(user_id))

    if not profile:
        text = "❌ <b>Профиль не найден</b>\n\nПожалуйста, выполните вход по номеру телефона или привяжите мессенджер на сайте."
        await send_or_edit_message_async(user_id, text, site_keyboard(), mid)
        return

    prizes = await fetch_prizes(str(user_id))
    prizes_count = len(prizes) if prizes else len(profile.get("seasonal_prizes", []))

    await send_or_edit_message_async(user_id, format_profile(profile, prizes_count=prizes_count), profile_keyboard(), mid)

async def show_months_menu(user_id: int, mid: str = None) -> None:
    shifts = await fetch_shifts(str(user_id))

    if not shifts:
        text = "📅 <b>История смен</b>\n\nУ вас пока нет зарегистрированных рабочих смен."
        await send_or_edit_message_async(user_id, text, back_keyboard(), mid)
        return

    months = get_months_from_shifts(shifts)

    if not months:
        text = "📅 <b>История смен</b>\n\nНе удалось сегментировать данные по календарным месяцам."
        await send_or_edit_message_async(user_id, text, back_keyboard(), mid)
        return

    text = "📅 <b>Выберите календарный период:</b>\n\nВыберите интересующий вас месяц из списка ниже:"
    await send_or_edit_message_async(user_id, text, months_keyboard(months), mid)

async def show_month_shifts(user_id: int, month: str, page: int = 0, mid: str = None) -> None:
    shifts = await fetch_shifts(str(user_id))
    month_shifts = filter_shifts_by_month(shifts, month)

    if not month_shifts:
        text = f"📅 <b>{month_label(month)}</b>\n\nЗа выбранный период рабочие смены отсутствуют."
        await send_or_edit_message_async(user_id, text, back_keyboard("back_to_months"), mid)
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

    await send_or_edit_message_async(
        user_id,
        text,
        shifts_list_keyboard(page_items, month, page, total_pages),
        mid
    )

async def show_fines_list(user_id: int, page: int = 0, mid: str = None) -> None:
    fines = await fetch_fines(str(user_id))

    if not fines:
        text = "💸 <b>Ваши штрафы</b>\n\nВ системе отсутствуют зарегистрированные удержания."
        await send_or_edit_message_async(user_id, text, back_keyboard(), mid)
        return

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

    await send_or_edit_message_async(
        user_id,
        text,
        fines_list_keyboard(page_items, page, total_pages),
        mid
    )

async def show_prizes_list(user_id: int, page: int = 0, mid: str = None) -> None:
    prizes = await fetch_prizes(str(user_id))

    if not prizes:
        text = "🏆 <b>Ваши премии и поощрения</b>\n\nУ вас пока нет зафиксированных наград или премий."
        await send_or_edit_message_async(user_id, text, back_keyboard(), mid)
        return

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

    await send_or_edit_message_async(
        user_id,
        text,
        prizes_list_keyboard(page_items, page, total_pages),
        mid
    )

async def show_shift_detail(user_id: int, shift_id: str, month: str, page: int, mid: str = None) -> None:
    shifts = await fetch_shifts(str(user_id))
    shift = next((s for s in shifts if str(s["id"]) == shift_id), None)

    if not shift:
        await send_or_edit_message_async(user_id, "❌ Смена не найдена в базе данных.", None, mid)
        return

    await send_or_edit_message_async(user_id, format_shift_details(shift), shift_detail_keyboard(month, page), mid)

async def show_fine_detail(user_id: int, fine_id: int, page: int, mid: str = None) -> None:
    fines = await fetch_fines(str(user_id))
    fine = next((f for f in fines if str(f.get("id")) == str(fine_id)), None)

    if not fine:
        await send_or_edit_message_async(user_id, "❌ Штраф не найден в системе.", None, mid)
        return

    amount = float(fine.get("amount", 0) or fine.get("fine_amount", 0))
    text = (
        f"💸 <b>Штраф #{fine['id']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Сумма удержания:</b> {format_rubles(amount)}\n"
        f"📅 <b>Дата начисления:</b> {fine.get('created_at') or fine.get('date', '—')}\n"
        f"📝 <b>Причина:</b> <i>{fine.get('reason') or fine.get('fine_reason', '—')}</i>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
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
    text += "━━━━━━━━━━━━━━━━━━━"

    await send_or_edit_message_async(user_id, text, fine_detail_keyboard(page), mid)

async def show_prize_detail(user_id: int, prize_id: int, page: int, mid: str = None) -> None:
    prizes = await fetch_prizes(str(user_id))
    prize = next((p for p in prizes if str(p.get("id")) == str(prize_id)), None)

    if not prize:
        await send_or_edit_message_async(user_id, "❌ Премия не найдена в системе.", None, mid)
        return

    amount = float(prize.get("amount", 0))
    rank = prize.get("rank", 0)
    rank_str = f" (#{rank} место)" if rank > 0 else ""
    
    text = (
        f"🏆 <b>Премия #{prize['id']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        f"🎉 <b>Категория:</b> {prize.get('season', 'Премия')}{rank_str}\n"
        f"💰 <b>Размер премии:</b> +{format_rubles(amount)}\n"
        f"📅 <b>Дата выплат:</b> {prize.get('created_at') or prize.get('date', '—')}\n"
        f"📝 <b>Повод / Поздравление:</b>\n<i>{prize.get('congratulations') or prize.get('reason', '—')}</i>\n"
        "━━━━━━━━━━━━━━━━━━━"
    )

    await send_or_edit_message_async(user_id, text, prize_detail_keyboard(page), mid)

async def show_salary_sheet_menu(user_id: int, mid: str = None) -> None:
    await send_or_edit_message_async(
        user_id,
        "💰 <b>Расчётные листы</b>\n\nВыберите расчетный период для вывода финансовой отчетности:",
        salary_period_keyboard(),
        mid
    )

async def handle_salary_sheet(user_id: int, period_type: str, mid: str = None) -> None:
    shifts = await fetch_shifts(str(user_id))
    fines = await fetch_fines(str(user_id))
    prizes = await fetch_prizes(str(user_id))

    if not shifts and not prizes:
        await send_or_edit_message_async(
            user_id,
            "❌ <b>Данные не найдены</b>\n\nЗа выбранный период рабочие смены и начисления отсутствуют.",
            back_keyboard("salary_sheet"),
            mid
        )
        return

    text = build_salary_sheet(shifts, fines, prizes, period_type)
    await send_or_edit_message_async(user_id, text, back_keyboard("salary_sheet"), mid)

async def process_binding(user_id: int, token: str, mid: str = None) -> None:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    timeout = aiohttp.ClientTimeout(total=12)

    route = "telegram-bind" if REUSE_TELEGRAM_ENDPOINTS else "max-bind"
    payload = {"token": token, "telegram_id" if REUSE_TELEGRAM_ENDPOINTS else "max_id": str(user_id)}

    try:
        session = get_session()
        async with session.post(f"{BACKEND_URL}/auth/{route}", json=payload, headers=headers, timeout=timeout) as response:
            if response.status == 200:
                res_data = await response.json()
                name = safe_value(res_data.get("full_name"), "Сотрудник")
                await send_or_edit_message_async(
                    user_id,
                    "🎉 <b>Успешно!</b>\n\n"
                    f"Аккаунт сотрудника <b>{name}</b> привязан к вашему MAX.\n\n"
                    "Вы можете перейти в главное меню управления бота.",
                    main_menu_keyboard(),
                    mid
                )
                return
            try:
                error_data = await response.json()
                error_detail = safe_value(error_data.get("detail"), "Неизвестная ошибка")
            except Exception:
                error_detail = f"Ошибка на сервере (код {response.status})"

            await send_or_edit_message_async(
                user_id,
                f"❌ <b>Ошибка сопряжения аккаунта:</b>\n{error_detail}",
                back_keyboard(),
                mid
            )
    except Exception as exc:
        logger.error(f"process_binding error: {exc}")
        await send_or_edit_message_async(user_id, "❌ <b>Не удалось связаться с удаленным сервером.</b>", back_keyboard(), mid)

async def process_bot_started(update: dict) -> None:
    user_id = update.get("user_id") or update.get("user", {}).get("user_id") or update.get("chat_id")
    payload = update.get("payload")

    if not user_id: return

    if payload:
        token = str(payload).strip()
        if token.startswith("login_"):
            session_token = token.replace("login_", "")
            session = get_backend_session()
            try:
                await session.post(
                    f"{BACKEND_URL}/auth/max-login-associate",
                    json={"token": session_token, "max_id": str(user_id)},
                    headers={"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
                )
            except Exception as e:
                logger.error(f"Error associating max_id: {e}")
                
            await send_message_async(
                user_id,
                "👋 <b>Авторизация в NikelPoint</b>\n\n"
                "Для безопасного входа или завершения регистрации на сайте, нажмите кнопку ниже, чтобы поделиться вашим номером телефона.",
                request_auth_keyboard()
            )
            return

        await send_message_async(
            user_id,
            "Вы перешли по защищенной ссылке авторизации с сайта.\n\n"
            "Нажмите кнопку ниже, чтобы подтвердить привязку MAX к вашей учетной записи.",
            bind_keyboard(token)
        )
    else:
        await show_start_screen(user_id)

async def process_message(message: dict) -> None:
    sender = message.get("sender", {})
    if sender.get("is_bot"): return

    user_id = sender.get("user_id")
    if not user_id: return

    attachments = message.get("attachments", []) or message.get("body", {}).get("attachments", []) or []
    for attach in attachments:
        if attach.get("type") == "location":
            payload = attach.get("payload", {})
            lat, lon = payload.get("latitude"), payload.get("longitude")
            if lat is None or lon is None:
                await send_message_async(user_id, "❌ Не удалось считать GPS координаты.")
                return

            await send_message_async(user_id, "🔄 <i>Вычисляю часовой пояс по вашим координатам...</i>")
            detected_tz = await get_timezone_by_coords(lat, lon)
            if not detected_tz:
                await send_message_async(user_id, "❌ Не удалось определить часовой пояс по координатам.")
                return

            success = await update_profile_timezone(str(user_id), detected_tz)
            if success:
                await send_message_async(
                    user_id,
                    "✅ <b>Часовой пояс успешно обновлен!</b>\n"
                    f"Установлен регион: <code>{detected_tz}</code>\n\n"
                    "Все временные метки переведены на ваше местное время.",
                    main_menu_keyboard()
                )
            else:
                await send_message_async(user_id, "❌ Ошибка сохранения данных на сервере.")
            return

        elif attach.get("type") == "contact":
            payload = attach.get("payload", {})
            vcf_info, received_hash = payload.get("vcf_info"), payload.get("hash")

            if not vcf_info or not received_hash:
                await send_message_async(user_id, "❌ Передан некорректный формат контакта.")
                return

            if not verify_contact_hash(MAX_TOKEN, vcf_info, received_hash):
                await send_message_async(user_id, "❌ Ошибка безопасности: телефонный номер не верифицирован.")
                return

            phone = extract_phone_from_vcf(vcf_info)
            if not phone:
                await send_message_async(user_id, "❌ Не удалось распознать номер телефона.")
                return

            await send_message_async(user_id, "🔄 <i>Проверяю данные и отправляю номер телефона на сайт...</i>")
            res_data = await bind_max_id_by_phone(phone, str(user_id))

            if res_data:
                status = res_data.get("status")
                if status == "ok":
                    name = res_data.get("full_name", "Сотрудник")
                    session_active = res_data.get("session_active", False)
                    
                    if session_active:
                        token = res_data.get("token")
                        from max_config import SITE_URL
                        login_link = f"{SITE_URL}?max_login_token={token}" if token else SITE_URL
                        
                        from max_keyboards import make_inline_keyboard
                        login_keyboard = make_inline_keyboard([
                            [{"type": "link", "text": "🌐 Вернуться на сайт", "url": login_link}]
                        ])
                        
                        await send_message_async(
                            user_id,
                            f"🎉 <b>Вы успешно вошли на сайт!</b>\n\n"
                            f"Авторизация для сотрудника <b>{name}</b> подтверждена.\n"
                            f"Вы можете вернуться на открытую вкладку браузера или нажать на кнопку ниже для быстрого перехода на сайт.",
                            login_keyboard
                        )
                    else:
                        await send_message_async(
                            user_id,
                            f"🎉 <b>Успешно!</b>\n\n"
                            f"Аккаунт сотрудника <b>{name}</b> привязан к вашему MAX.",
                            main_menu_keyboard()
                        )
                elif status == "register":
                    token = res_data.get("token")
                    from max_config import SITE_URL
                    reg_link = f"{SITE_URL}?max_login_token={token}" if token else SITE_URL
                    
                    from max_keyboards import make_inline_keyboard
                    reg_keyboard = make_inline_keyboard([
                        [{"type": "link", "text": "📝 Завершить регистрацию", "url": reg_link}]
                    ])
                    
                    await send_message_async(
                        user_id,
                        "✅ <b>Номер телефона отправлен!</b>\n\n"
                        "Вы еще не зарегистрированы в системе NikelPoint.\n\n"
                        "Нажмите на кнопку ниже, чтобы открыть страницу регистрации на вашем устройстве — "
                        "телефон и ваш MAX ID будут заполнены автоматически.",
                        reg_keyboard
                    )
                else:
                    await send_message_async(user_id, f"❌ Неизвестный ответ бэкенда.")
            else:
                await send_message_async(user_id, "❌ Не удалось связать аккаунт на сервере.")
            return

    text = message.get("body", {}).get("text", "").strip()
    parts = text.split(maxsplit=1)

    if parts and parts[0].lower() in ["/start", "старт"]:
        if len(parts) >= 2:
            token = parts[1].strip()
            if token.startswith("login_"):
                session_token = token.replace("login_", "")
                session = get_backend_session()
                try:
                    await session.post(
                        f"{BACKEND_URL}/auth/max-login-associate",
                        json={"token": session_token, "max_id": str(user_id)},
                        headers={"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
                    )
                except Exception as e:
                    logger.error(f"Error associating max_id: {e}")
                    
                await send_message_async(
                    user_id,
                    "👋 <b>Авторизация в NikelPoint</b>\n\n"
                    "Для безопасного входа или завершения регистрации на сайте, нажмите кнопку ниже, чтобы поделиться вашим номером телефона.",
                    request_auth_keyboard()
                )
                return

            await send_message_async(
                user_id,
                "Вы перешли по защищенной ссылке авторизации с сайта.\n\n"
                "Нажмите кнопку ниже, чтобы подтвердить привязку MAX к вашей учетной записи.",
                bind_keyboard(token)
            )
            return
        await show_start_screen(user_id)
        return

    elif text.lower() in ["/profile", "профиль"]:
        await show_profile(user_id)

    elif text.lower() in ["/shifts", "смены"]:
        await show_months_menu(user_id)

    elif text.lower() in ["/fines", "штрафы"]:
        await show_fines_list(user_id, 0)

    elif text.lower() in ["/prizes", "премии", "награды"]:
        await show_prizes_list(user_id, 0)

async def process_callback(callback: dict, mid: str = None) -> None:
    payload = callback.get("payload", "")
    user_id = callback.get("user", {}).get("user_id") or callback.get("user_id") or callback.get("chat_id")
    if not user_id or not payload: return

    if payload == "my_profile":
        await show_profile(user_id, mid)
    elif payload == "my_shifts":
        await show_months_menu(user_id, mid)
    elif payload == "my_fines":
        await show_fines_list(user_id, 0, mid)
    elif payload == "my_prizes":
        await show_prizes_list(user_id, 0, mid)
    elif payload == "salary_sheet":
        await show_salary_sheet_menu(user_id, mid)
    elif payload == "back_to_start":
        await show_start_screen(user_id, mid)
    elif payload == "back_to_months":
        await show_months_menu(user_id, mid)
    elif payload.startswith("shifts_month:"):
        month = payload.split(":", 1)[1]
        await show_month_shifts(user_id, month, 0, mid)
    elif payload.startswith("shifts_page:"):
        try:
            _, month, page_str = payload.split(":")
            await show_month_shifts(user_id, month, int(page_str), mid)
        except ValueError: pass
    elif payload.startswith("fines_page:"):
        try:
            await show_fines_list(user_id, int(payload.split(":")[1]), mid)
        except ValueError: pass
    elif payload.startswith("prizes_page:"):
        try:
            await show_prizes_list(user_id, int(payload.split(":")[1]), mid)
        except ValueError: pass
    elif payload.startswith("confirm_bind:"):
        token = payload.split(":", 1)[1]
        await process_binding(user_id, token, mid)
    elif payload.startswith("shift_detail:"):
        try:
            _, shift_id, month, page = payload.split(":")
            await show_shift_detail(user_id, shift_id, month, int(page), mid)
        except ValueError: pass
    elif payload.startswith("fine_detail:"):
        try:
            _, fine_id_str, page_str = payload.split(":")
            await show_fine_detail(user_id, int(fine_id_str), int(page_str), mid)
        except ValueError: pass
    elif payload.startswith("prize_detail:"):
        try:
            _, prize_id_str, page_str = payload.split(":")
            await show_prize_detail(user_id, int(prize_id_str), int(page_str), mid)
        except ValueError: pass
    elif payload.startswith("salary_period:"):
        period_type = payload.split(":")[1]
        await handle_salary_sheet(user_id, period_type, mid)

async def run_loop() -> None:
    logger.info("MAX-бот успешно инициализирован и запущен в режиме опроса...")
    while True:
        try:
            data = await get_updates_async()
            updates = data.get("updates", [])
            
            if updates:
                for update in updates:
                    update_type = update.get("update_type")
                    if update_type == "bot_started":
                        await process_bot_started(update)
                    elif "callback" in update or update_type in ("callback", "callback_query", "message_callback"):
                        callback_data = update.get("callback") or update
                        mid = update.get("message", {}).get("body", {}).get("mid")
                        await process_callback(callback_data, mid)
                    elif "message" in update or update_type == "message_created":
                        message_data = update.get("message") or update
                        await process_message(message_data)
                
                await asyncio.sleep(0.1)
            else:
                await asyncio.sleep(0.5)
        except Exception as e:
            logger.error(f"Error in main polling loop: {e}")
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(run_loop())