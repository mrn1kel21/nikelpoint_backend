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
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    ACCESS_TOKEN_EXPIRE_MINUTES, ADMIN_USERNAME, ADMIN_PASSWORD, ADMIN_TOKEN_EXPIRE,
    YANDEX_CLIENT_ID, YANDEX_CLIENT_SECRET, YANDEX_CLIENT_ID_ANDROID, YANDEX_CLIENT_SECRET_ANDROID,
    TELEGRAM_CLIENT_ID, TELEGRAM_CLIENT_ID_ANDROID
)
from app.core.database import get_db, save_obj, get_or_404
from app.core.security import (
    hash_password_async, verify_password_async, create_access_token, create_refresh_token,
    decode_token, get_current_user, tg_guard, now_utc
)
from app.models.user import User, RefreshToken, PasswordResetToken, MaxAuthSession, UserBiometric
from app.schemas.auth import (
    TokenResponse, LoginRequest, AdminLoginRequest, VerifyPinRequest, SetPinCodeRequest,
    SendPinResetCodeRequest, ResetPinCodeRequest, SendCodeRequest, VerifyCodeRequest,
    RequestResetRequest, ResetPasswordRequest, TelegramBindRequest, TelegramMobileLoginRequest,
    TelegramMobileBindRequest, MaxBindRequest, MaxBindPhoneRequest, MaxAssociateRequest,
    WebAuthnRegisterVerifyRequest, WebAuthnLoginVerifyRequest, OAuthLoginRequest, VkBindRequest,
    VkMobileBindRequest, VkMobileLoginRequest, YandexBindRequest, YandexMobileBindRequest, YandexMobileLoginRequest
)
from app.schemas.user import UserOut, UpdateTimezoneRequest
from app.services.telegram import (
    upload_registration_docs_to_telegram, verify_telegram_id_token, exchange_vk_code_for_user_info,
    upload_to_telegram, upload_avatar_to_telegram
)
from app.services.email import send_email_via_mailersend
from app.services.push import add_notification
from app.services.shift_tasks import get_safe_tz

router = APIRouter(tags=["Auth"])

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

    phone_clean, card_clean = re.sub(r"\D", "", phone), re.sub(r"\D", "", card_number)
    p_hash = await hash_password_async(password) if password else ""
    pin_hash = await hash_password_async(pin_code.strip()) if pin_code and pin_code.strip() else None
    is_verified = bool(google_id or mailru_id or yandex_id or vk_id)
        
    u = User(
        login=clean_login, email=clean_email, password_hash=p_hash, pin_code_hash=pin_hash,
        full_name=full_name.strip(), phone=phone_clean, birth_date=birth_date.strip(),
        address=address.strip(), bank_name=bank_name.strip(), card_number=card_clean,
        yandex_id=yandex_id, telegram_id=telegram_id, google_id=google_id, mailru_id=mailru_id,
        vk_id=vk_id, max_id=max_id, is_email_verified=is_verified, timezone=timezone,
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
async def login(request: Request, data: LoginRequest, db: Session = Depends(get_db)):
    u = db.scalar(select(User).where((User.login == data.login) | (User.email == data.login.lower())))
    if not u or not u.password_hash or not await verify_password_async(data.password, u.password_hash):
        raise HTTPException(401, "Неверный логин или пароль")
        
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@router.post("/auth/refresh", response_model=TokenResponse)
def refresh_token(refresh_token: str = Form(...), db: Session = Depends(get_db)):
    payload = decode_token(refresh_token)
    if payload.get("typ") != "refresh": raise HTTPException(401, "Неверный тип токена")
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_jti == payload.get("jti")))
    if not row or row.revoked or not (u := db.get(User, int(payload.get("sub", 0)))): raise HTTPException(401, "Токен недействителен")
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

@router.post("/auth/verify-pin", response_model=TokenResponse)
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
    return {"status": "success", "message": "ПИН-код сохранен"}

@router.post("/admin/login", response_model=TokenResponse)
async def admin_login(request: Request, data: AdminLoginRequest):
    is_valid = await verify_password_async(data.password, ADMIN_PASSWORD) if ADMIN_PASSWORD.startswith(("$2a$", "$2b$")) else hmac.compare_digest(data.password, ADMIN_PASSWORD)
    if data.username != ADMIN_USERNAME or not is_valid: raise HTTPException(401, "Неверный логин/пароль администратора")
    return TokenResponse(access_token=create_access_token(ADMIN_USERNAME, timedelta(minutes=ADMIN_TOKEN_EXPIRE), role="admin"))