# File: max_bot/bot.py
import asyncio
import aiohttp
import os
from math import ceil
import ssl      
import certifi  
from typing import Optional, Any

from certs_loader import init_russian_certs

init_russian_certs()

# === ГЛОБАЛЬНЫЙ КЭШ SSL И ПОСТОЯННОЙ СЕССИИ (KEEP-ALIVE) ===
_ssl_context_cache = None
_shared_session = None

def get_ssl_context():
    """Возвращает кэшированный SSL-контекст (считывает диск только один раз)."""
    global _ssl_context_cache
    if _ssl_context_cache is None:
        combined_pem = "/tmp/combined_ca_certs.pem"
        if os.path.exists(combined_pem):
            _ssl_context_cache = ssl.create_default_context(cafile=combined_pem)
        else:
            _ssl_context_cache = ssl.create_default_context(cafile=certifi.where())
    return _ssl_context_cache

def get_session() -> aiohttp.ClientSession:
    """Возвращает постоянную сессию (Keep-Alive) для мгновенной отправки сообщений."""
    global _shared_session
    if _shared_session is None or _shared_session.closed:
        connector = aiohttp.TCPConnector(ssl=get_ssl_context())
        _shared_session = aiohttp.ClientSession(connector=connector)
    return _shared_session

async def close_session() -> None:
    """Закрытие сессий при остановке приложения (для чистоты ресурсов)."""
    global _shared_session
    if _shared_session and not _shared_session.closed:
        await _shared_session.close()
    try:
        from max_utils import close_backend_session
        await close_backend_session()
    except Exception:
        pass

# ==========================================================

from max_config import MAX_TOKEN, BACKEND_URL, BOT_INTERNAL_KEY, logger, SHIFTS_PER_PAGE, MAX_API_URL, REUSE_TELEGRAM_ENDPOINTS
from max_utils import (
    fetch_profile, fetch_shifts, fetch_fines, format_profile, safe_value,
    get_months_from_shifts, filter_shifts_by_month, month_label, format_shift_details,
    build_salary_sheet, get_timezone_by_coords, update_profile_timezone,
    verify_contact_hash, extract_phone_from_vcf, fetch_profile_by_phone, bind_max_id_by_phone,
    get_backend_session
)
from max_keyboards import (
    main_menu_keyboard, site_keyboard, bind_keyboard, back_keyboard,
    profile_keyboard, months_keyboard, shift_detail_keyboard, shifts_list_keyboard,
    salary_period_keyboard, fines_list_keyboard, fine_detail_keyboard, request_auth_keyboard,
    request_location_keyboard
)

