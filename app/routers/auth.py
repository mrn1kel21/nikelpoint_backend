import asyncio
import os
import re
import uuid
import random
import hmac
from datetime import timedelta, datetime, timezone
from typing import Literal
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Form, File, UploadFile, Query, Header
from fastapi.responses import HTMLResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import (
    ACCESS_TOKEN_EXPIRE_MINUTES, ADMIN_USERNAME, ADMIN_PASSWORD, ADMIN_TOKEN_EXPIRE,
    YANDEX_CLIENT_ID, YANDEX_CLIENT_SECRET, YANDEX_CLIENT_ID_ANDROID, YANDEX_CLIENT_SECRET_ANDROID,
    TELEGRAM_CLIENT_ID, TELEGRAM_CLIENT_ID_ANDROID, validate_file
)
from app.core.limiter import limiter
from app.core.database import get_db, save_obj, get_or_404
from app.core.security import (
    hash_password_async, verify_password_async, create_access_token, create_refresh_token,
    decode_token, get_current_user, get_current_admin, tg_guard, now_utc
)
from app.models.user import User, RefreshToken, PasswordResetToken, MaxAuthSession, UserBiometric
from app.models.shift import Shift
from app.models.common import StandaloneFine, SeasonalPrize
from app.schemas.auth import (
    TokenResponse, LoginRequest, AdminLoginRequest, VerifyPinRequest, SetPinCodeRequest,
    SendPinResetCodeRequest, ResetPinCodeRequest, SendCodeRequest, VerifyCodeRequest,
    RequestResetRequest, ResetPasswordRequest, TelegramBindRequest, TelegramMobileLoginRequest,
    TelegramMobileBindRequest, MaxBindRequest, MaxBindPhoneRequest, MaxAssociateRequest,
    WebAuthnRegisterVerifyRequest, WebAuthnLoginVerifyRequest, OAuthLoginRequest, VkBindRequest,
    VkMobileBindRequest, VkMobileLoginRequest, YandexBindRequest, YandexMobileBindRequest, YandexMobileLoginRequest,
    AdminDocumentAccessRequest
)
from app.schemas.user import UserOut, UpdateTimezoneRequest
from app.services.telegram import (
    upload_registration_docs_to_telegram, verify_telegram_id_token, exchange_vk_code_for_user_info, exchange_telegram_code_for_user_info, file_url
)
from app.services.email import send_email_via_mailersend
from app.services.push import add_notification
from app.services.shift_tasks import get_safe_tz
from app.services.ip_timezone import get_timezone_from_ip
from app.routers.users import fetch_users_with_stats
from max_bot.bot import process_bot_started, process_callback, process_message

router = APIRouter(tags=["Auth"])

def normalize_ru_phone(raw_phone: str) -> str:
    """Приводит номер телефона РФ к единому формату: 7XXXXXXXXXX."""
    digits = re.sub(r"\D", "", raw_phone or "")
    if len(digits) == 11 and digits.startswith("8"):
        return "7" + digits[1:]
    if len(digits) == 10 and digits.startswith("9"):
        return "7" + digits
    return digits


def mask_email(email: str | None) -> str:
    """Маскирует email для безопасного отображения в UI (напр., iv***v@gmail.com)."""
    if not email or "@" not in email:
        return ""
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        masked_name = name[0] + "***"
    elif len(name) <= 4:
        masked_name = name[0] + "***" + name[-1]
    else:
        masked_name = name[:2] + "***" + name[-1]
    return f"{masked_name}@{domain}"

# --- ВСПОМОГАТЕЛЬНЫЙ МЕТОД ЯНДЕКС ID ---