async def send_message_async(user_id: int, text: str, attachments: list = None) -> dict:
    """Асинхронная отправка НОВОГО сообщения через постоянную сессию."""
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
    """
    Универсальная функция: редактирует существующее сообщение через постоянную сессию (если передан mid),
    иначе отправляет новое сообщение.
    """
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
    """Асинхронный опрос обновлений (Long Polling)."""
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

    await send_or_edit_message_async(user_id, format_profile(profile), profile_keyboard(), mid)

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

    await send_or_edit_message_async(
        user_id,
        text,
        fines_list_keyboard(page_items, page, total_pages),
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
    fine = next((f for f in fines if f["id"] == fine_id), None)

    if not fine:
        await send_or_edit_message_async(user_id, "❌ Штраф не найден в системе.", None, mid)
        return

    amount = int(fine.get("amount", 0))
    text = (
        f"💸 <b>Штраф #{fine['id']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Сумма удержания:</b> {amount:,} ₽\n"
        f"📅 <b>Дата начисления:</b> {fine['created_at']}\n"
        f"📝 <b>Причина:</b> <i>{fine['reason']}</i>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        "📌 <b>Детализация привязки:</b>\n"
    )
    if fine.get("shift_id"):
        text += (
            f"• Тип: Смена на ПВЗ\n"
            f"• Пункт: {fine['pvz_name']}\n"
            f"• Смена от: {fine['shift_date']}\n"
        )
    else:
        text += "• Тип: Начислено вне рабочей смены\n"
    text += "━━━━━━━━━━━━━━━━━━━"

    await send_or_edit_message_async(user_id, text, fine_detail_keyboard(page), mid)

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

    if not shifts:
        await send_or_edit_message_async(
            user_id,
            "❌ <b>Данные не найдены</b>\n\nЗа выбранный период рабочие смены в системе отсутствуют.",
            back_keyboard("salary_sheet"),
            mid
        )
        return

    text = build_salary_sheet(shifts, fines, period_type)
    await send_or_edit_message_async(user_id, text, back_keyboard("salary_sheet"), mid)

async def process_binding(user_id: int, token: str, mid: str = None) -> None:
    headers = {"X-Bot-Key": BOT_INTERNAL_KEY} if BOT_INTERNAL_KEY else {}
    timeout = aiohttp.ClientTimeout(total=12)

    if REUSE_TELEGRAM_ENDPOINTS:
        route = "telegram-bind"
        payload = {"token": token, "telegram_id": str(user_id)}
    else:
        route = "max-bind"
        payload = {"token": token, "max_id": str(user_id)}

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
                error_detail = f"Неизвестная ошибка на сервере (код {response.status})"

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
    """Обработка события первого запуска бота или перехода по диплинку."""
    user_id = update.get("user_id") or update.get("user", {}).get("user_id") or update.get("chat_id")
    payload = update.get("payload")

    if not user_id:
        return

    if payload:
        token = str(payload).strip()
        
        # Если перешли с формы входа/регистрации на сайте
        if token.startswith("login_"):
            session_token = token.replace("login_", "")
            session = get_backend_session()
            try:
                # Связываем сессию на сайте с max_id пользователя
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

        # Иначе — обычная привязка по токену confirm_bind
        await send_message_async(
            user_id,
            "Вы перешли по защищенной ссылке авторизации с сайта.\n\n"
            "Нажмите кнопку ниже, чтобы подтвердить привязку MAX к вашей учетной записи.",
            bind_keyboard(token)
        )
    else:
        await show_start_screen(user_id)

# === ОБРАБОТЧИКИ СОБЫТИЙ ===

async def process_message(message: dict) -> None:
    sender = message.get("sender", {})
    if sender.get("is_bot"):
        return

    user_id = sender.get("user_id")
    if not user_id:
        return

    attachments = message.get("attachments", []) or message.get("body", {}).get("attachments", []) or []
    for attach in attachments:
        if attach.get("type") == "location":
            payload = attach.get("payload", {})
            lat = payload.get("latitude")
            lon = payload.get("longitude")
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
            vcf_info = payload.get("vcf_info")
            received_hash = payload.get("hash")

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

            # Отправляем быстрое промежуточное сообщение в чат
            await send_message_async(user_id, "🔄 <i>Проверяю данные и отправляю номер телефона на сайт...</i>")

            # Логируем отправку запроса
            logger.info(f"[BOT CONTACT] Отправка контакта на бэкенд. Телефон: {phone}, User ID: {user_id}")
            
            res_data = await bind_max_id_by_phone(phone, str(user_id))
            
            # Логируем полученный ответ
            logger.info(f"[BOT CONTACT] Результат от бэкенда: {res_data}")

            if res_data:
                # Если утилита вернула True (старый код utils), логируем это предупреждение
                if isinstance(res_data, bool):
                    logger.warning("[BOT CONTACT] ВНИМАНИЕ: max_utils.py всё ещё возвращает bool, а не dict!")
                    await send_message_async(user_id, "❌ Ошибка: утилиты бота не обновились на сервере.")
                    return

                status = res_data.get("status")
                logger.info(f"[BOT CONTACT] Обработка статуса сессии: {status}")
                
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
                        # Обычная привязка по кнопке из бота (просто /start без активного сеанса на сайте)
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
                    logger.warning(f"[BOT CONTACT] Получен неизвестный статус: {status}")
                    await send_message_async(user_id, f"❌ Неизвестный ответ бэкенда (статус: {status}).")
            else:
                logger.error("[BOT CONTACT] Запрос к бэкенду вернул пустой ответ (None).")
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

    elif text.lower() == "/profile":
        await show_profile(user_id)

    elif text.lower() == "/shifts":
        await show_months_menu(user_id)

    elif text.lower() == "/fines":
        await show_fines_list(user_id, 0)

async def process_callback(callback: dict, mid: str = None) -> None:
    payload = callback.get("payload", "")
    user_id = (
        callback.get("user", {}).get("user_id") 
        or callback.get("user_id") 
        or callback.get("chat_id")
    )
    if not user_id or not payload:
        return

    if payload == "my_profile":
        await show_profile(user_id, mid)
    elif payload == "my_shifts":
        await show_months_menu(user_id, mid)
    elif payload == "my_fines":
        await show_fines_list(user_id, 0, mid)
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
            page = int(page_str)
        except ValueError:
            return
        await show_month_shifts(user_id, month, page, mid)
    elif payload.startswith("fines_page:"):
        try:
            page = int(payload.split(":")[1])
        except ValueError:
            return
        await show_fines_list(user_id, page, mid)
    elif payload.startswith("confirm_bind:"):
        token = payload.split(":", 1)[1]
        await process_binding(user_id, token, mid)
    elif payload.startswith("shift_detail:"):
        try:
            _, shift_id, month, page = payload.split(":")
            page = int(page)
        except ValueError:
            return
        await show_shift_detail(user_id, shift_id, month, page, mid)
    elif payload.startswith("fine_detail:"):
        try:
            _, fine_id_str, page_str = payload.split(":")
            fine_id = int(fine_id_str)
            page = int(page_str)
        except ValueError:
            return
        await show_fine_detail(user_id, fine_id, page, mid)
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
                    logger.info(f"[RAW UPDATE] Получено событие типа: {update_type}")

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