async def exchange_yandex_code_for_user_info(
    code: str | None = None,
    access_token: str | None = None,
    redirect_uri: str | None = None,
    is_mobile: bool = False
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Обменивает code/access_token на данные профиля согласно документации Яндекс ID.
    Для Android использует YANDEX_CLIENT_ID_ANDROID и YANDEX_CLIENT_SECRET_ANDROID.
    Для Веб использует YANDEX_CLIENT_ID и YANDEX_CLIENT_SECRET.
    Возвращает: (yandex_id, default_email, full_name, avatar_url)
    """
    client_id = YANDEX_CLIENT_ID_ANDROID if is_mobile else YANDEX_CLIENT_ID
    client_secret = YANDEX_CLIENT_SECRET_ANDROID if is_mobile else YANDEX_CLIENT_SECRET

    token_val = access_token

    if code and not token_val:
        # Формируем список вариантов redirect_uri для гарантированного обмена токена
        redirect_candidates = []
        if redirect_uri:
            # Приоритетно берем ровно то, что прислал клиент
            redirect_candidates.append(redirect_uri.rstrip('/'))
            redirect_candidates.append(f"{redirect_uri.rstrip('/')}/")
        
        redirect_candidates.extend([
            "https://mrnikel.ru",
            "https://api.mrnikel.ru",
            "https://oauth.yandex.ru/verification_code"
        ])

        seen = set()
        unique_redirects = [r for r in redirect_candidates if not (r in seen or seen.add(r))]

        async with httpx.AsyncClient(timeout=10.0) as client:
            for r_uri in unique_redirects:
                payload = {
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": r_uri,
                }
                token_res = await client.post("https://oauth.yandex.ru/token", data=payload)
                if token_res.is_success:
                    token_val = token_res.json().get("access_token")
                    break
                else:
                    print(f"[YANDEX OAUTH] Exchange failed with redirect_uri='{r_uri}': {token_res.status_code} - {token_res.text}")

    if not token_val:
        return None, None, None, None

    async with httpx.AsyncClient(timeout=10.0) as client:
        prof_res = await client.get("https://login.yandex.ru/info", headers={"Authorization": f"OAuth {token_val}"})
        if prof_res.is_success:
            prof = prof_res.json()
            target_uid = str(prof.get("id"))
            emails = prof.get("emails") or []
            target_email = prof.get("default_email") or (emails[0] if emails else None)
            first_name = prof.get("first_name", "")
            last_name = prof.get("last_name", "")
            full_name = prof.get("real_name") or prof.get("display_name") or f"{first_name} {last_name}".strip()
            avatar_id = prof.get("default_avatar_id")
            avatar_url = f"https://avatars.yandex.net/get-yapic/{avatar_id}/islands-200" if avatar_id else None
            return target_uid, target_email, full_name, avatar_url
        else:
            print(f"[YANDEX INFO ERROR] Failed: {prof_res.status_code} - {prof_res.text}")

    return None, None, None, None


# --- РЕГИСТРАЦИЯ И ВХОД ПО ЛОГИНУ/ПАРОЛЮ ---

@router.post("/auth/register", response_model=UserOut, status_code=201)
async def register(
    request: Request,
    login: str = Form(...), email: str = Form(...), password: str = Form(None),
    full_name: str = Form(...), phone: str = Form(...), birth_date: str = Form(...), 
    address: str = Form(...), bank_name: str = Form(...), card_number: str = Form(...), 
    passport: UploadFile = File(...), registration: UploadFile = File(...), 
    inn: UploadFile = File(...), snils: UploadFile = File(...),
    yandex_id: str | None = Form(None), telegram_id: str | None = Form(None),
    google_id: str | None = Form(None), mailru_id: str | None = Form(None),
    vk_id: str | None = Form(None), max_id: str | None = Form(None),
    pin_code: str | None = Form(None), timezone: str = Form("Europe/Moscow"),
    db: Session = Depends(get_db)
):
    clean_login = login.strip()
    clean_email = email.strip().lower()
    
    if db.scalar(select(User).where((User.login == clean_login) | (User.email == clean_email))): 
        raise HTTPException(400, "Логин или email уже заняты")

    await validate_file(passport)
    await validate_file(registration)
    await validate_file(inn)
    await validate_file(snils)

    phone_clean, card_clean = re.sub(r"\D", "", phone), re.sub(r"\D", "", card_number)
    p_hash = await hash_password_async(password) if password else ""
    pin_hash = await hash_password_async(pin_code.strip()) if pin_code and pin_code.strip() else None
    is_verified = bool(google_id or mailru_id or yandex_id or vk_id)
        
    detected_timezone = await get_timezone_from_ip(request)
    u = User(
        login=clean_login, email=clean_email, password_hash=p_hash, pin_code_hash=pin_hash,
        full_name=full_name.strip(), phone=phone_clean, birth_date=birth_date.strip(),
        address=address.strip(), bank_name=bank_name.strip(), card_number=card_clean,
        yandex_id=yandex_id, telegram_id=telegram_id, google_id=google_id, mailru_id=mailru_id,
        vk_id=vk_id, max_id=max_id, is_email_verified=is_verified, timezone=detected_timezone or timezone,
        passport_path="", registration_path="", inn_path="", snils_path=""
    )
    u = save_obj(db, u)
    
    try:
        paths = await upload_registration_docs_to_telegram(
            user_id=u.id, login=u.login, full_name=u.full_name,
            passport=passport, registration=registration, inn=inn, snils=snils
        )
    except Exception as e:
        db.delete(u)
        db.commit()
        raise HTTPException(500, f"Ошибка загрузки документов: {e}")

    u.passport_path, u.registration_path, u.inn_path, u.snils_path = paths[0], paths[1], paths[2], paths[3]
    db.commit()
    db.refresh(u)
    return u

@router.post("/auth/login", response_model=TokenResponse)
@limiter.limit("10/minute")
async def login(request: Request, data: LoginRequest, db: Session = Depends(get_db)):
    u = db.scalar(select(User).where((User.login == data.login) | (User.email == data.login.lower())))
    if not u or not u.password_hash or not await verify_password_async(data.password, u.password_hash):
        raise HTTPException(401, "Неверные данные")

    detected_timezone = await get_timezone_from_ip(request)
    if detected_timezone and detected_timezone != u.timezone:
        u.timezone = detected_timezone
        db.commit()
        
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@router.post("/auth/refresh", response_model=TokenResponse)
def refresh_token(refresh_token: str = Form(...), db: Session = Depends(get_db)):
    payload = decode_token(refresh_token)
    if payload.get("typ") != "refresh": raise HTTPException(401, "Invalid")
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_jti == payload.get("jti")))
    if not row or row.revoked or not (u := db.get(User, int(payload.get("sub", 0)))): raise HTTPException(401, "Invalid/revoked")
    row.revoked = True
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@router.post("/auth/logout")
def logout(refresh_token: str = Form(...), db: Session = Depends(get_db)):
    if row := db.scalar(select(RefreshToken).where(RefreshToken.token_jti == decode_token(refresh_token).get("jti"))):
        row.revoked = True
        db.commit()
    return {"status": "ok"}

# --- ПИН-КОД ---

@router.post("/auth/verify-pin", response_model=TokenResponse)
@limiter.limit("5/minute")
async def verify_pin(request: Request, data: VerifyPinRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not u.pin_code_hash or not await verify_password_async(data.pin_code.strip(), u.pin_code_hash):
        raise HTTPException(400, "Неверный ПИН-код")
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@router.post("/auth/set-pin-code")
async def set_pin_code(data: SetPinCodeRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.pin_code_hash = await hash_password_async(data.pin_code.strip())
    db.commit()
    return {"status": "success", "message": "ПИН-код успешно сохранен"}

@router.post("/auth/send-pin-reset-code")
@limiter.limit("3/minute")
async def send_pin_reset_code(request: Request, data: SendPinResetCodeRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.strip().lower()))
    if not user:
        raise HTTPException(404, "Пользователь с такой почтой не найден")
    code = f"{random.randint(100000, 999999)}"
    user.email_verification_code = code
    db.commit()
    
    html_body = f"<div style='font-family:sans-serif;padding:20px;text-align:center;'><h2>Сброс ПИН-кода NikelPoint</h2><p>Код: <b>{code}</b></p></div>"
    success = await send_email_via_mailersend(to_email=user.email, subject="Сброс ПИН-кода — NikelPoint", html_content=html_body)
    if not success:
        return {"status": "dev_mode", "message": "Код выведен в консоль.", "code": code}
    return {"status": "success", "message": "Код отправлен на почту."}

@router.post("/auth/reset-pin-code", response_model=TokenResponse)
@limiter.limit("5/minute")
async def reset_pin_code(request: Request, data: ResetPinCodeRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.strip().lower()))
    if not user or user.email_verification_code != data.code.strip():
        raise HTTPException(400, "Неверный код сброса")
        
    user.pin_code_hash = await hash_password_async(data.new_pin_code.strip())
    user.email_verification_code = None
    db.commit()
    
    tok, jti, exp = create_refresh_token(str(user.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=user.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(user.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

# --- WEBAUTHN (БИОМЕТРИЯ) ---

@router.post("/auth/webauthn/register-options")
async def webauthn_register_options(u: User = Depends(get_current_user)):
    challenge = hmac.new(b"webauthn", os.urandom(32), "sha256").hexdigest()
    return {"challenge": challenge, "user_id": str(u.id), "user_name": u.full_name or u.login, "rp_name": "NikelPoint"}

@router.post("/auth/webauthn/register-verify")
async def webauthn_register_verify(data: WebAuthnRegisterVerifyRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not db.scalar(select(UserBiometric).where(UserBiometric.credential_id == data.credential_id)):
        db.add(UserBiometric(user_id=u.id, credential_id=data.credential_id, public_key=data.public_key))
        db.commit()
    return {"status": "success", "message": "Отпечаток пальца успешно привязан"}

@router.post("/auth/webauthn/login-options")
async def webauthn_login_options():
    return {"challenge": hmac.new(b"webauthn", os.urandom(32), "sha256").hexdigest()}

@router.post("/auth/webauthn/login-verify", response_model=TokenResponse)
async def webauthn_login_verify(data: WebAuthnLoginVerifyRequest, db: Session = Depends(get_db)):
    bio = db.scalar(select(UserBiometric).where(UserBiometric.credential_id == data.credential_id))
    if not bio or not (u := db.get(User, bio.user_id)) or not u.is_active:
        raise HTTPException(400, "Биометрический ключ не найден")
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

# --- ЭНДПОИНТЫ ЯНДЕКС ID ---

@router.post("/auth/yandex-mobile-login")
async def yandex_mobile_login(data: YandexMobileLoginRequest, db: Session = Depends(get_db)):
    """Вход через Яндекс ID для мобильного приложения (Android)"""
    target_uid, target_email, full_name, avatar_url = await exchange_yandex_code_for_user_info(
        code=data.code,
        access_token=data.access_token,
        redirect_uri=data.redirect_uri,
        is_mobile=True
    )

    if not target_uid:
        raise HTTPException(400, "Не удалось авторизоваться через Яндекс ID (Android)")

    u = db.scalar(select(User).where(User.yandex_id == target_uid))
    if not u and target_email:
        u = db.scalar(select(User).where(User.email == target_email.lower()))
        if u:
            u.yandex_id = target_uid
            u.is_email_verified = True
            db.commit()

    if not u:
        return {
            "register": True,
            "provider": "yandex",
            "uid": target_uid,
            "email": target_email or "",
            "full_name": full_name or ""
        }

    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@router.post("/auth/yandex-mobile-bind")
async def yandex_mobile_bind(data: YandexMobileBindRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Привязка аккаунта Яндекс ID для мобильного приложения (Android)"""
    target_uid, target_email, full_name, avatar_url = await exchange_yandex_code_for_user_info(
        code=data.code,
        access_token=data.access_token,
        redirect_uri=data.redirect_uri,
        is_mobile=True
    )

    if not target_uid:
        raise HTTPException(400, "Не удалось привязать Яндекс ID (Android)")

    existing = db.scalar(select(User).where(User.yandex_id == target_uid, User.id != u.id))
    if existing:
        raise HTTPException(400, "Этот аккаунт Яндекс ID уже привязан к другому пользователю")

    u.yandex_id = target_uid
    db.commit()
    return {"status": "ok", "yandex_id": target_uid, "full_name": u.full_name or u.login}

@router.post("/auth/vk-bind")
async def vk_bind(data: VkBindRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Привязка аккаунта VK ID к текущему профилю веб-версии"""
    target_uid, target_email = await exchange_vk_code_for_user_info(
        code=data.code,
        code_verifier=data.code_verifier,
        device_id=data.device_id,
        redirect_uri=data.redirect_uri or "",
        state=data.state,
        is_mobile=False
    )

    if not target_uid:
        raise HTTPException(400, "Не удалось верифицировать аккаунт VK ID")

    existing = db.scalar(select(User).where(User.vk_id == target_uid, User.id != u.id))
    if existing:
        raise HTTPException(400, "Этот аккаунт VK ID уже привязан к другому пользователю")

    u.vk_id = target_uid
    db.commit()
    return {"status": "ok", "vk_id": target_uid, "full_name": u.full_name or u.login}

@router.post("/auth/yandex-bind")
async def yandex_bind(data: YandexBindRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Привязка аккаунта Яндекс ID для Веб-сайта"""
    target_uid, target_email, full_name, avatar_url = await exchange_yandex_code_for_user_info(
        code=data.code,
        access_token=data.access_token,
        redirect_uri=data.redirect_uri,
        is_mobile=False
    )

    if not target_uid:
        raise HTTPException(400, "Не удалось привязать Яндекс ID")

    existing = db.scalar(select(User).where(User.yandex_id == target_uid, User.id != u.id))
    if existing:
        raise HTTPException(400, "Этот аккаунт Яндекс ID уже привязан к другому пользователю")

    u.yandex_id = target_uid
    db.commit()
    return {"status": "ok", "yandex_id": target_uid, "full_name": u.full_name or u.login}

@router.get("/auth/oauth/yandex/callback")
async def yandex_oauth_callback(code: str = Query(...), state: str | None = Query(None), db: Session = Depends(get_db)):
    """Обработчик редиректа от Яндекс ID"""
    backend_base = os.getenv('BACKEND_URL', 'https://api.mrnikel.ru').rstrip('/')
    callback_url = f"{backend_base}/auth/oauth/yandex/callback"

    target_uid, target_email, full_name, avatar_url = await exchange_yandex_code_for_user_info(
        code=code, redirect_uri=callback_url, is_mobile=True
    )
    if not target_uid:
        target_uid, target_email, full_name, avatar_url = await exchange_yandex_code_for_user_info(
            code=code, redirect_uri=callback_url, is_mobile=False
        )

    redirect_url = f"nikelpoint://oauth?code={code}&uid={target_uid or ''}&email={target_email or ''}"
    return HTMLResponse(content=f"<script>window.location.href='{redirect_url}';</script>", status_code=200)

# --- OAUTH ЛОГИН И СВЯЗЫВАНИЕ ---

@router.post("/auth/oauth-login")
async def oauth_login(data: OAuthLoginRequest, db: Session = Depends(get_db)):
    u, target_uid, target_email = None, None, None

    # Допускаются только провайдеры с серверной валидацией
    if data.provider in ("yandex", "yandex_android"):
        if not (data.code or data.access_token):
            raise HTTPException(400, "Отсутствует код подтверждения или токен")
        is_mobile = data.is_mobile or data.provider == "yandex_android"
        target_uid, target_email, _, _ = await exchange_yandex_code_for_user_info(
            code=data.code,
            access_token=data.access_token,
            redirect_uri=data.redirect_uri,
            is_mobile=is_mobile
        )
    elif data.provider == "vk":
        if not data.code:
            raise HTTPException(400, "Отсутствует код подтверждения VK")
        target_uid, target_email = await exchange_vk_code_for_user_info(
            data.code, data.code_verifier, data.device_id, data.redirect_uri or "", data.state
        )
    elif data.provider == "telegram":
        if data.code:
            target_uid, _, _ = await exchange_telegram_code_for_user_info(
                code=data.code,
                code_verifier=data.code_verifier,
                redirect_uri=data.redirect_uri or ""
            )
        elif data.id_token:
            payload = await verify_telegram_id_token(data.id_token)
            target_uid = str(payload.get("id") or payload.get("sub"))
    else:
        raise HTTPException(400, f"Провайдер '{data.provider}' не поддерживается или не настроен безопасный шлюз")

    if not target_uid:
        raise HTTPException(401, "Не удалось верифицировать учетную запись во внешнем сервисе")

    attr_map = {
        "yandex": User.yandex_id,
        "yandex_android": User.yandex_id,
        "vk": User.vk_id,
        "telegram": User.telegram_id
    }
    attr = attr_map[data.provider]
    u = db.scalar(select(User).where(attr == target_uid))

    # Привязка по email разрешена ТОЛЬКО если email явно подтвержден доверенным OAuth
    if not u and target_email:
        u = db.scalar(select(User).where(User.email == target_email.lower()))
        if u:
            setattr(u, attr.key, target_uid)
            u.is_email_verified = True
            db.commit()

    if not u:
        return {"register": True, "provider": data.provider, "uid": target_uid, "email": target_email or ""}

    if not u.is_active:
        raise HTTPException(403, "Аккаунт пользователя деактивирован")

    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )

# --- MAX BOT ВЕБХУКИ И ИНТЕГРАЦИЯ ---

@router.post("/auth/max-webhook")
async def max_webhook(request: Request):
    try:
        body = await request.json()
        updates = body.get("updates", [body]) if isinstance(body, dict) else (body if isinstance(body, list) else [])
        for update in updates:
            if not isinstance(update, dict): continue
            u_type = update.get("update_type")
            if u_type == "bot_started": asyncio.create_task(process_bot_started(update))
            elif "callback" in update or u_type in ("callback", "callback_query", "message_callback"):
                asyncio.create_task(process_callback(update.get("callback") or update, update.get("message", {}).get("body", {}).get("mid")))
            elif "message" in update or u_type == "message_created":
                asyncio.create_task(process_message(update.get("message") or update))
    except Exception: pass
    return {"status": "ok"}

@router.post("/auth/max-link")
def gen_max_link(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.max_token = uuid.uuid4().hex
    db.commit()
    return {"url": f"https://max.ru/{os.getenv('MAX_BOT_USERNAME', 'se13709891_bot')}?start={u.max_token}"}

@router.post("/auth/max-bind")
def bind_max(data: MaxBindRequest, db: Session = Depends(get_db)):
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_token == data.token)))
    u.max_id, u.max_token = data.max_id, None
    db.commit()
    return {"status": "ok", "full_name": u.full_name or u.login}

@router.post("/auth/max-bind-phone")
def bind_max_phone(
    data: MaxBindPhoneRequest,
    x_bot_key: str = Header("", alias="X-Bot-Key"),
    db: Session = Depends(get_db)
):
    # Строгая проверка сервисного ключа: эндпоинт может вызывать ТОЛЬКО доверенный бот
    tg_guard(x_bot_key)

    clean_phone = re.sub(r"\D", "", data.phone)
    if not clean_phone or len(clean_phone) < 10:
        raise HTTPException(400, "Некорректный формат номера телефона")

    u = db.scalar(select(User).where(User.phone == clean_phone))
    session = db.scalar(
        select(MaxAuthSession)
        .where(MaxAuthSession.max_id == data.max_id, MaxAuthSession.status == "pending")
        .order_by(MaxAuthSession.created_at.desc())
        .limit(1)
    )

    if not u:
        if session:
            session.status, session.phone = "prefill", clean_phone
            db.commit()
            return {"status": "register", "token": session.token, "phone": clean_phone}
        return {"status": "register", "phone": clean_phone}

    u.max_id = data.max_id
    session_token = None
    if session:
        session.status, session.user_id, session.phone = "authenticated", u.id, clean_phone
        session_token = session.token

    db.commit()
    return {
        "status": "ok",
        "full_name": u.full_name or u.login,
        "session_active": bool(session),
        "token": session_token
    }


@router.post("/auth/max-login-init")
def max_login_init(db: Session = Depends(get_db)):
    token = uuid.uuid4().hex
    db.add(MaxAuthSession(token=token, status="pending"))
    db.commit()
    return {"token": token, "bot_url": f"https://max.ru/{os.getenv('MAX_BOT_USERNAME', 'se13709891_bot')}?start=login_{token}"}

@router.get("/auth/max-login-check/{token}")
def max_login_check(token: str, db: Session = Depends(get_db)):
    session = db.scalar(select(MaxAuthSession).where(MaxAuthSession.token == token))
    if not session:
        raise HTTPException(404, "Сессия не найдена")

    if session.status == "authenticated" and (u := db.get(User, session.user_id)):
        tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
        save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
        return {
            "status": "authenticated",
            "access_token": create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
            "refresh_token": tok
        }

    if session.status == "prefill":
        return {
            "status": "prefill",
            "register": True,
            "provider": "max",
            "phone": session.phone or "",
            "uid": session.max_id or ""
        }

    return {"status": session.status}

@router.post("/auth/max-login-associate")
def max_login_associate(data: MaxAssociateRequest, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    session = get_or_404(db, MaxAuthSession, db.scalar(select(MaxAuthSession.id).where(MaxAuthSession.token == data.token)))
    session.max_id = data.max_id
    db.commit()
    return {"status": "ok"}

@router.get("/auth/profile-by-phone/{phone}", response_model=UserOut)
def get_profile_by_phone(phone: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.phone == re.sub(r"\D", "", phone))))
    return fetch_users_with_stats(db, [u])[0]

@router.get("/auth/max/profile/{max_id}", response_model=UserOut)
def get_max_profile(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    return fetch_users_with_stats(db, [u])[0]

@router.get("/auth/max/shifts/{max_id}")
def get_max_shifts(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    tz = get_safe_tz(u.timezone or "Europe/Moscow")
    shifts = db.scalars(select(Shift).where(Shift.user_id == u.id).order_by(Shift.start_time.desc())).all()
    out = []
    for s in shifts:
        local_start = s.start_time.astimezone(tz) if s.start_time else None
        local_end = s.end_time.astimezone(tz) if s.end_time else None
        t_hours = round((s.end_time - s.start_time).total_seconds() / 3600.0, 2) if (s.end_time and s.start_time) else 0.0
        out.append({
            "id": s.id,
            "pvz": s.pvz_name,
            "date": local_start.strftime("%d.%m.%Y") if local_start else "-",
            "start": local_start.strftime("%H:%M") if local_start else "-",
            "end": local_end.strftime("%H:%M") if local_end else "-",
            "start_time": s.start_time.isoformat() if s.start_time else None,
            "end_time": s.end_time.isoformat() if s.end_time else None,
            "income": s.income,
            "status": s.status,
            "shift_role": s.shift_role,
            "rating": s.rating,
            "box_count": s.box_count,
            "fine_amount": s.fine_amount,
            "fine_reason": s.fine_reason,
            "next_staff_name": s.next_staff_name,
            "next_staff_phone": s.next_staff_phone,
            "total_hours": t_hours,
            "pkg_mailka": s.pkg_mailka,
            "pkg_medium": s.pkg_medium,
            "pkg_large": s.pkg_large,
            "tape": s.tape,
            "re_16_25": s.re_16_25,
            "re_25_40": s.re_25_40,
            "re_30_40": s.re_30_40,
            "re_50_60": s.re_50_60,
            "re_70_80": s.re_70_80
        })
    return out

@router.get("/auth/max/fines/{max_id}")
def get_max_fines(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    tz = get_safe_tz(u.timezone or "Europe/Moscow")
    return [{
        "id": f.id, "amount": f.amount, "reason": f.reason, "created_at": f.created_at.astimezone(tz).strftime("%d.%m.%Y") if f.created_at else "-"
    } for f in db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id).order_by(StandaloneFine.created_at.desc())).all()]

@router.get("/auth/max/prizes/{max_id}")
def get_max_prizes(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    tz = get_safe_tz(u.timezone or "Europe/Moscow")
    prizes = db.scalars(
        select(SeasonalPrize)
        .where(SeasonalPrize.user_id == u.id)
        .order_by(SeasonalPrize.created_at.desc())
    ).all()
    return [{
        "id": p.id,
        "amount": p.amount,
        "season": p.season or "Премия",
        "rank": p.rank or 0,
        "congratulations": p.congratulations or "",
        "reason": p.congratulations or "",
        "created_at": p.created_at.astimezone(tz).strftime("%d.%m.%Y") if p.created_at else "-",
        "date": p.created_at.astimezone(tz).strftime("%d.%m.%Y") if p.created_at else "-"
    } for p in prizes]

@router.post("/auth/max/update-timezone/{max_id}")
def post_max_timezone(max_id: str, data: UpdateTimezoneRequest, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    u.timezone = data.timezone
    db.commit()
    return {"status": "success", "timezone": u.timezone}

# --- ПОЧТА И ПАРОЛИ ---

@router.post("/auth/send-verification-code")
@limiter.limit("3/minute")
async def send_verification_code(request: Request, data: SendCodeRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.lower()))
    if not user: raise HTTPException(404, "Пользователь не найден")
    code = f"{random.randint(100000, 999999)}"
    user.email_verification_code = code
    db.commit()
    await send_email_via_mailersend(user.email, "Код подтверждения NikelPoint", f"Код: {code}")
    return {"status": "success", "message": "Код отправлен"}

@router.post("/auth/verify-email-code")
def verify_email_code(data: VerifyCodeRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.lower()))
    if not user or user.email_verification_code != data.code.strip(): raise HTTPException(400, "Неверный код")
    user.is_email_verified, user.email_verification_code = True, None
    db.commit()
    return {"status": "success"}

@router.post("/auth/forgot-password")
@limiter.limit("3/minute")
async def forgot_password(
    request: Request,
    data: RequestResetRequest,
    db: Session = Depends(get_db)
):
    phone_digits = normalize_ru_phone(data.phone)
    if not phone_digits or len(phone_digits) < 10:
        return {"message": "Запрос принят. Если номер зарегистрирован, инструкции отправлены на привязанную почту."}

    # Поиск с поддержкой как 7XXXXXXXXXX, так и возможного 10-значного формата в БД
    search_candidates = [phone_digits]
    if phone_digits.startswith("7") and len(phone_digits) == 11:
        search_candidates.append(phone_digits[1:])  # 9XXXXXXXXX

    u = db.scalar(
        select(User).where(
            User.phone.in_(search_candidates),
            User.is_active == True
        )
    )

    # Если пользователь не найден — возвращаем 200 без утечки данных
    if not u or not u.email:
        return {"message": "Запрос принят. Если номер зарегистрирован, инструкции отправлены на привязанную почту."}

    # Отзываем все предыдущие неиспользованные токены сброса для этого пользователя
    db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.user_id == u.id,
            PasswordResetToken.used == False
        )
        .values(used=True)
    )

    token = uuid.uuid4().hex
    reset_token_entry = PasswordResetToken(
        user_id=u.id,
        token=token,
        expires_at=now_utc() + timedelta(hours=1),
        used=False
    )
    db.add(reset_token_entry)
    db.commit()

    # Формируем URL для перехода
    base_site_url = os.getenv("SITE_URL", "https://mrnikel.ru").rstrip("/")
    reset_url = f"{base_site_url}/reset-password?token={token}"

    # Красивое HTML-сообщение
    html_content = f"""
    <div style="font-family: Arial, sans-serif; background-color: #0f172a; padding: 32px 16px; color: #f8fafc; text-align: center;">
      <div style="max-width: 480px; margin: 0 auto; background-color: #1e293b; border-radius: 20px; padding: 32px 24px; border: 1px solid rgba(255, 255, 255, 0.1); box-shadow: 0 20px 40px rgba(0,0,0,0.5);">
        <h2 style="color: #34d399; margin: 0 0 16px 0; font-size: 22px;">Сброс пароля NikelPoint</h2>
        <p style="color: #cbd5e1; font-size: 14px; line-height: 1.5; margin: 0 0 24px 0;">
          Вы запросили восстановление пароля. Нажмите на кнопку ниже, чтобы придумать новый пароль:
        </p>
        <div style="margin: 0 0 24px 0;">
          <a href="{reset_url}" target="_blank" style="background-color: #10b981; color: #ffffff; text-decoration: none; padding: 14px 28px; border-radius: 12px; font-weight: bold; font-size: 14px; display: inline-block;">
            Установить новый пароль
          </a>
        </div>
        <p style="color: #94a3b8; font-size: 12px; line-height: 1.5; margin: 0 0 16px 0; word-break: break-all;">
          Если кнопка не открывается, скопируйте ссылку вручную:<br />
          <a href="{reset_url}" target="_blank" style="color: #38bdf8;">{reset_url}</a>
        </p>
        <p style="color: #64748b; font-size: 11px; margin: 24px 0 0 0; border-top: 1px solid rgba(255,255,255,0.06); padding-top: 16px;">
          Ссылка действует 1 час. Если вы не отправляли запрос, проигнорируйте это письмо.
        </p>
      </div>
    </div>
    """

    await send_email_via_mailersend(
        to_email=u.email,
        subject="Восстановление доступа к аккаунту — NikelPoint",
        html_content=html_content
    )

    masked = mask_email(u.email)
    return {
        "email": masked,
        "message": f"Инструкции по восстановлению отправлены на почту {masked}"
    }

@router.post("/auth/reset-password")
@limiter.limit("5/minute")
async def reset_password(request: Request, data: ResetPasswordRequest, db: Session = Depends(get_db)):
    row = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token == data.token, PasswordResetToken.expires_at > now_utc(), PasswordResetToken.used == False))
    if not row or not (u := db.get(User, row.user_id)): raise HTTPException(400, "Ссылка устарела")
    u.password_hash = await hash_password_async(data.new_password)
    row.used = True
    db.commit()
    return {"message": "Пароль изменен"}

@router.post("/admin/login", response_model=TokenResponse)
@limiter.limit("5/minute")
async def admin_login(request: Request, data: AdminLoginRequest):
    is_valid = await verify_password_async(data.password, ADMIN_PASSWORD) if ADMIN_PASSWORD.startswith(("$2a$", "$2b$")) else hmac.compare_digest(data.password, ADMIN_PASSWORD)
    if data.username != ADMIN_USERNAME or not is_valid: raise HTTPException(401, "Неверный логин/пароль")
    return TokenResponse(access_token=create_access_token(ADMIN_USERNAME, timedelta(minutes=ADMIN_TOKEN_EXPIRE), role="admin"))

@router.post("/admin/verify-document-password")
@limiter.limit("5/minute")
async def verify_document_password(request: Request, data: AdminDocumentAccessRequest, _: str = Depends(get_current_admin)):
    is_valid = await verify_password_async(data.password, ADMIN_PASSWORD) if ADMIN_PASSWORD.startswith(("$2a$", "$2b$")) else hmac.compare_digest(data.password, ADMIN_PASSWORD)
    if not is_valid:
        raise HTTPException(401, "Неверный пароль")
    return {"status": "ok"}

# --- TELEGRAM БОТ РУЧКИ ---

@router.post("/auth/telegram/update-timezone/{t_id}")
def tg_update_timezone(t_id: str, data: UpdateTimezoneRequest, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    u.timezone = data.timezone
    db.commit()
    return {"status": "success", "timezone": u.timezone}

@router.post("/auth/telegram-link")
def gen_tg_link(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.telegram_token = uuid.uuid4().hex
    db.commit()
    return {"url": f"https://t.me/n1kel_bot?start={u.telegram_token}"}

@router.post("/auth/telegram-bind")
def bind_tg(data: TelegramBindRequest, db: Session = Depends(get_db)):
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_token == data.token)))
    u.telegram_id, u.telegram_token = data.telegram_id, None
    db.commit()
    return {"status": "ok", "full_name": u.full_name or u.login}

@router.post("/auth/telegram-oauth-bind")
async def telegram_oauth_bind(
    data: OAuthLoginRequest,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    target_uid = None
    if data.code:
        target_uid, _, _ = await exchange_telegram_code_for_user_info(
            code=data.code,
            code_verifier=data.code_verifier,
            redirect_uri=data.redirect_uri or ""
        )
    elif data.id_token:
        payload = await verify_telegram_id_token(data.id_token)
        target_uid = str(payload.get("id") or payload.get("sub"))

    if not target_uid:
        raise HTTPException(400, "Не удалось верифицировать Telegram аккаунт")

    existing = db.scalar(select(User).where(User.telegram_id == target_uid, User.id != u.id))
    if existing:
        raise HTTPException(400, "Этот Telegram аккаунт уже привязан к другому пользователю")

    u.telegram_id = target_uid
    db.commit()
    return {"status": "ok", "telegram_id": target_uid, "full_name": u.full_name or u.login}

@router.get("/auth/telegram/profile/{t_id}", response_model=UserOut)
def tg_profile(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    return fetch_users_with_stats(db, [u])[0]

@router.get("/auth/telegram/shifts/{t_id}")
def tg_shifts(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    tz = get_safe_tz(u.timezone or "Europe/Moscow")
    shifts = db.scalars(select(Shift).where(Shift.user_id == u.id).order_by(Shift.start_time.desc())).all()
    out = []
    for s in shifts:
        local_start = s.start_time.astimezone(tz) if s.start_time else None
        local_end = s.end_time.astimezone(tz) if s.end_time else None
        t_hours = round((s.end_time - s.start_time).total_seconds() / 3600.0, 2) if (s.end_time and s.start_time) else 0.0
        out.append({
            "id": s.id,
            "pvz": s.pvz_name,
            "date": local_start.strftime("%d.%m.%Y") if local_start else "-",
            "start": local_start.strftime("%H:%M") if local_start else "-",
            "end": local_end.strftime("%H:%M") if local_end else "-",
            "start_time": s.start_time.isoformat() if s.start_time else None,
            "end_time": s.end_time.isoformat() if s.end_time else None,
            "income": s.income,
            "status": s.status,
            "shift_role": s.shift_role,
            "rating": s.rating,
            "box_count": s.box_count,
            "fine_amount": s.fine_amount,
            "fine_reason": s.fine_reason,
            "next_staff_name": s.next_staff_name,
            "next_staff_phone": s.next_staff_phone,
            "total_hours": t_hours,
            "pkg_mailka": s.pkg_mailka,
            "pkg_medium": s.pkg_medium,
            "pkg_large": s.pkg_large,
            "tape": s.tape,
            "re_16_25": s.re_16_25,
            "re_25_40": s.re_25_40,
            "re_30_40": s.re_30_40,
            "re_50_60": s.re_50_60,
            "re_70_80": s.re_70_80
        })
    return out

@router.get("/auth/telegram/fines/{t_id}")
def tg_fines(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    tz = get_safe_tz(u.timezone or "Europe/Moscow")
    return [{
        "id": f.id, "amount": f.amount, "reason": f.reason, "created_at": f.created_at.astimezone(tz).strftime("%d.%m.%Y") if f.created_at else "-"
    } for f in db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id).order_by(StandaloneFine.created_at.desc())).all()]

@router.get("/auth/telegram/prizes/{t_id}")
def tg_prizes(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    tz = get_safe_tz(u.timezone or "Europe/Moscow")
    prizes = db.scalars(
        select(SeasonalPrize)
        .where(SeasonalPrize.user_id == u.id)
        .order_by(SeasonalPrize.created_at.desc())
    ).all()
    return [{
        "id": p.id,
        "amount": p.amount,
        "season": p.season or "Премия",
        "rank": p.rank or 0,
        "congratulations": p.congratulations or "",
        "reason": p.congratulations or "",
        "created_at": p.created_at.astimezone(tz).strftime("%d.%m.%Y") if p.created_at else "-",
        "date": p.created_at.astimezone(tz).strftime("%d.%m.%Y") if p.created_at else "-"
    } for p in prizes]