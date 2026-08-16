from __future__ import annotations
import asyncio
import os
import re
import uuid
import random
import httpx
import json
import bcrypt
import mimetypes
import hmac
import time
import traceback
import hashlib
import logging
import base64  # <-- ОБЯЗАТЕЛЬНО ДОБАВЬТЕ ЭТОТ ИМПОРТ!
import anyio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Any, Dict, List, Generator
from urllib.parse import urlparse

import sys
project_root = Path(__file__).resolve().parent
sys.path.append(str(project_root / "max_bot"))
sys.path.append(str(project_root / "telegram_bot"))

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile, BackgroundTasks, WebSocket, WebSocketDisconnect, status, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, StreamingResponse, HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy import delete, Column, Integer, ForeignKey, JSON, UniqueConstraint, Boolean, DateTime, Float, String, Text, create_engine, select, update, event, text, inspect
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, Session

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from max_bot.certs_loader import init_russian_certs
from max_bot.bot import process_bot_started, process_callback, process_message

init_russian_certs()

logger = logging.getLogger("main")

try:
    import magic
except ImportError:
    magic = None

load_dotenv()

MAIN_LOOP = None

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")

VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "BO6BG1DtfQDuk-KES4K4QoJUZZY6Lgw9M2yx_g1j57x2nh7gCM9d3K-k2apvB9wSKC05RHI7CkgkVP8CniUnTP0")
VAPID_CLAIMS = {"sub": os.getenv("VAPID_ADMIN_EMAIL", "mailto:nikolaikuzm0@gmail.com")}

YANDEX_CLIENT_ID = os.getenv("YANDEX_CLIENT_ID", "")
YANDEX_CLIENT_SECRET = os.getenv("YANDEX_CLIENT_SECRET", "")
YANDEX_CLIENT_ID_ANDROID = os.getenv("YANDEX_CLIENT_ID_ANDROID", "")
YANDEX_CLIENT_SECRET_ANDROID = os.getenv("YANDEX_CLIENT_SECRET_ANDROID", "")

VK_CLIENT_ID = os.getenv("VK_CLIENT_ID", "")
VK_CLIENT_SECRET = os.getenv("VK_CLIENT_SECRET", "")
VK_CLIENT_ID_ANDROID = os.getenv("VK_CLIENT_ID_ANDROID", "")
VK_CLIENT_SECRET_ANDROID = os.getenv("VK_CLIENT_SECRET_ANDROID", "")

ADMIN_TOKEN_EXPIRE = int(os.getenv("ADMIN_TOKEN_EXPIRE_MINUTES", "720"))

DATABASE_URL = os.getenv("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

is_external_pg = "postgresql" in DATABASE_URL and (".render.com" in DATABASE_URL or "oregon-postgres" in DATABASE_URL)

connect_args = {}
if is_external_pg:
    DATABASE_URL = re.sub(r"[?&]sslmode=[^&]+", "", DATABASE_URL)
    DATABASE_URL = re.sub(r"[?&]ssl=[^&]+", "", DATABASE_URL)
    
    separator = "&" if "?" in DATABASE_URL else "?"
    DATABASE_URL += f"{separator}sslmode=require"
    
    connect_args = {
        "sslmode": "require",
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5
    }

SECRET_KEY = os.getenv("SECRET_KEY", "")


# --- WEBSOCKET SCHEMAS, MANAGER & TOKEN VERIFICATION ---

class WSMessage(BaseModel):
    type: str
    event: str
    data: Dict[str, Any] = Field(default_factory=dict)
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[int, List[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, user_id: int):
        await websocket.accept()
        if user_id not in self.active_connections:
            self.active_connections[user_id] = []
        self.active_connections[user_id].append(websocket)

    def disconnect(self, websocket: WebSocket, user_id: int):
        if user_id in self.active_connections:
            if websocket in self.active_connections[user_id]:
                self.active_connections[user_id].remove(websocket)
            if not self.active_connections[user_id]:
                del self.active_connections[user_id]

    async def send_to_user(self, user_id: int, message: Dict[str, Any] | WSMessage):
        payload = message.model_dump() if isinstance(message, WSMessage) else message
        if user_id in self.active_connections:
            dead_sockets = []
            for connection in list(self.active_connections[user_id]):
                try:
                    await connection.send_json(payload)
                except Exception:
                    dead_sockets.append(connection)
            for ws in dead_sockets:
                self.disconnect(ws, user_id)

    async def broadcast(self, message: Dict[str, Any] | WSMessage):
        payload = message.model_dump() if isinstance(message, WSMessage) else message
        for user_id, connections in list(self.active_connections.items()):
            dead_sockets = []
            for connection in list(connections):
                try:
                    await connection.send_json(payload)
                except Exception:
                    dead_sockets.append(connection)
            for ws in dead_sockets:
                self.disconnect(ws, user_id)


manager = ConnectionManager()


def verify_ws_token(token: str) -> int:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        if sub is None:
            raise ValueError("Missing sub claim in token")
        try:
            return int(sub)
        except (ValueError, TypeError):
            if payload.get("role") == "admin":
                return -1
            raise ValueError(f"Invalid sub format: {sub}")
    except Exception as e:
        raise ValueError(f"Invalid token: {e}")


async def heartbeat_loop():
    while True:
        try:
            await asyncio.sleep(30)
            ping_msg = WSMessage(
                type="system",
                event="ping",
                data={},
                timestamp=datetime.now(timezone.utc).isoformat()
            )
            await manager.broadcast(ping_msg)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print("[WS-HEARTBEAT] Error in heartbeat loop:", e)

INTERNAL_BOT_KEY = os.getenv("INTERNAL_BOT_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_CLIENT_SECRET") or ""
TELEGRAM_CLIENT_ID = os.getenv("TELEGRAM_CLIENT_ID", "")
TELEGRAM_CLIENT_ID_ANDROID = os.getenv("TELEGRAM_CLIENT_ID_ANDROID", "")
TELEGRAM_STORAGE_CHAT_ID = os.getenv("TELEGRAM_STORAGE_CHAT_ID", "")

ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES = "HS256", 1440

# Если запущены на Vercel, перенаправляем директории во временную папку /tmp
IS_VERCEL = os.getenv("VERCEL") == "1"

if IS_VERCEL:
    UPLOAD_DIR = Path("/tmp/uploads")
    TEMPLATES_DIR = Path("/tmp/templates")
else:
    UPLOAD_DIR = Path("uploads").resolve()
    TEMPLATES_DIR = Path("templates").resolve()

# Безопасное создание папок (игнорирует ошибку Read-Only на Vercel)
try:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

limiter = Limiter(key_func=get_remote_address)
MAX_FILE_SIZE = 10 * 1024 * 1024

# Безопасное создание базовых шаблонов
for t_name in ["sick", "vacation", "resignation", "other"]:
    t_file = TEMPLATES_DIR / f"{t_name}.pdf"
    if not t_file.exists():
        try:
            t_file.write_text(
                f"ОБРАЗЕЦ ЗАЯВЛЕНИЯ: {t_name.upper()}\n\n"
                f"Я, ___________________________________, прошу предоставить мне {t_name.upper()} "
                f"с «___» __________ 202__ г.\n\nПодпись: _______________  Дата: ___________",
                encoding="utf-8"
            )
        except OSError:
            # Игнорируем ошибку записи на Vercel
            pass

async def validate_file(file: UploadFile, max_size: int = MAX_FILE_SIZE):
    content = await file.read(max_size + 1)
    if len(content) > max_size:
        raise HTTPException(
            status_code=400,
            detail=f"Размер файла превышает максимально допустимый лимит {max_size / (1024 * 1024)} МБ."
        )
    await file.seek(0)
    header_chunk = content[:2048]
    mime_type = None
    if magic:
        try:
            mime_type = magic.from_buffer(header_chunk, mime=True)
        except Exception:
            pass
            
    if not mime_type:
        mime_type = file.content_type or "application/octet-stream"
        
    allowed_mimes = ["image/jpeg", "image/png", "application/pdf", "image/webp"]
    if mime_type not in allowed_mimes:
        raise HTTPException(
            status_code=400,
            detail=f"Неподдерживаемый тип файла: {mime_type}. Допускаются только форматы JPEG, PNG, WEBP и PDF."
        )

for t_name in ["sick", "vacation", "resignation", "other"]:
    t_file = TEMPLATES_DIR / f"{t_name}.pdf"
    if not t_file.exists():
        t_file.write_text(
            f"ОБРАЗЕЦ ЗАЯВЛЕНИЯ: {t_name.upper()}\n\n"
            f"Я, ___________________________________, прошу предоставить мне {t_name.upper()} "
            f"с «___» __________ 202__ г.\n\nПодпись: _______________  Дата: ___________",
            encoding="utf-8"
        )

SHIFT_KEYS = ("pkg_mailka", "pkg_medium", "pkg_large", "tape", "re_16_25", "re_25_40", "re_30_40", "re_50_60", "re_70_80")
ALLOWED_USER_ROLES = {"user", "employee", "manager", "owner"}
REPORT_NAMES = {"returns": "Скриншот возвратов", "audit": "Аудит", "inventory": "Инвентаризация", "utilities": "Показания ЖКХ"}

def now_utc() -> datetime: 
    return datetime.now(timezone.utc)

def get_tz_offset_hours(tz_name: str | None) -> int:
    if not tz_name:
        return 3
    tz_lower = tz_name.lower()
    if "moscow" in tz_lower or "msk" in tz_lower:
        return 3
    if "samara" in tz_lower:
        return 4
    if "yekaterinburg" in tz_lower:
        return 5
    if "omsk" in tz_lower:
        return 6
    if "krasnoyarsk" in tz_lower or "novosibirsk" in tz_lower:
        return 7
    if "irkutsk" in tz_lower:
        return 8
    if "yakutsk" in tz_lower:
        return 9
    if "vladivostok" in tz_lower:
        return 10
    if "magadan" in tz_lower:
        return 11
    if "kamchatka" in tz_lower or "anadyr" in tz_lower:
        return 12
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
    year = parts[0]
    q_key = parts[1]
    
    quarters_map = {
        "Q1": "I Квартал",
        "Q2": "II Квартал",
        "Q3": "III Квартал",
        "Q4": "IV Квартал"
    }
    q_name = quarters_map.get(q_key, q_key)
    
    role_name = ""
    if len(parts) >= 3:
        role = parts[2]
        if role == "main_employee":
            role_name = "Основной сотрудник"
        elif role == "additional_employee":
            role_name = "Дополнительный сотрудник"
            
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
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_safe_tz(tz_name))

TELEGRAM_JWKS_URL = "https://oauth.telegram.org/.well-known/jwks.json"
telegram_jwks_cache = None
telegram_jwks_expiry = 0

async def get_telegram_jwks() -> dict:
    global telegram_jwks_cache, telegram_jwks_expiry
    now = time.time()
    if not telegram_jwks_cache or now > telegram_jwks_expiry:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(TELEGRAM_JWKS_URL)
                if r.status_code == 200:
                    telegram_jwks_cache = r.json()
                    telegram_jwks_expiry = now + 3600
        except Exception as e:
            print(f"[TG-OIDC-JWKS] Ошибка загрузки JWKS: {e}")
            if telegram_jwks_cache:
                return telegram_jwks_cache
            raise HTTPException(500, "Не удалось загрузить ключи подписи Telegram")
    return telegram_jwks_cache

async def verify_telegram_id_token(id_token: str) -> dict:
    jwks = await get_telegram_jwks()
    try:
        headers = jwt.get_unverified_header(id_token)
        kid = headers.get("kid")
        if not kid:
            raise HTTPException(400, "Отсутствует идентификатор ключа (kid) в OIDC токене Telegram")

        key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if not key:
            raise HTTPException(400, "Подходящий публичный ключ не найден в JWKS Telegram")

        # Извлекаем aud без проверки, чтобы разрешить и Web Client ID, и Android Client ID
        unverified_claims = jwt.get_unverified_claims(id_token)
        aud = str(unverified_claims.get("aud", ""))

        valid_audiences = [
            str(TELEGRAM_CLIENT_ID),
            str(TELEGRAM_CLIENT_ID_ANDROID)
        ]
        valid_audiences = [a for a in valid_audiences if a]

        if aud not in valid_audiences:
            raise HTTPException(400, f"Неверный audience (aud) в токене Telegram: {aud}")

        payload = jwt.decode(
            id_token,
            key,
            algorithms=["RS256", "ES256", "EdDSA", "ES256K"],
            audience=aud,
            issuer="https://oauth.telegram.org"
        )
        return payload
    except JWTError as e:
        raise HTTPException(400, f"Ошибка проверки ID Token Telegram: {e}")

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

@asynccontextmanager
async def lifespan(app: FastAPI):
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()
    print(f"[BACKEND] Главный Event Loop зарегистрирован: {MAIN_LOOP}")

    from telegram_bot.bot import bot as tg_bot, dp as tg_dp
    tg_task = asyncio.create_task(tg_dp.start_polling(tg_bot))
    print("[BACKEND] Telegram бот успешно запущен.")
    print("[BACKEND] MAX бот успешно переведен в режим Webhook (опрос отключен).")

    auto_close_task = asyncio.create_task(auto_close_shifts_loop()) 
    ws_heartbeat_task = asyncio.create_task(heartbeat_loop())
    
    yield
    
    print("[BACKEND] Остановка фоновых задач и процессов...")
    
    ws_heartbeat_task.cancel()
    auto_close_task.cancel()
    try:
        await ws_heartbeat_task
    except asyncio.CancelledError:
        pass
    try:
        await auto_close_task
    except asyncio.CancelledError:
        pass
    
    try:
        await tg_dp.stop_polling()
        await tg_bot.session.close()
        tg_task.cancel()
        print("[BACKEND] Telegram бот остановлен.")
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка при остановке Telegram бота: {e}")
        
    try:
        from max_bot.bot import close_session as close_max_session
        await close_max_session()
        print("[BACKEND] Сессия MAX бота успешно закрыта.")
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка закрытия сессии MAX: {e}")
            
    engine.dispose()

engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
security = HTTPBearer()

app = FastAPI(title="Auth Backend", version="1.1.0", lifespan=lifespan)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware, 
    allow_origins=[
        "https://nikelpoint-backend.onrender.com",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://192.168.0.102:5173",
        "https://nikelpoint-frontend.vercel.app"
    ], 
    allow_credentials=True, 
    allow_methods=["*"], 
    allow_headers=["*"]
)

app.add_middleware(GZipMiddleware, minimum_size=1000)

async def send_email_via_mailersend(to_email: str, subject: str, html_content: str) -> bool:
    mailersend_key = os.getenv("MAILERSEND_API_KEY", "")
    sender_email = os.getenv("SMTP_SENDER_EMAIL", "")

    if not mailersend_key or not sender_email:
        return False

    url = "https://api.mailersend.com/v1/email" 
    headers = {
        "Authorization": f"Bearer {mailersend_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "from": {"email": sender_email, "name": "NikelPoint"},
        "to": [{"email": to_email}],
        "subject": subject,
        "html": html_content,
        "text": "Инструкции по восстановлению доступа к аккаунту."
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(url, headers=headers, json=payload)
        return res.status_code in (200, 201, 202)
    except Exception:
        return False

class Base(DeclarativeBase): pass

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    telegram_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    max_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    max_token: Mapped[str | None] = mapped_column(String(64), index=True)
    yandex_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    vk_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    mailru_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    google_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    telegram_token: Mapped[str | None] = mapped_column(String(64), index=True)
    login: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    pin_code_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_email_verified: Mapped[bool] = mapped_column(default=False)
    email_verification_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    
    full_name: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(32))
    birth_date: Mapped[str | None] = mapped_column(String(32))
    address: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(32), default="user")
    bank_name: Mapped[str | None] = mapped_column(String(255))
    card_number: Mapped[str | None] = mapped_column(String(32))
    passport_path: Mapped[str | None] = mapped_column(Text)
    registration_path: Mapped[str | None] = mapped_column(Text)
    inn_path: Mapped[str | None] = mapped_column(Text)
    snils_path: Mapped[str | None] = mapped_column(Text)
    
    avatar_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    avatar_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    
    lite_mode: Mapped[bool] = mapped_column(default=False)
    use_bottom_menu: Mapped[bool] = mapped_column(default=False)
    selected_pvz_id: Mapped[int | None]
    selected_pvz_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_pvz_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), server_default="{}", default=list)
    timezone: Mapped[str | None] = mapped_column(String(64), default="Europe/Moscow", server_default="Europe/Moscow")
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class UserBiometric(Base):
    __tablename__ = "user_biometrics"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    credential_id: Mapped[str] = mapped_column(String(500), unique=True, index=True)
    public_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(index=True)
    token_jti: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class PVZ(Base):
    __tablename__ = "pvz"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    address: Mapped[str] = mapped_column(Text)
    allowed_ips: Mapped[str | None] = mapped_column(Text)
    manager_user_id: Mapped[int | None]
    has_active_shift: Mapped[bool] = mapped_column(default=False)
    timezone: Mapped[str | None] = mapped_column(String(64), default="Europe/Moscow", server_default="Europe/Moscow")
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class Shift(Base):
    __tablename__ = "shifts"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int]
    user_full_name: Mapped[str] = mapped_column(String(255))
    pvz_id: Mapped[int]
    pvz_name: Mapped[str] = mapped_column(String(255))
    shift_role: Mapped[str | None] = mapped_column(String(64))
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="active")
    income: Mapped[float] = mapped_column(Float, default=0.0)
    box_count: Mapped[int] = mapped_column(default=0)
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    pkg_mailka: Mapped[int] = mapped_column(default=0)
    pkg_medium: Mapped[int] = mapped_column(default=0)
    pkg_large: Mapped[int] = mapped_column(default=0)
    tape: Mapped[int] = mapped_column(default=0)
    re_16_25: Mapped[int] = mapped_column(default=0)
    re_25_40: Mapped[int] = mapped_column(default=0)
    re_30_40: Mapped[int] = mapped_column(default=0)
    re_50_60: Mapped[int] = mapped_column(default=0)
    re_70_80: Mapped[int] = mapped_column(default=0)
    next_staff_name: Mapped[str | None] = mapped_column(String(255))
    next_staff_phone: Mapped[str | None] = mapped_column(String(64))
    fine_amount: Mapped[int] = mapped_column(default=0)
    fine_reason: Mapped[str] = mapped_column(String(255), default="")
    is_manual: Mapped[bool | None] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(index=True)
    title: Mapped[str] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(32), default="info")
    read: Mapped[bool] = mapped_column(default=False)
    requester_id: Mapped[int | None]
    pvz_id: Mapped[int | None]
    status: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class StandaloneFine(Base):
    __tablename__ = "standalone_fines"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(index=True)
    user_full_name: Mapped[str] = mapped_column(String(255))
    amount: Mapped[int]
    reason: Mapped[str] = mapped_column(String(255))
    shift_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class SeasonalPrize(Base):
    __tablename__ = "seasonal_prizes"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user_full_name: Mapped[str] = mapped_column(String(255))
    season: Mapped[str] = mapped_column(String(64))
    rank: Mapped[int] = mapped_column(Integer)
    amount: Mapped[int] = mapped_column(Integer)
    congratulations: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class UserApplication(Base):
    __tablename__ = "user_applications"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(index=True)
    user_full_name: Mapped[str] = mapped_column(String(255))
    type: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    is_signed: Mapped[bool] = mapped_column(default=False)
    telegram_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    original_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class PVZSchedule(Base):
    __tablename__ = "pvz_schedules"
    id = Column(Integer, primary_key=True, index=True)
    pvz_id = Column(Integer, ForeignKey("pvz.id", ondelete="CASCADE"), nullable=False)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)
    data = Column(JSON, nullable=False)
    __table_args__ = (UniqueConstraint("pvz_id", "year", "month", name="_pvz_year_month_uc"),)

class StoredFile(Base):
    __tablename__ = "stored_files"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    telegram_file_id: Mapped[str] = mapped_column(String(255))
    original_name: Mapped[str] = mapped_column(String(500))
    content_type: Mapped[str | None] = mapped_column(String(255))
    uploaded_by: Mapped[int]
    file_category: Mapped[str | None] = mapped_column(String(100))
    pvz_id: Mapped[int | None]
    shift_id: Mapped[int | None]
    report_type: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class UserPushSubscription(Base):
    __tablename__ = "user_push_subscriptions"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(index=True)
    subscription_data: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class MaxAuthSession(Base):
    __tablename__ = "max_auth_sessions"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    max_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class ShiftRate(Base):
    __tablename__ = "shift_rates"
    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    rate: Mapped[int] = mapped_column(default=0)

def get_rate_for_role(db: Session, role: str | None) -> int:
    role = role or "main_employee"
    rate_obj = db.scalar(select(ShiftRate).where(ShiftRate.role == role))
    return rate_obj.rate if rate_obj else 0

def check_and_add_application_columns():
    try:
        inspector = inspect(engine)
        columns_users = [col["name"] for col in inspector.get_columns("users")]
        if columns_users:
            if "vk_id" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN vk_id VARCHAR(64) UNIQUE"))
            if "timezone" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN timezone VARCHAR(64) DEFAULT 'Europe/Moscow'"))
            if "avatar_path" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN avatar_path TEXT"))
            if "avatar_message_id" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN avatar_message_id INTEGER"))
            if "yandex_id" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN yandex_id VARCHAR(64) UNIQUE"))
            if "max_id" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN max_id VARCHAR(64) UNIQUE"))
            if "max_token" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN max_token VARCHAR(64)"))
            if "pin_code_hash" not in columns_users:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE users ADD COLUMN pin_code_hash VARCHAR(255)"))
    except Exception as e:
        print(f"[MIGRATION-ERROR] Ошибка при проверке схемы базы данных: {e}")

try:
    Base.metadata.create_all(bind=engine)
    check_and_add_application_columns()
    
    with SessionLocal() as db:
        for r_name, r_val in [("main_employee", 0), ("additional_employee", 0)]:
            if not db.scalar(select(ShiftRate).where(ShiftRate.role == r_name)):
                db.add(ShiftRate(role=r_name, rate=r_val))
        db.commit()
except Exception as db_err:
    print(f"[DB-INIT-ERROR] {db_err}")
    raise db_err

class BaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True)

class TokenResponse(BaseSchema): access_token: str; refresh_token: str = ""; token_type: str = "bearer"
class LoginRequest(BaseSchema): login: str; password: str
class AdminLoginRequest(BaseSchema): username: str; password: str
class UpdateSelectedPvz(BaseSchema): pvz_id: int | None = None
class UpdateLiteModeRequest(BaseSchema): lite_mode: bool
class CreatePVZRequest(BaseSchema): name: str; address: str; allowed_ips: str | None = None; manager_user_id: int | None = None; timezone: str | None = "Europe/Moscow"
class ResolveAccessRequest(BaseSchema): status: str; reason: str | None = None
class IssueFineRequest(BaseSchema): user_id: int; amount: int; reason: str; shift_id: int | None = None
class AssignEmployeeRequest(BaseSchema): pvz_id: int; full_name: str; phone: str
class ApplicationCreate(BaseSchema): type: str; text: str; is_signed: bool
class ScheduleUpdate(BaseSchema): data: Dict[str, Any]
class TelegramBindRequest(BaseSchema): token: str; telegram_id: str

class TelegramMobileLoginRequest(BaseModel):
    id_token: str = Field(..., description="ID Token (JWT), полученный от Telegram Native Login")

class TelegramMobileBindRequest(BaseModel):
    id_token: str = Field(..., description="ID Token (JWT), полученный от Telegram Native Login")

class ResolveAppRequest(BaseSchema): status: str; reason: str | None = None
class BulkDeleteRequest(BaseSchema): ids: list[int]
class RequestResetRequest(BaseSchema): phone: str
class ResetPasswordRequest(BaseSchema): token: str; new_password: str

class VerifyPinRequest(BaseSchema):
    pin_code: str

class SetPinCodeRequest(BaseSchema):
    pin_code: str

class SendPinResetCodeRequest(BaseModel):
    email: EmailStr

class ResetPinCodeRequest(BaseModel):
    email: EmailStr
    code: str
    new_pin_code: str

class MaxBindRequest(BaseSchema):
    token: str
    max_id: str

class MaxBindPhoneRequest(BaseSchema):
    phone: str
    max_id: str

class MaxAssociateRequest(BaseSchema):
    token: str
    max_id: str

class UpdateShiftRatesRequest(BaseModel): main_employee: int; additional_employee: int

class WebAuthnRegisterVerifyRequest(BaseModel):
    credential_id: str
    public_key: str

class WebAuthnLoginVerifyRequest(BaseModel):
    credential_id: str

class OAuthLoginRequest(BaseModel):
    provider: Literal["yandex", "telegram", "vk", "mailru", "google"]
    uid: str | None = None
    code: str | None = None
    code_verifier: str | None = None
    state: str | None = None
    device_id: str | None = None
    email: str | None = None
    redirect_uri: str | None = None
    telegram_data: dict | None = None 
    id_token: str | None = None

class VkBindRequest(BaseModel):
    code: str | None = None
    code_verifier: str | None = None
    state: str | None = None
    device_id: str | None = None
    redirect_uri: str | None = None
    uid: str | None = None

class VkMobileBindRequest(BaseModel):
    access_token: str = Field(..., description="OAuth access_token, полученный из VK ID SDK в Android")

class VkMobileLoginRequest(BaseModel):
    access_token: str = Field(..., description="OAuth access_token, полученный из VK ID SDK в Android")

class SendCodeRequest(BaseModel):
    email: EmailStr

class VerifyCodeRequest(BaseModel):
    email: EmailStr
    code: str

class UpdateTimezoneRequest(BaseModel):
    timezone: str

class YandexBindRequest(BaseModel):
    code: str

class YandexMobileBindRequest(BaseModel):
    access_token: str = Field(..., description="OAuth access_token, полученный из Yandex SDK в Android")

class YandexMobileLoginRequest(BaseModel):
    access_token: str = Field(..., description="OAuth access_token, полученный из Yandex SDK в Android")

class UpdateProfileRequest(BaseSchema):
    full_name: str; birth_date: str; phone: str; address: str; bank_name: str; card_number: str; timezone: str | None = "Europe/Moscow"
    @field_validator("phone", "card_number", mode="before")
    def clean_digits(cls, v): return re.sub(r"\D", "", v) if v else v

class UpdateUserRoleRequest(BaseSchema):
    user_id: int; role: str
    @field_validator("role")
    def validate_role(cls, v):
        role = "owner" if v.lower() == "admin" else v.lower()
        if role not in ALLOWED_USER_ROLES: raise ValueError("Invalid role")
        return role

class SeasonalPrizeOut(BaseSchema):
    id: int
    season: str
    rank: int
    amount: int
    congratulations: str
    created_at: datetime

class UserOut(BaseSchema):
    id: int; login: str; email: EmailStr; role: str; is_active: bool; lite_mode: bool = False
    use_bottom_menu: bool = True
    selected_pvz_id: int | None = None; selected_pvz_expires_at: datetime | None = None
    full_name: str | None = None; phone: str | None = None; birth_date: str | None = None
    address: str | None = None; bank_name: str | None = None; card_number: str | None = None
    passport_url: str | None = None; registration_url: str | None = None; inn_url: str | None = None; snils_url: str | None = None
    avatar_url: str | None = None; avatar_path: str | None = None; timezone: str | None = "Europe/Moscow"
    assigned_pvz_ids: list[int] = []; telegram_id: str | None = None
    max_id: str | None = None
    yandex_id: str | None = None; vk_id: str | None = None; google_id: str | None = None; mailru_id: str | None = None
    is_email_verified: bool = False; created_at: datetime
    main_shifts_count: int = 0
    additional_shifts_count: int = 0
    has_active_shift: bool = False
    has_pin_code: bool = False
    seasonal_prizes: list[SeasonalPrizeOut] = []



class NotificationOut(BaseSchema):
    id: int; user_id: int; title: str; text: str; type: str; read: bool
    requester_id: int | None = None; pvz_id: int | None = None; status: str | None = None; created_at: datetime

class PVZOut(BaseSchema):
    id: int; name: str; address: str; allowed_ips: str | None = None; manager_user_id: int | None = None; timezone: str | None = "Europe/Moscow"
    has_active_shift: bool; is_active: bool; created_at: datetime

class UpdatePVZRequest(BaseSchema):
    name: str | None = None; address: str | None = None; allowed_ips: str | None = None
    manager_user_id: int | None = None; has_active_shift: bool | None = None; timezone: str | None = None; is_active: bool | None = None

class ShiftStats(BaseSchema):
    pkg_mailka: int = 0; pkg_medium: int = 0; pkg_large: int = 0; tape: int = 0
    re_16_25: int = 0; re_25_40: int = 0; re_30_40: int = 0; re_50_60: int = 0; re_70_80: int = 0

class ShiftOpenRequest(BaseSchema): pvz_id: int; shift_role: str; box_count: int
class ShiftCloseRequest(ShiftStats): shift_id: int; rating: float | None = None; next_staff_name: str | None = None; next_staff_phone: str | None = None

class ShiftOut(ShiftStats, BaseSchema):
    id: int; user_id: int; user_full_name: str; pvz_id: int; pvz_name: str; shift_role: str | None = None
    start_time: datetime; end_time: datetime | None = None; status: str; income: float; rating: float | None = None 
    box_count: int; next_staff_name: str | None = None; next_staff_phone: str | None = None
    fine_amount: int = 0; fine_reason: str = ""
    is_manual: bool | None = False

class ManualShiftRequest(BaseSchema): 
    user_id: int; pvz_id: int; start_time: datetime; end_time: datetime; income: float
    shift_role: str | None = "main_employee"

class StoredFileOut(BaseSchema):
    id: int; telegram_file_id: str; original_name: str; content_type: str | None
    uploaded_by: int; file_category: str | None; pvz_id: int | None = None; report_type: str | None = None; created_at: datetime

class UpdateMenuPreferenceRequest(BaseModel):
    use_bottom_menu: bool

class PushSubscriptionModel(BaseSchema):
    endpoint: str
    keys: dict

class AwardSeasonalPrizeRequest(BaseModel):
    user_id: int
    season: str
    rank: int
    amount: int
    congratulations: str

class IssuePrizeRequest(BaseSchema):
    user_id: int
    amount: int
    congratulations: str
    season: str | None = "Премия"
    rank: int | None = 0

def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try: yield db
    finally: db.close()

def save_obj(db: Session, obj: Any) -> Any:
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj

def get_or_404(db: Session, model: Any, obj_id: int, msg: str = "Не найдено"):
    if not (obj := db.get(model, obj_id)): 
        raise HTTPException(404, msg)
    return obj

def ensure_utc(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else (dt.astimezone(timezone.utc) if dt else None)

# --- АСИНХРОННЫЙ BCRYPT ДЛЯ ИСКЛЮЧЕНИЯ БЛОКИРОВОК EVENT LOOP ---
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

def verify_password(p: str, h: str) -> bool:
    return bcrypt.checkpw(p.encode(), h.encode())

async def hash_password_async(password: str) -> str:
    return await anyio.to_thread.run_sync(hash_password, password)

async def verify_password_async(p: str, h: str) -> bool:
    return await anyio.to_thread.run_sync(verify_password, p, h)

def file_url(p: str | None) -> str | None: return f"/files/{Path(p).name}" if p else None
def shift_stats(obj) -> dict: return {k: getattr(obj, k) for k in SHIFT_KEYS}

def create_access_token(sub: str, exp_delta: timedelta, role: str | None = None) -> str:
    data = {"sub": sub, "exp": now_utc() + exp_delta}
    if role: data["role"] = role
    return jwt.encode(data, SECRET_KEY, algorithm=ALGORITHM)

def create_refresh_token(sub: str, exp_delta: timedelta) -> tuple[str, str, datetime]:
    exp, jti = now_utc() + exp_delta, uuid.uuid4().hex
    return jwt.encode({"sub": sub, "exp": exp, "jti": jti, "typ": "refresh"}, SECRET_KEY, algorithm=ALGORITHM), jti, exp

def decode_token(token: str) -> dict:
    try: return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError: raise HTTPException(401, "Invalid token")

from pywebpush import webpush, WebPushException

def send_web_push(subscription_info: dict, payload_data: dict, sub_id: int | None = None):
    try:
        endpoint = subscription_info.get("endpoint", "")
        parsed_url = urlparse(endpoint)
        audience = f"{parsed_url.scheme}://{parsed_url.netloc}"
        
        claims = VAPID_CLAIMS.copy()
        claims["aud"] = audience

        webpush(
            subscription_info=subscription_info,
            data=json.dumps(payload_data),
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims=claims
        )
    except WebPushException as ex:
        if sub_id and ex.response is not None and ex.response.status_code == 410:
            db = SessionLocal()
            try:
                db.execute(delete(UserPushSubscription).where(UserPushSubscription.id == sub_id))
                db.commit()
            except Exception:
                pass
            finally:
                db.close()

# --- ФОНОВЫЙ WORKER ДЛЯ РАССЫЛКИ WEB PUSH УВЕДОМЛЕНИЙ ---
def dispatch_web_pushes(user_id: int, title: str, text: str, n_id: int, n_type: str):
    db = SessionLocal()
    try:
        subs = db.scalars(select(UserPushSubscription).where(UserPushSubscription.user_id == user_id)).all()
        for sub in subs:
            send_web_push(
                subscription_info=sub.subscription_data,
                payload_data={
                    "title": title,
                    "text": text,
                    "notificationId": n_id,
                    "type": n_type
                },
                sub_id=sub.id
            )
    except Exception as e:
        print(f"[PUSH-ERROR] Ошибка рассылки push-уведомлений: {e}")
    finally:
        db.close()

def broadcast_data_update(event_type: str = "data_updated", data: dict | None = None):
    global MAIN_LOOP
    ws_payload = WSMessage(
        type="data_update",
        event=event_type,
        data=data or {},
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(manager.broadcast(ws_payload))
    except RuntimeError:
        if MAIN_LOOP and MAIN_LOOP.is_running():
            try:
                asyncio.run_coroutine_threadsafe(manager.broadcast(ws_payload), MAIN_LOOP)
            except Exception as err:
                print(f"[WS-BROADCAST-ERROR] {err}")

# Универсальный хелпер создания уведомлений с безопасным планированием отправки Push-уведомлений
def add_notification(
    db: Session, 
    bg_tasks: BackgroundTasks | None, 
    user_id: int, 
    title: str, 
    text_data: str, 
    n_type: str = "info",
    requester_id: int | None = None,
    pvz_id: int | None = None,
    status: str | None = None
) -> Notification:
    global MAIN_LOOP
    n = Notification(
        user_id=user_id,
        title=title,
        text=text_data,
        type=n_type,
        requester_id=requester_id,
        pvz_id=pvz_id,
        status=status
    )
    db.add(n)
    db.commit()
    db.refresh(n)
    
    if bg_tasks:
        bg_tasks.add_task(dispatch_web_pushes, user_id, title, text_data, n.id, n_type)
    else:
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                loop.create_task(anyio.to_thread.run_sync(dispatch_web_pushes, user_id, title, text_data, n.id, n_type))
        except RuntimeError:
            pass

    # Данные для отправки через WebSocket
    ws_payload = WSMessage(
        type="notification",
        event="new_notification",
        data={
            "id": n.id,
            "title": title,
            "text": text_data,
            "type": n_type,
            "requester_id": requester_id,
            "pvz_id": pvz_id,
            "status": status,
            "created_at": n.created_at.isoformat() if n.created_at else None
        },
        timestamp=datetime.now(timezone.utc).isoformat()
    )

    # 1. Если отправка происходит из асинхронного контекста (главного потока):
    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            loop.create_task(manager.send_to_user(user_id, ws_payload))
            return n
    except RuntimeError:
        pass

    # 2. Если отправка происходит из дочернего потока (AnyIO worker thread):
    if MAIN_LOOP and MAIN_LOOP.is_running():
        try:
            asyncio.run_coroutine_threadsafe(manager.send_to_user(user_id, ws_payload), MAIN_LOOP)
        except Exception as ws_err:
            print(f"[WS-DISPATCH-ERROR] Ошибка отправки WebSocket из потока: {ws_err}")
    else:
        print("[WS-DISPATCH-ERROR] MAIN_LOOP не активен или не запущен")

    return n

async def upload_to_telegram(file: UploadFile, caption: str | None = None) -> str:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID: 
        raise HTTPException(500, "Хранилище не настроено")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    async with httpx.AsyncClient(timeout=30.0) as client:
        data = {'chat_id': TELEGRAM_STORAGE_CHAT_ID}
        if caption: data['caption'] = caption
        res = await client.post(url, data=data, files={'document': (file.filename, file.file, file.content_type)})
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"): raise HTTPException(500, "Ошибка загрузки файла")
        return result['result']['document']['file_id']

async def upload_avatar_to_telegram(file: UploadFile, caption: str) -> tuple[str, int]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID:
        raise HTTPException(500, "Хранилище не настроено")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    async with httpx.AsyncClient(timeout=30.0) as client:
        data = {'chat_id': TELEGRAM_STORAGE_CHAT_ID, 'caption': caption}
        res = await client.post(url, data=data, files={'document': (file.filename, file.file, file.content_type)})
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"): 
            raise HTTPException(500, "Ошибка загрузки файла")
        msg = result['result']
        
        if 'document' in msg:
            file_id = msg['document']['file_id']
        elif 'sticker' in msg:
            file_id = msg['sticker']['file_id']
        elif 'photo' in msg:
            file_id = msg['photo'][-1]['file_id']
        else:
            raise HTTPException(500, f"Telegram API не вернул ожидаемый file_id: {msg}")
            
        message_id = msg['message_id']
        return file_id, message_id

async def delete_telegram_message(message_id: int):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID or not message_id:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteMessage"
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            await client.post(url, data={"chat_id": TELEGRAM_STORAGE_CHAT_ID, "message_id": message_id})
        except Exception as e:
            print(f"[TG] Не удалось удалить сообщение {message_id}: {e}")

async def upload_files_to_telegram(files: list[UploadFile], caption: str) -> list[str]:
    if len(files) == 1: return [await upload_to_telegram(files[0], caption)]
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"
    media, multipart_files = [], {}
    for i, f in enumerate(files):
        attach = f"file{i}"
        media.append({"type": "document", "media": f"attach://{attach}", **({"caption": caption} if i == len(files)-1 else {})})
        multipart_files[attach] = (f.filename, f.file, f.content_type)
    
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(url, data={"chat_id": TELEGRAM_STORAGE_CHAT_ID, "media": json.dumps(media)}, files=multipart_files)
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"): raise HTTPException(500, "Ошибка отправки файлов")
        return [item["document"]["file_id"] for item in result["result"]]

async def upload_registration_docs_to_telegram(
    user_id: int, login: str, full_name: str,
    passport: UploadFile, registration: UploadFile, inn: UploadFile, snils: UploadFile
) -> list[str]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID: 
        raise HTTPException(500, "Хранилище не настроено")
        
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"
    docs_info = [
        ("passport", passport, "Паспорт"),
        ("registration", registration, "Прописка"),
        ("inn", inn, "ИНН"),
        ("snils", snils, "СНИЛС")
    ]
    media = []
    multipart_files = {}
    
    for i, (key, f, doc_type) in enumerate(docs_info):
        attach = f"file{i}"
        caption = (
            f"👤 ID: {user_id}\n"
            f"📝 Логин: {login}\n"
            f"📋 ФИО: {full_name}\n"
            f"📂 Тип: {doc_type}"
        )
        media.append({
            "type": "document",
            "media": f"attach://{attach}",
            "caption": caption
        })
        await f.seek(0)
        multipart_files[attach] = (f.filename, f.file, f.content_type)
        
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(
            url, 
            data={"chat_id": TELEGRAM_STORAGE_CHAT_ID, "media": json.dumps(media)}, 
            files=multipart_files
        )
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"): 
            raise HTTPException(500, "Ошибка отправки документов")
        return [item["document"]["file_id"] for item in result["result"]]

def _save_file_db(db: Session, tg_id: str, file: UploadFile, user_id: int, cat: str=None, pvz_id: int=None, shift_id: int=None):
    return save_obj(db, StoredFile(telegram_file_id=tg_id, original_name=file.filename, content_type=file.content_type, uploaded_by=user_id, file_category=cat, pvz_id=pvz_id, shift_id=shift_id, report_type=cat))

def get_current_user(creds: HTTPAuthorizationCredentials = Depends(security), db: Session = Depends(get_db)) -> User:
    payload = decode_token(creds.credentials)
    if payload.get("role") == "admin":
        return User(
            id=-1,
            login=str(payload.get("sub", ADMIN_USERNAME)),
            email="admin@system.local",
            role="admin",
            full_name="Администратор",
            is_active=True,
            assigned_pvz_ids=[]
        )
    try: 
        sub_id = int(payload.get("sub", 0))
        user = get_or_404(db, User, sub_id, "User not found")
    except (ValueError, TypeError): 
        raise HTTPException(401, "Invalid token sub")
    
    if user.selected_pvz_expires_at and now_utc() > ensure_utc(user.selected_pvz_expires_at):
        user.selected_pvz_id = user.selected_pvz_expires_at = None
        db.commit()
    return user

def require_roles(roles: set[str]):
    def checker(u: User = Depends(get_current_user)) -> User:
        if u.role not in roles: raise HTTPException(403, "Доступ запрещен")
        return u
    return checker

get_manager_user = require_roles({"manager", "owner", "admin"})

def get_current_admin(creds: HTTPAuthorizationCredentials = Depends(security)) -> str:
    payload = decode_token(creds.credentials)
    if payload.get("role") == "admin" and str(payload.get("sub")) == ADMIN_USERNAME: 
        return ADMIN_USERNAME
    raise HTTPException(403, "Forbidden")

# --- ОПТИМИЗИРОВАННЫЙ СЕРИАЛИЗАТОР СПИСКА ПОЛЬЗОВАТЕЛЕЙ (Исключение N+1 проблемы) ---
def fetch_users_with_stats(db: Session, users: List[User]) -> List[UserOut]:
    if not users:
        return []
    user_ids = [u.id for u in users]
    
    main_counts_query = (
        select(Shift.user_id, text("count(*)"))
        .where(
            Shift.user_id.in_(user_ids),
            Shift.shift_role == "main_employee",
            Shift.status.in_(["closed", "forced_closed"])
        )
        .group_by(Shift.user_id)
    )
    main_counts = dict(db.execute(main_counts_query).all())
    
    add_counts_query = (
        select(Shift.user_id, text("count(*)"))
        .where(
            Shift.user_id.in_(user_ids),
            Shift.shift_role == "additional_employee",
            Shift.status.in_(["closed", "forced_closed"])
        )
        .group_by(Shift.user_id)
    )
    add_counts = dict(db.execute(add_counts_query).all())
    
    active_shift_user_ids = set(db.scalars(select(Shift.user_id).where(Shift.user_id.in_(user_ids), Shift.status == "active")).all())

    # Фильтруем только истинные сезонные победы
    prizes_query = (
        select(SeasonalPrize)
        .where(
            SeasonalPrize.user_id.in_(user_ids),
            SeasonalPrize.rank > 0,
            SeasonalPrize.season != "Премия"
        )
        .order_by(SeasonalPrize.created_at.desc())
    )
    prizes = db.scalars(prizes_query).all()
    prizes_map = {}
    for p in prizes:
        p_out = SeasonalPrizeOut(
            id=p.id,
            season=p.season,
            rank=p.rank,
            amount=p.amount,
            congratulations=p.congratulations,
            created_at=p.created_at
        )
        prizes_map.setdefault(p.user_id, []).append(p_out)
    
    out_list = []
    for u in users:
        dump = {c.name: getattr(u, c.name) for c in User.__table__.columns}
        dump.update({
            "passport_url": file_url(u.passport_path), 
            "registration_url": file_url(u.registration_path),
            "inn_url": file_url(u.inn_path), 
            "snils_url": file_url(u.snils_path),
            "avatar_url": file_url(u.avatar_path),
            "avatar_path": u.avatar_path,
            "main_shifts_count": main_counts.get(u.id, 0),
            "additional_shifts_count": add_counts.get(u.id, 0),
            "has_active_shift": u.id in active_shift_user_ids,
            "seasonal_prizes": prizes_map.get(u.id, [])
        })
        out_list.append(UserOut(**dump))
    return out_list

# Базовая сериализация одного пользователя
def user_to_out(u: User, db: Session | None = None) -> UserOut:
    dump = {c.name: getattr(u, c.name) for c in User.__table__.columns}
    dump.update({
        "passport_url": file_url(u.passport_path), 
        "registration_url": file_url(u.registration_path),
        "inn_url": file_url(u.inn_path), 
        "snils_url": file_url(u.snils_path),
        "avatar_url": file_url(u.avatar_path),
        "avatar_path": u.avatar_path,
        "has_pin_code": bool(u.pin_code_hash)
    })
    if db:
        dump["main_shifts_count"] = db.scalar(select(text("count(*)")).select_from(Shift).where(Shift.user_id == u.id, Shift.shift_role == "main_employee", Shift.status.in_(["closed", "forced_closed"]))) or 0
        dump["additional_shifts_count"] = db.scalar(select(text("count(*)")).select_from(Shift).where(Shift.user_id == u.id, Shift.shift_role == "additional_employee", Shift.status.in_(["closed", "forced_closed"]))) or 0
        
        active_shift = db.scalar(select(Shift.id).where(Shift.user_id == u.id, Shift.status == "active").limit(1))
        dump["has_active_shift"] = bool(active_shift)

        prizes = db.scalars(
            select(SeasonalPrize)
            .where(
                SeasonalPrize.user_id == u.id,
                SeasonalPrize.rank > 0,
                SeasonalPrize.season != "Премия"
            )
            .order_by(SeasonalPrize.created_at.desc())
        ).all()

        dump["seasonal_prizes"] = [
            {
                "id": p.id,
                "season": p.season,
                "rank": p.rank,
                "amount": p.amount,
                "congratulations": p.congratulations,
                "created_at": p.created_at
            }
            for p in prizes
        ]
    else:
        dump["main_shifts_count"] = 0
        dump["additional_shifts_count"] = 0
        dump["has_active_shift"] = False
        dump["seasonal_prizes"] = []
    return UserOut(**dump)

def _format_prize_history(p: SeasonalPrize, db: Session | None = None) -> dict:
    # Сезонная премия — только если место > 0 и season не "Премия"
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
        "date": p.created_at.strftime("%d.%m.%Y") if p.created_at else "",
        "start": p.created_at.strftime("%H:%M") if p.created_at else "",
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "sortDate": p.created_at.isoformat() if p.created_at else None,
        "status": "closed",
        "pvz": "Сезонная премия" if is_seasonal else "Премия"
    }

def _format_history(item: Shift | StandaloneFine, is_shift: bool, db: Session | None = None) -> dict:
    start_time_raw = item.start_time if is_shift else item.created_at
    end_time_raw = getattr(item, "end_time", None)
    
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
            shift_date_str = shift.start_time.strftime("%d.%m.%Y") if shift.start_time else None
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
        "date": start_time_raw.strftime("%d.%m.%Y") if start_time_raw else "", 
        "start": start_time_raw.strftime("%H:%M") if start_time_raw else "", 
        "end": end_time_raw.strftime("%H:%M") if end_time_raw else None,
        "start_time": format_iso(start_time_raw),
        "end_time": format_iso(end_time_raw),
        "created_at": format_iso(item.created_at) if hasattr(item, "created_at") else format_iso(start_time_raw),
        "income": getattr(item, "income", 0), 
        "userName": item.user_full_name,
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
        "fines": shift_fines_list
    }
    return {**base, **(shift_stats(item) if is_shift else ShiftStats().model_dump())}

def _issue_fine_logic(data: IssueFineRequest, db: Session, bg_tasks: BackgroundTasks | None = None):
    user = get_or_404(db, User, data.user_id, "Пользователь не найден")
    
    fine = StandaloneFine(
        user_id=user.id,
        user_full_name=user.full_name or user.login,
        amount=data.amount,
        reason=data.reason,
        shift_id=data.shift_id
    )
    db.add(fine)
    db.flush()
    
    if data.shift_id:
        shift = get_or_404(db, Shift, data.shift_id, "Смена не найдена")
        shift.fine_amount += data.amount
        shift.fine_reason = f"{shift.fine_reason}; {data.reason}" if shift.fine_reason else data.reason
        db.add(shift)
        
        add_notification(
            db, bg_tasks, shift.user_id, "Начислен штраф на смене",
            f"ПВЗ «{shift.pvz_name}». Сумма: {data.amount} руб. Причина: {data.reason}",
            "error"
        )
        db.commit()
        return {
            "id": fine.id, 
            "user_id": fine.user_id, 
            "userName": fine.user_full_name, 
            "shift_id": shift.id, 
            "shift_pvz_name": shift.pvz_name, 
            "amount": data.amount, 
            "reason": data.reason, 
            "created_at": fine.created_at,
            "shift_date": shift.start_time.strftime("%d.%m.%Y") if shift.start_time else None,
            "shift_pvz": shift.pvz_name
        }
    
    add_notification(
        db, bg_tasks, user.id, "Вам выписан штраф",
        f"Сумма: {data.amount} руб. Причина: {data.reason}",
        "error"
    )
    db.commit()
    return {
        "id": fine.id, 
        "user_id": fine.user_id, 
        "userName": fine.user_full_name, 
        "shift_id": None, 
        "shift_pvz_name": None, 
        "amount": fine.amount, 
        "reason": fine.reason, 
        "created_at": fine.created_at
    }

def _manual_shift_logic(data: ManualShiftRequest, db: Session, bg_tasks: BackgroundTasks | None = None):
    user, pvz = get_or_404(db, User, data.user_id), get_or_404(db, PVZ, data.pvz_id)
    s_time = ensure_utc(data.start_time)
    e_time = ensure_utc(data.end_time)
    
    user_tz = user.timezone or "Europe/Moscow"
    display_date = s_time.astimezone(get_safe_tz(user_tz)).strftime("%d.%m.%Y")
    
    s = Shift(
        user_id=user.id, 
        user_full_name=user.full_name or user.login, 
        pvz_id=pvz.id, 
        pvz_name=pvz.name, 
        shift_role=data.shift_role, 
        start_time=s_time, 
        end_time=e_time, 
        status="closed", 
        income=data.income, 
        box_count=0, 
        is_manual=True
    )
    db.add(s)
    db.flush()
    
    add_notification(
        db, bg_tasks, user.id, "Добавлена ручная смена",
        f"Вам была добавлена смена на ПВЗ «{pvz.name}» за {display_date}. Начислено: {data.income} руб.",
        "success"
    )
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return s

def _issue_prize_logic(data: IssuePrizeRequest, db: Session, bg_tasks: BackgroundTasks | None = None):
    user = get_or_404(db, User, data.user_id, "Пользователь не найден")
    season_val = data.season or "Премия"
    rank_val = data.rank or 0

    if rank_val > 0 and season_val != "Премия":
        existing = db.scalar(select(SeasonalPrize).where(SeasonalPrize.season == season_val, SeasonalPrize.rank == rank_val))
        if existing:
            raise HTTPException(400, f"Премия за {rank_val}-е место в сезоне {season_val} уже была выплачена")

    prize = SeasonalPrize(
        user_id=user.id,
        user_full_name=user.full_name or user.login,
        season=season_val,
        rank=rank_val,
        amount=data.amount,
        congratulations=data.congratulations
    )
    db.add(prize)
    db.flush()

    add_notification(
        db, bg_tasks, user.id, "🏆 Выплачена премия!",
        f"Вам начислена премия в размере {data.amount} руб. Причина: {data.congratulations}",
        "success"
    )
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return _format_prize_history(prize, db)

def _assign_emp_logic(data: AssignEmployeeRequest, db: Session, bg_tasks: BackgroundTasks | None = None, manager_id: int | None = None):
    pvz = get_or_404(db, PVZ, data.pvz_id, "ПВЗ не найден")
    if manager_id and pvz.manager_user_id != manager_id: raise HTTPException(403, "Не ваш ПВЗ")
    if not (emp := db.scalar(select(User).where(User.full_name == data.full_name, User.phone == data.phone))):
        raise HTTPException(404, "Сотрудник не найден")
    if data.pvz_id not in emp.assigned_pvz_ids: 
        emp.assigned_pvz_ids = emp.assigned_pvz_ids + [data.pvz_id]
        
    add_notification(
        db, bg_tasks, emp.id, "Новое назначение на ПВЗ",
        f"Вы были успешно прикреплены к ПВЗ «{pvz.name}».",
        "success"
    )
    db.commit()
    return {"status": "success"}

def broadcast_pvz_shift_status(pvz_id: int, has_active_shift: bool):
    global MAIN_LOOP
    ws_payload = WSMessage(
        type="pvz",
        event="shift_status_updated",
        data={
            "pvz_id": pvz_id,
            "has_active_shift": has_active_shift
        },
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(manager.broadcast(ws_payload))
    except RuntimeError:
        if MAIN_LOOP and MAIN_LOOP.is_running():
            try:
                asyncio.run_coroutine_threadsafe(manager.broadcast(ws_payload), MAIN_LOOP)
            except Exception as err:
                print(f"[WS-SHIFT-STATUS-ERROR] {err}")

@app.post("/auth/register", response_model=UserOut, status_code=201)
@limiter.limit("5/minute")
async def register(
    request: Request,
    login: str=Form(...), email: EmailStr=Form(...), password: str=Form(None),
    full_name: str=Form(...), phone: str=Form(...), birth_date: str=Form(...), 
    address: str=Form(...), bank_name: str=Form(...), card_number: str=Form(...), 
    passport: UploadFile=File(...), registration: UploadFile=File(...), 
    inn: UploadFile=File(...), snils: UploadFile=File(...),
    yandex_id: str | None=Form(None), telegram_id: str | None=Form(None),
    google_id: str | None=Form(None), mailru_id: str | None=Form(None),
    vk_id: str | None=Form(None),
    max_id: str | None=Form(None),
    pin_code: str | None=Form(None),
    timezone: str = Form("Europe/Moscow"),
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
    if len(card_clean) < 12: raise HTTPException(400, "Некорректная карта")
    
    p_hash = await hash_password_async(password) if password else ""
    pin_hash = None
    if pin_code and pin_code.strip():
        clean_pin = pin_code.strip()
        if not re.match(r"^\d{6}$", clean_pin):
            raise HTTPException(400, "ПИН-код должен состоять из 6 цифр")
        pin_hash = await hash_password_async(clean_pin)
    is_verified = bool(google_id or mailru_id or yandex_id or vk_id)
        
    u = User(
        login=clean_login, 
        email=clean_email, 
        password_hash=p_hash,
        pin_code_hash=pin_hash, 
        full_name=full_name.strip(), 
        phone=phone_clean, 
        birth_date=birth_date.strip(), 
        address=address.strip(), 
        bank_name=bank_name.strip(), 
        card_number=card_clean,
        yandex_id=yandex_id,
        telegram_id=telegram_id,
        google_id=google_id,
        mailru_id=mailru_id,
        vk_id=vk_id,
        max_id=max_id,
        is_email_verified=is_verified,
        timezone=timezone,
        passport_path="", 
        registration_path="", 
        inn_path="", 
        snils_path=""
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
    
    _save_file_db(db, paths[0], passport, u.id, "passport")
    _save_file_db(db, paths[1], registration, u.id, "registration")
    _save_file_db(db, paths[2], inn, u.id, "inn")
    _save_file_db(db, paths[3], snils, u.id, "snils")
    
    return user_to_out(save_obj(db, u), db)

@app.post("/auth/verify-pin", response_model=TokenResponse)
@limiter.limit("10/minute")
async def verify_pin(request: Request, data: VerifyPinRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not u.pin_code_hash:
        raise HTTPException(400, "ПИН-код не установлен")
        
    clean_pin = data.pin_code.strip()
    if not re.match(r"^\d{6}$", clean_pin):
        raise HTTPException(400, "ПИН-код должен состоять из 6 цифр")
        
    is_valid = await verify_password_async(clean_pin, u.pin_code_hash)
    if not is_valid:
        raise HTTPException(400, "Неверный ПИН-код")
        
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )

@app.post("/auth/set-pin-code")
async def set_pin_code(data: SetPinCodeRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    clean_pin = data.pin_code.strip()
    if not re.match(r"^\d{6}$", clean_pin):
        raise HTTPException(400, "ПИН-код должен состоять из 6 цифр")
        
    u.pin_code_hash = await hash_password_async(clean_pin)
    db.commit()
    return {"status": "success", "message": "ПИН-код успешно сохранен"}

@app.post("/auth/send-pin-reset-code")
@limiter.limit("3/minute")
async def send_pin_reset_code(request: Request, data: SendPinResetCodeRequest, db: Session = Depends(get_db)):
    clean_email = data.email.strip().lower()
    user = db.scalar(select(User).where(User.email == clean_email))
    if not user:
        raise HTTPException(404, "Пользователь с такой почтой не найден")
        
    code = f"{random.randint(100000, 999999)}"
    user.email_verification_code = code
    db.commit()
    
    html_body = f"""
    <div style="font-family: sans-serif; padding: 20px; max-width: 500px; margin: auto; background: #0f172a; color: #ffffff; border-radius: 16px; text-align: center;">
      <h2 style="color: #10b981;">Сброс ПИН-кода NikelPoint</h2>
      <p>Ваш одноразовый код подтверждения для сброса ПИН-кода:</p>
      <div style="display: inline-block; background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); padding: 12px 30px; font-size: 24px; font-weight: bold; letter-spacing: 4px; color: #34d399; border-radius: 8px; margin: 16px 0;">
        {code}
      </div>
    </div>
    """
    
    success = await send_email_via_mailersend(to_email=user.email, subject="Сброс ПИН-кода — NikelPoint", html_content=html_body)
    if not success:
        return {"status": "dev_mode", "message": "Код выведен в консоль.", "code": code}
    return {"status": "success", "message": "Код отправлен на почту."}

@app.post("/auth/reset-pin-code", response_model=TokenResponse)
async def reset_pin_code(data: ResetPinCodeRequest, db: Session = Depends(get_db)):
    clean_email = data.email.strip().lower()
    user = db.scalar(select(User).where(User.email == clean_email))
    if not user:
        raise HTTPException(404, "Пользователь не найден")
        
    if not user.email_verification_code or user.email_verification_code != data.code.strip():
        raise HTTPException(400, "Неверный код сброса")
        
    clean_pin = data.new_pin_code.strip()
    if not re.match(r"^\d{6}$", clean_pin):
        raise HTTPException(400, "ПИН-код должен состоять из 6 цифр")
        
    user.pin_code_hash = await hash_password_async(clean_pin)
    user.email_verification_code = None
    
    add_notification(db, None, user.id, "ПИН-код изменен", "ПИН-код учетной записи был успешно изменен.", "info")
    db.commit()
    
    tok, jti, exp = create_refresh_token(str(user.id), timedelta(days=30))
    db.add(RefreshToken(user_id=user.id, token_jti=jti, expires_at=exp))
    db.commit()
    
    return TokenResponse(
        access_token=create_access_token(str(user.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )

@app.post("/auth/webauthn/register-options")
async def webauthn_register_options(u: User = Depends(get_current_user)):
    challenge = base64.urlsafe_b64encode(os.urandom(32)).decode("utf-8").rstrip("=")
    return {
        "challenge": challenge,
        "user_id": str(u.id),
        "user_name": u.full_name or u.login,
        "rp_name": "NikelPoint"
    }

@app.post("/auth/webauthn/register-verify")
async def webauthn_register_verify(data: WebAuthnRegisterVerifyRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    existing = db.scalar(select(UserBiometric).where(UserBiometric.credential_id == data.credential_id))
    if not existing:
        bio = UserBiometric(
            user_id=u.id,
            credential_id=data.credential_id,
            public_key=data.public_key
        )
        db.add(bio)
        db.commit()
    return {"status": "success", "message": "Отпечаток пальца успешно привязан"}

@app.post("/auth/webauthn/login-options")
async def webauthn_login_options():
    challenge = base64.urlsafe_b64encode(os.urandom(32)).decode("utf-8").rstrip("=")
    return {"challenge": challenge}

@app.post("/auth/webauthn/login-verify", response_model=TokenResponse)
async def webauthn_login_verify(data: WebAuthnLoginVerifyRequest, db: Session = Depends(get_db)):
    bio = db.scalar(select(UserBiometric).where(UserBiometric.credential_id == data.credential_id))
    if not bio:
        raise HTTPException(400, "Биометрический ключ не найден или не привязан")
        
    u = db.get(User, bio.user_id)
    if not u or not u.is_active:
        raise HTTPException(403, "Пользователь неактивен")
        
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    db.add(RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    db.commit()
    
    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )

@app.post("/auth/login", response_model=TokenResponse)
@limiter.limit("10/minute")
async def login(request: Request, data: LoginRequest, db: Session = Depends(get_db)):
    u = db.scalar(select(User).where((User.login == data.login) | (User.email == data.login.lower())))
    if not u or not u.password_hash:
        raise HTTPException(401, "Неверные данные")
        
    is_valid = await verify_password_async(data.password, u.password_hash)
    if not is_valid:
        raise HTTPException(401, "Неверные данные")
        
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@app.post("/auth/oauth-login")
async def oauth_login(data: OAuthLoginRequest, db: Session = Depends(get_db)):
    u = None
    target_uid = data.uid
    target_email = data.email

    clean_redirect_uri = (data.redirect_uri or "https://nikelpoint-frontend.vercel.app/auth/oauth/vk/callback").rstrip('/')

    if data.provider == "yandex":
        if data.code:
            async with httpx.AsyncClient(timeout=10.0) as client:
                token_res = await client.post(
                    "https://oauth.yandex.ru/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": data.code,
                        "client_id": YANDEX_CLIENT_ID,
                        "client_secret": YANDEX_CLIENT_SECRET,
                        "redirect_uri": clean_redirect_uri
                    }
                )
                if not token_res.is_success:
                    return {"register": True, "provider": "yandex", "uid": None, "email": ""}
                token_data = token_res.json()
                access_token = token_data.get("access_token")
                profile_res = await client.get(
                    "https://login.yandex.ru/info",
                    headers={"Authorization": f"OAuth {access_token}"}
                )
                if not profile_res.is_success:
                    return {"register": True, "provider": "yandex", "uid": None, "email": ""}
                profile_data = profile_res.json()
                target_uid = str(profile_data.get("id"))
                target_email = profile_data.get("default_email") or (
                    profile_data.get("emails")[0] if profile_data.get("emails") else None
                )
        if not target_uid:
            return {"register": True, "provider": "yandex", "uid": None, "email": ""}
            
        u = db.scalar(select(User).where(User.yandex_id == target_uid))
        if not u and target_email:
            u = db.scalar(select(User).where(User.email == target_email.lower()))
            if u:
                u.yandex_id = target_uid
                u.is_email_verified = True
                db.commit()
                db.refresh(u)
            else:
                return {"register": True, "provider": "yandex", "uid": target_uid, "email": target_email}
        elif not u:
            return {"register": True, "provider": "yandex", "uid": target_uid, "email": target_email or ""}

    elif data.provider == "vk":
        if data.code:
            # Для мобильного приложения используем переданный redirect_uri (vk54716282://vk.ru/blank.html)
            redirect_uri = data.redirect_uri or clean_redirect_uri

            target_uid, target_email = await exchange_vk_code_for_user_info(
                code=data.code,
                code_verifier=data.code_verifier,
                device_id=data.device_id,
                redirect_uri=redirect_uri,
                state=data.state
            )

        if not target_uid:
            return {"register": True, "provider": "vk", "uid": None, "email": ""}

        u = db.scalar(select(User).where(User.vk_id == target_uid))

        # Авто-связывание по Email
        if not u and target_email:
            u = db.scalar(select(User).where(User.email == target_email.lower()))
            if u:
                u.vk_id = target_uid
                u.is_email_verified = True
                db.commit()
                db.refresh(u)
            else:
                return {"register": True, "provider": "vk", "uid": target_uid, "email": target_email}
        elif not u:
            return {"register": True, "provider": "vk", "uid": target_uid, "email": target_email or ""}

    elif data.provider == "telegram":
        if not data.id_token:
            raise HTTPException(400, "Отсутствует id_token Telegram")
        
        payload = await verify_telegram_id_token(data.id_token, TELEGRAM_CLIENT_ID)
        
        target_uid = str(payload.get("id") or payload.get("sub"))
        username = payload.get("preferred_username") or ""

        if not target_uid:
            raise HTTPException(400, "Не удалось извлечь UID из токена Telegram")

        u = db.scalar(select(User).where(User.telegram_id == target_uid))
        if not u:
            return {"register": True, "provider": "telegram", "uid": target_uid, "username": username}

    elif data.provider == "google":
        u = db.scalar(select(User).where(User.google_id == data.uid))
    elif data.provider == "mailru":
        u = db.scalar(select(User).where(User.mailru_id == data.uid))
        
    if not u:
        raise HTTPException(404, "Пользователя не существует")
    if not u.is_active:
        raise HTTPException(403, "Аккаунт деактивирован")
        
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )

@app.post("/auth/vk-bind")
async def bind_vk(data: VkBindRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Привязка VK ID к текущему профилю (работает как с готовым uid, так и через обмен code с PKCE).
    """
    target_uid = data.uid

    if not target_uid and data.code:
        redirect_uri = data.redirect_uri or "vk54716282://vk.ru/blank.html"
        target_uid, _ = await exchange_vk_code_for_user_info(
            code=data.code,
            code_verifier=data.code_verifier,
            device_id=data.device_id,
            redirect_uri=redirect_uri,
            state=data.state
        )

    if not target_uid:
        raise HTTPException(400, "Не удалось определить VK ID пользователя")

    existing = db.scalar(select(User).where(User.vk_id == target_uid, User.id != u.id))
    if existing:
        raise HTTPException(400, "Этот VK ID уже привязан к другому аккаунту")

    u.vk_id = target_uid
    db.commit()
    return {"status": "success", "vk_id": target_uid}

@app.post("/auth/vk-bind-mobile")
async def bind_vk_mobile(
    data: VkMobileBindRequest,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Привязка VK ID к текущему аккаунту для Android (принимает access_token из VK ID SDK).
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        # Получаем профиль пользователя через API VK
        res = await client.get(
            "https://api.vk.com/method/users.get",
            params={
                "access_token": data.access_token,
                "v": "5.131"
            }
        )
        if not res.is_success:
            raise HTTPException(status_code=400, detail="Недействительный токен ВКонтакте")

        res_data = res.json()
        if "error" in res_data:
            raise HTTPException(status_code=400, detail=f"Ошибка VK API: {res_data['error'].get('error_msg')}")

        users = res_data.get("response", [])
        if not users:
            raise HTTPException(status_code=400, detail="Не удалось определить профиль ВКонтакте")

        vk_uid = str(users[0]["id"])

        # Проверяем, не привязан ли VK ID к другому пользователю
        existing = db.scalar(select(User).where(User.vk_id == vk_uid, User.id != u.id))
        if existing:
            raise HTTPException(status_code=400, detail="Этот VK ID уже привязан к другому аккаунту")

        u.vk_id = vk_uid
        db.commit()

        return {
            "status": "success",
            "message": "Аккаунт ВКонтакте успешно привязан",
            "vk_id": vk_uid
        }


@app.post("/auth/vk-login-mobile")
async def login_vk_mobile(
    data: VkMobileLoginRequest,
    db: Session = Depends(get_db)
):
    """
    Вход / регистрация через ВКонтакте для Android (поддержка VK ID SDK 2.7.2).
    """
    target_uid = None
    target_email = ""

    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. Пробуем получить профиль через VK ID User Info API (VK ID 2.0)
        client_id = VK_CLIENT_ID_ANDROID or VK_CLIENT_ID
        res_id = await client.post(
            "https://id.vk.ru/oauth2/user_info",
            data={
                "client_id": client_id,
                "access_token": data.access_token
            }
        )
        if res_id.is_success and "user" in res_id.json():
            user_data = res_id.json()["user"]
            target_uid = str(user_data.get("user_id"))
            target_email = user_data.get("email", "")
        else:
            # 2. Фолбэк на классический VK API (/method/users.get)
            res = await client.get(
                "https://api.vk.com/method/users.get",
                params={"access_token": data.access_token, "v": "5.131"}
            )
            if res.is_success:
                res_data = res.json()
                if "response" in res_data and len(res_data["response"]) > 0:
                    target_uid = str(res_data["response"][0]["id"])

    if not target_uid:
        raise HTTPException(status_code=400, detail="Не удалось определить VK ID пользователя")

    u = db.scalar(select(User).where(User.vk_id == target_uid))

    if not u:
        return {
            "register": True,
            "provider": "vk",
            "uid": target_uid,
            "email": target_email
        }

    if not u.is_active:
        raise HTTPException(status_code=403, detail="Аккаунт деактивирован")

    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))

    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )


@app.delete("/auth/vk-unbind")
def unbind_vk(
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Отвязка аккаунта ВКонтакте.
    """
    if not u.vk_id:
        raise HTTPException(status_code=400, detail="Аккаунт ВКонтакте не привязан")

    u.vk_id = None
    db.commit()
    return {"status": "success", "message": "Аккаунт ВКонтакте успешно отвязан"}


@app.get("/auth/oauth/vk/callback")
async def vk_callback_get(
    request: Request,
    code: str = Query(None),
    code_verifier: str = Query(None),
    device_id: str = Query(None),
    state: str = Query(None),
    error: str = Query(None),
    db: Session = Depends(get_db)
):
    """
    Callback VK ID для веб-версии сайта (через перенаправление редиректа).
    """
    if error or not code:
        return HTMLResponse(content=f"""
            <html>
                <body style="background:#0b1220;color:#fff;font-family:sans-serif;text-align:center;padding-top:50px;">
                    <h2>Ошибка авторизации VK ID</h2>
                    <p>{error or 'Код авторизации не получен'}</p>
                    <script>
                        window.location.href = "nikelpoint://oauth?error={error or 'no_code'}";
                    </script>
                </body>
            </html>
        """)

    redirect_uri = "https://nikelpoint-frontend.vercel.app/auth/oauth/vk/callback"

    target_uid, target_email = await exchange_vk_code_for_user_info(
        code=code,
        code_verifier=code_verifier,
        device_id=device_id,
        redirect_uri=redirect_uri,
        state=state
    )

    if not target_uid:
        return HTMLResponse(content="<h2>Ошибка: не удалось извлечь User ID из ответа VK ID</h2>")

    u = db.scalar(select(User).where(User.vk_id == target_uid))

    if not u and target_email:
        u = db.scalar(select(User).where(User.email == target_email.lower()))
        if u:
            u.vk_id = target_uid
            u.is_email_verified = True
            db.commit()

    if not u:
        redirect_app_url = f"nikelpoint://oauth?register=true&provider=vk&uid={target_uid}&email={target_email or ''}"
    elif not u.is_active:
        redirect_app_url = "nikelpoint://oauth?error=account_disabled"
    else:
        tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
        save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
        access_token = create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
        redirect_app_url = f"nikelpoint://oauth?access_token={access_token}&refresh_token={tok}"

    return HTMLResponse(content=f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <title>Авторизация VK ID</title>
        </head>
        <body style="background:#0b1220;color:#ffffff;display:flex;justify-content:center;align-items:center;height:100vh;font-family:sans-serif;margin:0;">
            <div style="text-align:center;padding:20px;">
                <h2 style="color:#34d399;">Авторизация VK ID завершена!</h2>
                <p>Возвращаемся в приложение NikelPoint...</p>
            </div>
            <script>
                window.location.href = "{redirect_app_url}";
            </script>
        </body>
        </html>
    """)

async def exchange_vk_code_for_user_info(
    code: str,
    code_verifier: str | None,
    device_id: str | None,
    redirect_uri: str,
    state: str | None = None
) -> tuple[str | None, str | None]:
    """
    Обменивает authorization_code на access_token по протоколу VK ID PKCE
    и возвращает (user_id, email).
    """
    client_id = VK_CLIENT_ID_ANDROID or VK_CLIENT_ID or "54716282"
    client_secret = VK_CLIENT_SECRET_ANDROID or VK_CLIENT_SECRET

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "device_id": device_id or "mobile_app",
        "redirect_uri": redirect_uri,
    }
    if client_secret:
        payload["client_secret"] = client_secret
    if code_verifier:
        payload["code_verifier"] = code_verifier
    if state:
        payload["state"] = state

    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. Запрос токена в VK ID
        token_res = await client.post("https://id.vk.ru/oauth2/auth", data=payload)
        if not token_res.is_success:
            print(f"[VK ID PKCE ERROR] Status: {token_res.status_code}, Body: {token_res.text}")
            return None, None

        token_data = token_res.json()
        target_uid = str(token_data.get("user_id") or token_data.get("userId") or "")
        target_email = token_data.get("email") or ""

        # 2. Если email не вернулся в токене, запрашиваем user_info
        if not target_email and token_data.get("access_token"):
            info_res = await client.post(
                "https://id.vk.ru/oauth2/user_info",
                data={
                    "client_id": client_id,
                    "access_token": token_data["access_token"],
                    "device_id": device_id or "mobile_app"
                }
            )
            if info_res.is_success:
                user_info = info_res.json().get("user", {})
                target_email = user_info.get("email", "")

        return target_uid or None, target_email or None

@app.post("/auth/yandex-bind")
async def bind_yandex(data: YandexBindRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    async with httpx.AsyncClient(timeout=10.0) as client:
        token_res = await client.post(
            "https://oauth.yandex.ru/token",
            data={
                "grant_type": "authorization_code",
                "code": data.code,
                "client_id": YANDEX_CLIENT_ID,
                "client_secret": YANDEX_CLIENT_SECRET
            }
        )
        if not token_res.is_success:
            raise HTTPException(400, "Не удалось обменять код Yandex")
        token_data = token_res.json()
        access_token = token_data.get("access_token")

        profile_res = await client.get(
            "https://login.yandex.ru/info",
            headers={"Authorization": f"OAuth {access_token}"}
        )
        if not profile_res.is_success:
            raise HTTPException(400, "Не удалось получить профиль Yandex")
        profile_data = profile_res.json()
        yandex_uid = str(profile_data.get("id"))

        existing = db.scalar(select(User).where(User.yandex_id == yandex_uid, User.id != u.id))
        if existing:
            raise HTTPException(400, "Этот Яндекс ID уже привязан к другому аккаунту")

        u.yandex_id = yandex_uid
        db.commit()
        return {"status": "success", "yandex_id": yandex_uid}

@app.post("/auth/yandex-bind-mobile")
async def bind_yandex_mobile(
    data: YandexMobileBindRequest,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Привязка Yandex ID к текущему авторизованному аккаунту для Android.
    Принимает access_token, полученный через Yandex Login SDK на Android.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        # Проверяем токен в Яндекс API и получаем данные профиля
        profile_res = await client.get(
            "https://login.yandex.ru/info",
            headers={"Authorization": f"OAuth {data.access_token}"}
        )
        if not profile_res.is_success:
            raise HTTPException(status_code=400, detail="Недействительный или просроченный токен Яндекс")

        profile_data = profile_res.json()
        yandex_uid = str(profile_data.get("id"))

        if not yandex_uid:
            raise HTTPException(status_code=400, detail="Не удалось получить Yandex ID из профиля")

        # Проверяем, не привязан ли этот yandex_id к другому пользователю
        existing = db.scalar(select(User).where(User.yandex_id == yandex_uid, User.id != u.id))
        if existing:
            raise HTTPException(status_code=400, detail="Этот Яндекс ID уже привязан к другому аккаунту")

        u.yandex_id = yandex_uid
        u.is_email_verified = True
        db.commit()

        return {
            "status": "success",
            "message": "Яндекс аккаунт успешно привязан",
            "yandex_id": yandex_uid
        }


@app.post("/auth/yandex-login-mobile")
async def login_yandex_mobile(
    data: YandexMobileLoginRequest,
    db: Session = Depends(get_db)
):
    """
    Вход / регистрация через Яндекс для Android.
    Принимает access_token из Yandex SDK.
    Если пользователь найден — возвращает токены авторизации (Access/Refresh).
    Если не найден — возвращает флаг register: True для перенаправления на регистрацию.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        profile_res = await client.get(
            "https://login.yandex.ru/info",
            headers={"Authorization": f"OAuth {data.access_token}"}
        )
        if not profile_res.is_success:
            raise HTTPException(status_code=400, detail="Недействительный токен Яндекс")

        profile_data = profile_res.json()
        target_uid = str(profile_data.get("id"))
        target_email = profile_data.get("default_email") or (
            profile_data.get("emails")[0] if profile_data.get("emails") else None
        )

    if not target_uid:
        raise HTTPException(status_code=400, detail="Не удалось определить Yandex ID")

    # 1. Поиск по Yandex ID
    u = db.scalar(select(User).where(User.yandex_id == target_uid))

    # 2. Если не найден по Yandex ID, пробуем найти по email и автоматически связываем
    if not u and target_email:
        u = db.scalar(select(User).where(User.email == target_email.lower()))
        if u:
            u.yandex_id = target_uid
            u.is_email_verified = True
            db.commit()
            db.refresh(u)

    # 3. Если пользователя все еще нет в БД — отдаем сигнал на регистрацию
    if not u:
        return {
            "register": True,
            "provider": "yandex",
            "uid": target_uid,
            "email": target_email or ""
        }

    if not u.is_active:
        raise HTTPException(status_code=403, detail="Аккаунт деактивирован")

    # Генерация JWT токенов
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))

    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )


@app.delete("/auth/yandex-unbind")
def unbind_yandex(
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Отвязка Яндекс аккаунта от текущей учетной записи.
    Универсально для Web и Android.
    """
    if not u.yandex_id:
        raise HTTPException(status_code=400, detail="Яндекс аккаунт не привязан")

    u.yandex_id = None
    db.commit()
    return {"status": "success", "message": "Яндекс аккаунт успешно отвязан"}

@app.get("/auth/oauth/yandex/callback")
async def yandex_callback_get(
    request: Request,
    code: str = Query(None),
    error: str = Query(None),
    db: Session = Depends(get_db)
):
    if error or not code:
        return HTMLResponse(content=f"""
            <html>
                <body style="background:#0b1220;color:#fff;font-family:sans-serif;text-align:center;padding-top:50px;">
                    <h2>Ошибка авторизации</h2>
                    <p>{error or 'Код авторизации не был получен'}</p>
                    <script>
                        window.location.href = "nikelpoint://oauth?error={error or 'no_code'}";
                    </script>
                </body>
            </html>
        """)

    # 1. Формируем ТОЧНЫЙ redirect_uri (он должен совпадать с тем, что отправляло приложение)
    # Используем ваш публичный домен:
    redirect_uri = "https://nikelpoint-frontend.vercel.app/auth/oauth/yandex/callback"

    # 2. Обмениваем code на access_token от Яндекс
    async with httpx.AsyncClient(timeout=10.0) as client:
        token_res = await client.post(
            "https://oauth.yandex.ru/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": YANDEX_CLIENT_ID_ANDROID,
                "client_secret": YANDEX_CLIENT_SECRET_ANDROID,
                "redirect_uri": redirect_uri  # 👈 ОБЯЗАТЕЛЬНЫЙ ПАРАМЕТР ДЛЯ ЯНДЕКСА!
            }
        )
        
        # Если Яндекс вернул ошибку — выводим детали для отладки
        if not token_res.is_success:
            print(f"[YANDEX TOKEN ERROR] Status: {token_res.status_code}, Body: {token_res.text}")
            return HTMLResponse(content=f"""
                <body style="background:#0b1220;color:#fff;font-family:sans-serif;padding:30px;">
                    <h2>Ошибка получения токена от Яндекс</h2>
                    <p><b>Код ответа:</b> {token_res.status_code}</p>
                    <p><b>Детали Яндекса:</b> {token_res.text}</p>
                </body>
            """)

        token_data = token_res.json()
        y_access_token = token_data.get("access_token")

        # 3. Получаем данные профиля из Яндекс
        profile_res = await client.get(
            "https://login.yandex.ru/info",
            headers={"Authorization": f"OAuth {y_access_token}"}
        )
        if not profile_res.is_success:
            return HTMLResponse(content=f"<h2>Ошибка получения профиля Яндекс: {profile_res.text}</h2>")

        profile_data = profile_res.json()
        target_uid = str(profile_data.get("id"))
        target_email = profile_data.get("default_email") or (
            profile_data.get("emails")[0] if profile_data.get("emails") else None
        )

    # 4. Ищем пользователя в нашей БД
    u = db.scalar(select(User).where(User.yandex_id == target_uid))

    if not u and target_email:
        u = db.scalar(select(User).where(User.email == target_email.lower()))
        if u:
            u.yandex_id = target_uid
            u.is_email_verified = True
            db.commit()

    # 5. Формируем URL глубокой ссылки (Deep Link) обратно в мобильное приложение
    if not u:
        redirect_app_url = f"nikelpoint://oauth?register=true&provider=yandex&uid={target_uid}&email={target_email or ''}"
    elif not u.is_active:
        redirect_app_url = "nikelpoint://oauth?error=account_disabled"
    else:
        tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
        save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
        access_token = create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
        
        redirect_app_url = f"nikelpoint://oauth?access_token={access_token}&refresh_token={tok}"

    # 6. Автоматическое перенаправление в мобильное приложение
    return HTMLResponse(content=f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <title>Авторизация NikelPoint</title>
        </head>
        <body style="background:#0b1220;color:#ffffff;display:flex;justify-content:center;align-items:center;height:100vh;font-family:sans-serif;margin:0;">
            <div style="text-align:center;padding:20px;">
                <h2 style="color:#34d399;">Авторизация завершена!</h2>
                <p>Возвращаемся в приложение NikelPoint...</p>
            </div>
            <script>
                window.location.href = "{redirect_app_url}";
            </script>
        </body>
        </html>
    """)

@app.post("/auth/send-verification-code")
@limiter.limit("3/minute")
async def send_verification_code(request: Request, data: SendCodeRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.lower()))
    if not user:
        raise HTTPException(404, "Пользователь с такой почтой не найден")
        
    code = f"{random.randint(100000, 999999)}"
    user.email_verification_code = code
    db.commit()
    
    html_body = f"""
    <div style="font-family: sans-serif; padding: 20px; max-width: 500px; margin: auto; background: #0f172a; color: #ffffff; border-radius: 16px; text-align: center;">
      <h2 style="color: #10b981;">Подтверждение почты NikelPoint</h2>
      <p>Ваш одноразовый код подтверждения:</p>
      <div style="display: inline-block; background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); padding: 12px 30px; font-size: 24px; font-weight: bold; letter-spacing: 4px; color: #34d399; border-radius: 8px; margin: 16px 0;">
        {code}
      </div>
    </div>
    """
    
    success = await send_email_via_mailersend(to_email=user.email, subject="Код подтверждения — NikelPoint", html_content=html_body)
    if not success:
        return {"status": "dev_mode", "message": "Код выведен в консоль.", "code": code}
    return {"status": "success", "message": "Код отправлен на почту."}

@app.post("/auth/verify-email-code")
def verify_email_code(data: VerifyCodeRequest, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email.lower()))
    if not user: raise HTTPException(404, "Пользователь не найден")
    if user.email_verification_code != data.code.strip(): raise HTTPException(400, "Неверный код")
        
    user.is_email_verified = True
    user.email_verification_code = None
    db.commit()
    return {"status": "success", "message": "Почта подтверждена"}

@app.get("/auth/me", response_model=UserOut)
def auth_me(u: User = Depends(get_current_user), db: Session = Depends(get_db)): 
    return user_to_out(u, db)

@app.get("/auth/templates/{doc_type}")
def download_template(doc_type: str):
    if doc_type not in {"sick", "vacation", "resignation", "other"}:
        raise HTTPException(400, "Неверный тип шаблона")
    file_path = TEMPLATES_DIR / f"{doc_type}.pdf"
    if not file_path.exists():
        raise HTTPException(404, "Файл шаблона не найден на сервере")
    
    download_names = {
        "sick": "Больничный.pdf",
        "vacation": "Отпуск.pdf",
        "resignation": "Увольнение.pdf",
        "other": "Другое заявление.pdf"
    }
    
    return FileResponse(
        file_path, 
        media_type="application/pdf", 
        filename=download_names.get(doc_type, "shablon.pdf")
    )

@app.post("/auth/max-webhook")
async def max_webhook(request: Request):
    try:
        body = await request.json()
        logger.info(f"[WEBHOOK RAW JSON] Получены данные: {body}")
        
        updates = body.get("updates", [body]) if isinstance(body, dict) else []
        if isinstance(body, list):
            updates = body

        for update in updates:
            if not isinstance(update, dict):
                continue
                
            update_type = update.get("update_type")
            logger.info(f"[WEBHOOK] Обработка события типа: {update_type}")

            if update_type == "bot_started":
                asyncio.create_task(process_bot_started(update))
            elif "callback" in update or update_type in ("callback", "callback_query", "message_callback"):
                callback_data = update.get("callback") or update
                mid = update.get("message", {}).get("body", {}).get("mid")
                asyncio.create_task(process_callback(callback_data, mid))
            elif "message" in update or update_type == "message_created":
                message_data = update.get("message") or update
                asyncio.create_task(process_message(message_data))
                
    except Exception as e:
        logger.error(f"Ошибка при обработке вебхука MAX: {e}")
        
    return {"status": "ok"}

@app.post("/auth/max-link")
def gen_max_link(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.max_token = uuid.uuid4().hex
    db.commit()
    
    max_bot_username = os.getenv("MAX_BOT_USERNAME", "se13709891_bot")
    return {"url": f"https://max.ru/{max_bot_username}?start={u.max_token}"}

@app.post("/auth/max-bind")
def bind_max(data: MaxBindRequest, db: Session = Depends(get_db)):
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_token == data.token)))
    if db.scalar(select(User).where(User.max_id == data.max_id, User.id != u.id)):
        raise HTTPException(400, "Этот аккаунт MAX уже привязан к другой учетной записи")
    
    u.max_id, u.max_token = data.max_id, None
    db.commit()
    return {"status": "ok", "full_name": u.full_name or u.login}

@app.post("/auth/max-bind-phone")
def bind_max_phone(data: MaxBindPhoneRequest, db: Session = Depends(get_db)):
    clean_phone = re.sub(r"\D", "", data.phone)
    u = db.scalar(select(User).where(User.phone == clean_phone))
    
    session = db.scalar(
        select(MaxAuthSession)
        .where(MaxAuthSession.max_id == data.max_id, MaxAuthSession.status == "pending")
        .order_by(MaxAuthSession.created_at.desc())
        .limit(1)
    )
    
    if not u:
        if session:
            session.status = "prefill"
            session.phone = clean_phone
            db.commit()
            return {
                "status": "register", 
                "token": session.token, 
                "message": "Сотрудник не найден в системе. Направляем на регистрацию."
            }
        raise HTTPException(404, "Сотрудник с таким номером телефона не найден в системе")
    
    if db.scalar(select(User).where(User.max_id == data.max_id, User.id != u.id)):
        raise HTTPException(400, "Этот аккаунт MAX уже привязан к другой учетной записи")
        
    u.max_id = data.max_id
    
    session_active = False
    token = None
    if session:
        session.status = "authenticated"
        session.user_id = u.id
        session.phone = clean_phone
        session_active = True
        token = session.token
        
    db.commit()
    
    return {
        "status": "ok", 
        "session_active": session_active,
        "token": token,
        "full_name": u.full_name or u.login
    }

@app.post("/auth/max-login-init")
def max_login_init(db: Session = Depends(get_db)):
    token = uuid.uuid4().hex
    db.add(MaxAuthSession(token=token, status="pending"))
    db.commit()
    max_bot_username = os.getenv("MAX_BOT_USERNAME", "se13709891_bot")
    return {
        "token": token,
        "bot_url": f"https://max.ru/{max_bot_username}?start=login_{token}"
    }

@app.get("/auth/max-login-check/{token}")
def max_login_check(token: str, db: Session = Depends(get_db)):
    session = db.scalar(select(MaxAuthSession).where(MaxAuthSession.token == token))
    if not session:
        raise HTTPException(404, "Сессия не найдена")
        
    if now_utc() - session.created_at > timedelta(minutes=10):
        session.status = "expired"
        db.commit()
        return {"status": "expired"}
        
    if session.status == "authenticated":
        u = db.get(User, session.user_id)
        if not u or not u.is_active:
            raise HTTPException(403, "Аккаунт неактивен")
            
        tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
        db.add(RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
        db.commit()
        return {
            "status": "authenticated",
            "access_token": create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
            "refresh_token": tok
        }
        
    if session.status == "prefill":
        return {
            "status": "prefill",
            "phone": session.phone,
            "max_id": session.max_id
        }
        
    return {"status": "pending"}

@app.post("/auth/max-login-associate")
def max_login_associate(data: MaxAssociateRequest, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    session = db.scalar(select(MaxAuthSession).where(MaxAuthSession.token == data.token))
    if not session:
        raise HTTPException(404, "Сессия не найдена")
    session.max_id = data.max_id
    db.commit()
    return {"status": "ok"}

@app.get("/auth/profile-by-phone/{phone}", response_model=UserOut)
def get_profile_by_phone(phone: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    clean_phone = re.sub(r"\D", "", phone)
    u = db.scalar(select(User).where(User.phone == clean_phone))
    if not u:
        raise HTTPException(404, "Профиль с таким номером не найден")
    return user_to_out(u, db)

@app.get("/auth/max/profile/{max_id}", response_model=UserOut)
def get_max_profile(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    
    user_id = db.scalar(select(User.id).where(User.max_id == max_id))
    if not user_id:
        raise HTTPException(404, "Профиль с таким MAX ID не найден")
        
    u = get_or_404(db, User, user_id)
    return user_to_out(u, db)

@app.get("/auth/max/shifts/{max_id}")
def get_max_shifts(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    
    user_tz = u.timezone or "Europe/Moscow"
    tz = get_safe_tz(user_tz)
    
    shifts_list = []
    for s in db.scalars(select(Shift).where(Shift.user_id == u.id).order_by(Shift.start_time.desc())).all():
        local_start = s.start_time.astimezone(tz) if s.start_time else None
        local_end = s.end_time.astimezone(tz) if s.end_time else None
        
        shifts_list.append({
            "id": s.id, 
            "pvz": s.pvz_name, 
            "date": local_start.strftime("%d.%m.%Y") if local_start else "-", 
            "start": local_start.strftime("%H:%M") if local_start else "-", 
            "end": local_end.strftime("%H:%M") if local_end else "-", 
            "income": s.income, 
            "status": s.status, 
            "shift_role": s.shift_role, 
            "rating": s.rating, 
            "box_count": s.box_count, 
            "fine_amount": s.fine_amount, 
            "fine_reason": s.fine_reason, 
            "next_staff_name": s.next_staff_name, 
            "next_staff_phone": s.next_staff_phone, 
            "total_hours": round((s.end_time - s.start_time).total_seconds() / 3600.0, 2) if s.end_time and s.start_time else 0.0,
            **shift_stats(s)
        })
    return shifts_list

@app.get("/auth/max/fines/{max_id}")
def get_max_fines(max_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    
    user_tz = u.timezone or "Europe/Moscow"
    tz = get_safe_tz(user_tz)
    
    fines_list = []
    for f in db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id).order_by(StandaloneFine.created_at.desc())).all():
        local_created = f.created_at.astimezone(tz) if f.created_at else None
        
        pvz_name = None
        shift_date_str = None
        if f.shift_id:
            shift = db.get(Shift, f.shift_id)
            if shift:
                pvz_name = shift.pvz_name
                shift_date_str = shift.start_time.astimezone(tz).strftime("%d.%m.%Y") if shift.start_time else None
        
        fines_list.append({
            "id": f.id, 
            "amount": f.amount, 
            "reason": f.reason, 
            "created_at": local_created.strftime("%d.%m.%Y") if local_created else "-",
            "shift_id": f.shift_id,
            "pvz_name": pvz_name,
            "shift_date": shift_date_str
        })
    return fines_list

@app.post("/auth/max/update-timezone/{max_id}")
def post_max_timezone(max_id: str, data: UpdateTimezoneRequest, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.max_id == max_id)))
    u.timezone = data.timezone
    db.commit()
    return {"status": "success", "timezone": u.timezone}

@app.put("/users/me/menu-preference", response_model=UserOut)
def update_menu_preference(data: UpdateMenuPreferenceRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.use_bottom_menu = data.use_bottom_menu
    return user_to_out(save_obj(db, u), db)

@app.put("/users/me/timezone")
def update_user_timezone(data: UpdateTimezoneRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.timezone = data.timezone
    db.commit()
    return {"status": "success", "timezone": u.timezone}

@app.post("/auth/push-subscribe")
def subscribe_push(sub: PushSubscriptionModel, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    existing_subs = db.scalars(select(UserPushSubscription).where(UserPushSubscription.user_id == u.id)).all()
    matched_sub = next((s for s in existing_subs if s.subscription_data.get("endpoint") == sub.endpoint), None)
            
    if matched_sub:
        matched_sub.subscription_data = sub.model_dump()
        db.commit()
    else:
        save_obj(db, UserPushSubscription(user_id=u.id, subscription_data=sub.model_dump()))
        
    all_user_subs = db.scalars(select(UserPushSubscription).where(UserPushSubscription.user_id == u.id).order_by(UserPushSubscription.created_at.desc())).all()
    if len(all_user_subs) > 5:
        for old_sub in all_user_subs[5:]:
            db.delete(old_sub)
        db.commit()
        
    return {"status": "subscribed"}

@app.post("/auth/refresh", response_model=TokenResponse)
def refresh_token(refresh_token: str = Form(...), db: Session = Depends(get_db)):
    payload = decode_token(refresh_token)
    if payload.get("typ") != "refresh": raise HTTPException(401, "Invalid")
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_jti == payload.get("jti")))
    if not row or row.revoked or not (u := db.get(User, int(payload.get("sub", 0)))): raise HTTPException(401, "Invalid/revoked")
    row.revoked = True
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
    return TokenResponse(access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)), refresh_token=tok)

@app.post("/auth/logout")
def logout(refresh_token: str = Form(...), db: Session = Depends(get_db)):
    if row := db.scalar(select(RefreshToken).where(RefreshToken.token_jti == decode_token(refresh_token).get("jti"))):
        row.revoked = True; db.commit()
    return {"status": "ok"}

@app.put("/auth/profile", response_model=UserOut)
def update_profile(data: UpdateProfileRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    for k, v in data.model_dump().items(): setattr(u, k, v)
    return user_to_out(save_obj(db, u), db)

@app.put("/users/me/selected-pvz", response_model=UserOut)
def update_selected_pvz(req: UpdateSelectedPvz, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if req.pvz_id: 
        p_obj = get_or_404(db, PVZ, req.pvz_id)
        if p_obj.timezone:
            u.timezone = p_obj.timezone
    u.selected_pvz_id, u.selected_pvz_expires_at = (req.pvz_id, now_utc() + timedelta(hours=12)) if req.pvz_id else (None, None)
    return user_to_out(save_obj(db, u), db)

@app.put("/users/me/lite-mode", response_model=UserOut)
def update_lite_mode(data: UpdateLiteModeRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.lite_mode = data.lite_mode; return user_to_out(save_obj(db, u), db)

@app.post("/upload")
async def upload_generic_file(file: UploadFile = File(...), u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    await validate_file(file)
    tg_id = await upload_to_telegram(file)
    f = _save_file_db(db, tg_id, file, u.id, "generic")
    return {"id": f.id, "telegram_file_id": tg_id, "url": f"/files/{tg_id}"}

@app.post("/auth/avatar", response_model=UserOut)
async def upload_avatar(
    file: UploadFile = File(...),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    await validate_file(file)
    caption = f"👤 Аватар пользователя\n🆔 ID: {u.id}\n📋 ФИО: {u.full_name or u.login}"
    
    file_id, msg_id = await upload_avatar_to_telegram(file, caption)
    
    if u.avatar_message_id:
        await delete_telegram_message(u.avatar_message_id)
        
    u.avatar_path = file_id
    u.avatar_message_id = msg_id
    db.commit()
    db.refresh(u)
    
    _save_file_db(db, file_id, file, u.id, "avatar")
    return user_to_out(u, db)

@app.delete("/auth/avatar", response_model=UserOut)
async def delete_avatar(
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.avatar_message_id:
        await delete_telegram_message(u.avatar_message_id)
        
    u.avatar_path = None
    u.avatar_message_id = None
    db.commit()
    db.refresh(u)
    return user_to_out(u, db)

@app.post("/returns/{shift_id}")
async def upload_returns_photo(shift_id: int, files: list[UploadFile] = File(...), u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    s = get_or_404(db, Shift, shift_id)
    if s.user_id != u.id or s.status == "closed": raise HTTPException(403, "Чужая смена")
    
    for file in files:
        await validate_file(file)
        
    ids = await upload_files_to_telegram(files, f"📸 Возвраты\n👤 {u.full_name or u.login}\n🆔 {s.id}")
    return {"success": True, "stored_file_ids": [_save_file_db(db, tg_id, f, u.id, "returns", s.pvz_id, s.id).id for tg_id, f in zip(ids, files)]}

@app.post("/reports/{pvz_id}/{report_type}")
async def upload_report(pvz_id: int, report_type: str, files: list[UploadFile] = File(...), u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    active = db.scalar(select(Shift).where(Shift.user_id == u.id, Shift.pvz_id == pvz_id, Shift.status == "active"))
    
    for file in files:
        await validate_file(file)
        
    ids = await upload_files_to_telegram(files, f"📄 {REPORT_NAMES.get(report_type, 'Документ')}\n👤 {u.full_name or u.login}")
    return {"success": True, "stored_file_ids": [_save_file_db(db, tg_id, f, u.id, report_type, pvz_id, getattr(active, 'id', None)).id for tg_id, f in zip(ids, files)]}

@app.get("/files/{file_id:path}")
async def serve_file(file_id: str):
    safe_path = (UPLOAD_DIR / file_id).resolve()
    if safe_path.is_relative_to(UPLOAD_DIR) and safe_path.is_file(): 
        return FileResponse(safe_path)
    
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            res = await client.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile", params={"file_id": file_id})
            if not res.is_success: 
                raise HTTPException(404, "Файл не найден в Telegram")
            
            try:
                data = res.json()
            except Exception:
                raise HTTPException(404, "Не удалось обработать ответ от Telegram API")
                
            if not data or not data.get("ok") or "result" not in data or "file_path" not in data["result"]:
                raise HTTPException(404, "Файл не найден или устарел в Telegram")
                
            file_path = data['result']['file_path']
            url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
    except httpx.RequestError as exc:
        print(f"[TG-CONNECTION-ERROR] Не удалось подключиться к Telegram API: {exc}")
        raise HTTPException(502, "Ошибка подключения к серверам Telegram.")
        
    async def stream_gen():
        try:
            async with httpx.AsyncClient(timeout=60.0) as stream_client:
                async with stream_client.stream("GET", url) as r:
                    async for chunk in r.aiter_bytes(chunk_size=8192): 
                        yield chunk
        except httpx.RequestError as exc:
            print(f"[TG-STREAM-ERROR] Сбой стриминга файла: {exc}")

    return StreamingResponse(
        stream_gen(), 
        media_type=mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    )

@app.get("/stored-files", response_model=list[StoredFileOut])
def get_stored_files(
    sort_by: Literal["id", "original_name", "content_type", "created_at", "file_category"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    col = getattr(StoredFile, sort_by, StoredFile.created_at)
    stmt = select(StoredFile).order_by(col.desc() if order == "desc" else col.asc())
    return db.scalars(stmt).all()

@app.delete("/stored-files/{file_id}")
def delete_stored_file(file_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    f = get_or_404(db, StoredFile, file_id)
    if f.uploaded_by != u.id and u.role not in {"manager", "owner", "admin"}: raise HTTPException(403)
    db.delete(f); db.commit(); return {"status": "success"}

@app.post("/pvz", response_model=PVZOut)
def create_pvz(data: CreatePVZRequest, db: Session = Depends(get_db)):
    return save_obj(db, PVZ(**data.model_dump()))

@app.put("/pvz/{pvz_id}", response_model=PVZOut)
def update_pvz(pvz_id: int, data: UpdatePVZRequest, db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, pvz_id)
    for k, v in data.model_dump(exclude_unset=True).items(): setattr(p, k, v)
    return save_obj(db, p)

@app.delete("/pvz/{pvz_id}")
def delete_pvz(pvz_id: int, db: Session = Depends(get_db)):
    get_or_404(db, PVZ, pvz_id).is_active = False; db.commit(); return {"status": "deleted"}

@app.post("/pvz/ip-login/{pvz_id}")
def pvz_ip_login(pvz_id: int, req: Request, bg_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, pvz_id)
    ip = req.client.host
    if ip not in [i.strip() for i in (p.allowed_ips or "").split(",")]: raise HTTPException(403, "IP не разрешён")
    
    if p.manager_user_id: 
        add_notification(
            db, bg_tasks, p.manager_user_id, "Новый вход в ПВЗ", 
            f"Зафиксирован вход с IP {ip} на пункте «{p.name}».",
            "info"
        )
    db.commit(); return {"success": True, "ip": ip, "pvz_id": p.id}

@app.post("/pvz/request-access/{pvz_id}")
def request_pvz_access(pvz_id: int, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, pvz_id)
    if not p.manager_user_id: raise HTTPException(400, "Нет руководителя")
    
    n = add_notification(
        db, bg_tasks, p.manager_user_id, "Запрос доступа к ПВЗ", 
        f"Сотрудник {u.full_name or u.login} запрашивает доступ к пункту «{p.name}».", 
        "access_request", 
        requester_id=u.id, 
        pvz_id=p.id, 
        status="pending"
    )
    return {"notification_id": n.id, "status": "pending"}

@app.get("/pvz/request-access/{pvz_id}/status")
def get_pvz_access_status(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = db.scalar(select(Notification).where(Notification.requester_id == u.id, Notification.pvz_id == pvz_id, Notification.type == "access_request").order_by(Notification.created_at.desc()))
    return {"status": n.status or "pending"} if n else {"status": "none"}

@app.post("/notifications/{n_id}/resolve")
def resolve_access(n_id: int, data: ResolveAccessRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id: raise HTTPException(403)
    if data.status not in {"approved", "rejected"}: raise HTTPException(400, "Invalid")
    
    n.status, n.read = data.status, True
    
    if n.type == "access_request" and n.requester_id and n.pvz_id:
        pvz_obj = db.get(PVZ, n.pvz_id)
        p_name = pvz_obj.name if pvz_obj else "ПВЗ"
        is_approved = data.status == "approved"
        
        add_notification(
            db, bg_tasks, n.requester_id, "Доступ предоставлен" if is_approved else "Доступ отклонен", 
            f"Ваш запрос на доступ к ПВЗ «{p_name}» был {'одобрен' if is_approved else 'отклонен руководством'}.", 
            "success" if is_approved else "error"
        )
        
        if is_approved and (req_u := db.get(User, n.requester_id)):
            req_u.selected_pvz_id, req_u.selected_pvz_expires_at = n.pvz_id, now_utc() + timedelta(hours=12)
            if pvz_obj and pvz_obj.timezone:
                req_u.timezone = pvz_obj.timezone
            
    db.commit(); return {"status": "ok"}

@app.get("/shift/pvz/{pvz_id}")
def get_pvz_shifts(pvz_id: int, db: Session = Depends(get_db)):
    shifts = db.scalars(select(Shift).where(Shift.pvz_id == pvz_id, Shift.status == "active")).all()
    return {"main_employee": next((s for s in shifts if s.shift_role == "main_employee"), None), "additional_employee": next((s for s in shifts if s.shift_role == "additional_employee"), None)}

@app.post("/shift/open", response_model=ShiftOut)
def open_shift(data: ShiftOpenRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = get_or_404(db, PVZ, data.pvz_id)
    if db.scalar(select(Shift).where(Shift.user_id == u.id, Shift.status == "active")): raise HTTPException(400, "Уже активна")
    am = db.scalar(select(Shift).where(Shift.pvz_id == data.pvz_id, Shift.status == "active", Shift.shift_role == "main_employee"))
    aa = db.scalar(select(Shift).where(Shift.pvz_id == data.pvz_id, Shift.status == "active", Shift.shift_role == "additional_employee"))
    if (data.shift_role == "main_employee" and am) or (data.shift_role == "additional_employee" and (not am or aa)):
        raise HTTPException(400, "Конфликт ролей смены")
    
    s = Shift(user_id=u.id, user_full_name=u.full_name or u.login, pvz_id=p.id, pvz_name=p.name, shift_role=data.shift_role, start_time=now_utc(), box_count=data.box_count)
    p.has_active_shift = True
    
    if p.manager_user_id: 
        add_notification(
            db, bg_tasks, p.manager_user_id, "Смена открыта", 
            f"Сотрудник {u.full_name or u.login} открыл смену на ПВЗ «{p.name}».", 
            "info"
        )
    
    saved_shift = save_obj(db, s)
    broadcast_pvz_shift_status(p.id, True)
    broadcast_data_update("leaderboard_updated")
    return saved_shift

@app.post("/shift/close", response_model=ShiftOut)
def close_shift(data: ShiftCloseRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    s = get_or_404(db, Shift, data.shift_id)
    if s.user_id != u.id or s.status == "closed": 
        raise HTTPException(403, "Смена не найдена или уже закрыта")
    
    s.end_time = now_utc()
    s.status = "closed"
    
    elapsed_hours = max(0.0, (s.end_time - s.start_time).total_seconds() / 3600.0)
    rate = get_rate_for_role(db, s.shift_role)
    s.income = round(elapsed_hours * rate, 2)
    
    for k, v in data.model_dump(exclude={"shift_id"}).items(): 
        setattr(s, k, v)
        
    has_active = False
    if p := db.get(PVZ, s.pvz_id):
        other_active_exists = db.scalar(select(Shift.id).where(Shift.pvz_id == p.id, Shift.status == "active", Shift.id != s.id).limit(1))
        p.has_active_shift = bool(other_active_exists)
        has_active = p.has_active_shift
        
    saved_shift = save_obj(db, s)
    broadcast_pvz_shift_status(s.pvz_id, has_active)
    broadcast_data_update("leaderboard_updated")
    return saved_shift

@app.post("/shift/force-close/{shift_id}", response_model=ShiftOut)
def force_close_shift(shift_id: int, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    s = get_or_404(db, Shift, shift_id)
    if s.status == "closed": raise HTTPException(400, "Смена закрыта")
                
    s.end_time = now_utc()
    s.status, s.rating = "forced_closed", 0.0
    
    elapsed_hours = max(0.0, (s.end_time - s.start_time).total_seconds() / 3600.0)
    rate = get_rate_for_role(db, s.shift_role)
    s.income = round(elapsed_hours * rate, 2)
    
    has_active = False
    if p := db.get(PVZ, s.pvz_id):
        other_active_exists = db.scalar(select(Shift.id).where(Shift.pvz_id == p.id, Shift.status == "active", Shift.id != s.id).limit(1))
        p.has_active_shift = bool(other_active_exists)
        has_active = p.has_active_shift
    
    add_notification(
        db, bg_tasks, s.user_id, "Смена закрыта принудительно", 
        f"Ваша смена на ПВЗ «{s.pvz_name}» была закрыта.", 
        "error"
    )
    saved_shift = save_obj(db, s)
    broadcast_pvz_shift_status(s.pvz_id, has_active)
    broadcast_data_update("leaderboard_updated")
    return saved_shift

@app.get("/notifications", response_model=list[NotificationOut])
def get_notifications(
    sort_by: Literal["id", "title", "type", "read", "created_at"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    col = getattr(Notification, sort_by, Notification.created_at)
    stmt = select(Notification).where(Notification.user_id == u.id).order_by(col.desc() if order == "desc" else col.asc())
    return db.scalars(stmt).all()

@app.put("/notifications/{n_id}/read", response_model=NotificationOut)
def mark_read(n_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id: raise HTTPException(404)
    n.read = True; return save_obj(db, n)

@app.put("/notifications/read-all")
def mark_all_read(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(update(Notification).where(Notification.user_id == u.id, Notification.read == False).values(read=True))
    db.commit(); return {"status": "ok"}

@app.delete("/notifications/all")
def delete_all_notifications(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(delete(Notification).where(Notification.user_id == u.id))
    db.commit(); return {"status": "ok"}

@app.post("/notifications/bulk-delete")
def delete_bulk_notifications(req: BulkDeleteRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(delete(Notification).where(Notification.user_id == u.id, Notification.id.in_(req.ids)))
    db.commit(); return {"status": "ok"}

@app.delete("/notifications/{n_id}")
def delete_notification(n_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = get_or_404(db, Notification, n_id)
    if n.user_id != u.id: raise HTTPException(403)
    db.delete(n); db.commit(); return {"status": "ok"}

@app.get("/shift/active")
def get_active_shifts(db: Session = Depends(get_db)):
    return [{**_format_history(s, True, db), "total_hours": round(((ensure_utc(s.end_time) or now_utc()) - ensure_utc(s.start_time)).total_seconds()/3600, 2), "calculated_salary": s.income} for s in db.scalars(select(Shift).where(Shift.status == "active").order_by(Shift.start_time.desc())).all()]

@app.get("/shift/active/{pvz_id}")
def get_active_shift_for_pvz(pvz_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return {"active": bool(s := db.scalar(select(Shift).where(Shift.pvz_id == pvz_id, Shift.user_id == u.id, Shift.status == "active").order_by(Shift.start_time.desc()))), "shift": s}

@app.get("/shift/leaderboard")
def get_leaderboard(
    year: int | None = None,
    quarter: int | None = None,
    role: Literal["main_employee", "additional_employee"] = "main_employee",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    now = datetime.now(timezone.utc)
    cur_year = year or now.year
    cur_quarter = quarter or ((now.month - 1) // 3 + 1)

    start_date = datetime(cur_year, (cur_quarter - 1) * 3 + 1, 1, tzinfo=timezone.utc)
    if cur_quarter == 4:
        end_date = datetime(cur_year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end_date = datetime(cur_year, cur_quarter * 3 + 1, 1, tzinfo=timezone.utc)

    season_key = f"{cur_year}-Q{cur_quarter}-{role}"

    query = text("""
        SELECT 
            u.id, 
            u.full_name, 
            u.login, 
            u.avatar_path,
            COALESCE(SUM(CASE WHEN s.status IN ('closed', 'forced_closed') THEN 1 ELSE 0 END), 0) as total_count
        FROM users u
        LEFT JOIN shifts s ON u.id = s.user_id AND s.shift_role = :role AND s.start_time >= :start_date AND s.start_time < :end_date
        WHERE u.is_active = true
        GROUP BY u.id
        ORDER BY total_count DESC, u.id ASC
    """)
    result = db.execute(query, {"role": role, "start_date": start_date, "end_date": end_date}).fetchall()
    
    leaderboard_list = []
    for idx, row in enumerate(result):
        leaderboard_list.append({
            "id": row.id,
            "full_name": row.full_name or row.login,
            "login": row.login,
            "avatar_url": file_url(row.avatar_path) if row.avatar_path else None,
            "total_count": int(row.total_count),
            "rank": idx + 1
        })
    
    my_entry = next((item for item in leaderboard_list if item["id"] == u.id), None)

    prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.season == season_key)).all()
    prizes_map = {p.rank: {"amount": p.amount, "congratulations": p.congratulations, "user_id": p.user_id} for p in prizes}

    return {"leaderboard": leaderboard_list, "me": my_entry, "prizes": prizes_map}

@app.post("/manager/award-prize")
def award_seasonal_prize(data: AwardSeasonalPrizeRequest, bg_tasks: BackgroundTasks, u: User = Depends(get_manager_user), db: Session = Depends(get_db)):
    target_user = get_or_404(db, User, data.user_id)
    
    existing = db.scalar(select(SeasonalPrize).where(SeasonalPrize.season == data.season, SeasonalPrize.rank == data.rank))
    if existing:
        raise HTTPException(400, f"Премия за {data.rank}-е место в сезоне {data.season} уже была выплачена")

    prize = SeasonalPrize(
        user_id=target_user.id,
        user_full_name=target_user.full_name or target_user.login,
        season=data.season,
        rank=data.rank,
        amount=data.amount,
        congratulations=data.congratulations
    )
    db.add(prize)
    db.flush()

    roman_ranks = {1: "I", 2: "II", 3: "III"}
    roman = roman_ranks.get(data.rank, str(data.rank))
    
    formatted_season = format_season_text_ru(data.season)
    
    add_notification(
        db, bg_tasks, target_user.id, "🏆 Получена сезонная премия!", 
        f"Вы заняли {roman} место в сезонном топе за {formatted_season}! Размер премии: {data.amount} руб. {data.congratulations}", 
        "success"
    )
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return {"status": "success", "prize_id": prize.id}

@app.post("/auth/forgot-password")
@limiter.limit("3/minute")
async def forgot_password(request: Request, data: RequestResetRequest, db: Session = Depends(get_db)):
    clean_phone = re.sub(r"\D", "", data.phone)
    if not clean_phone: raise HTTPException(400, "Некорректный телефон")
        
    u = db.scalar(select(User).where(User.phone == clean_phone))
    if not u: return {"message": "Запрос обработан"}
        
    token = uuid.uuid4().hex
    expires = now_utc() + timedelta(hours=1)
    db.add(PasswordResetToken(user_id=u.id, token=token, expires_at=expires))
    db.commit()
    
    SITE_URL = os.getenv("SITE_URL", "http://localhost:5173").rstrip("/")
    reset_link = f"{SITE_URL}/reset-password?token={token}"
    masked_email = u.email
    if "@" in u.email:
        name_part, domain_part = u.email.split("@", 1)
        masked_email = f"{name_part[0]}***{name_part[-1]}@{domain_part}" if len(name_part) > 2 else f"***@{domain_part}"
            
    try:
        html_body = f"""
        <div style="font-family: sans-serif; padding: 20px; max-width: 600px; margin: auto; background: #0f172a; color: #ffffff; border-radius: 16px;">
          <h2 style="color: #10b981;">Сброс пароля в системе NikelPoint</h2>
          <p>Для создания нового пароля перейдите по ссылке:</p>
          <p><a href="{reset_link}" style="display: inline-block; background: #10b981; color: white; padding: 14px 28px; text-decoration: none; border-radius: 8px;">Сбросить пароль</a></p>
        </div>
        """
        await send_email_via_mailersend(to_email=u.email, subject="Сброс пароля — NikelPoint", html_content=html_body)
        return {"message": "Инструкции отправлены на почту.", "email": masked_email}
    except Exception:
        raise HTTPException(500, "Ошибка сервера")

@app.post("/auth/reset-password")
async def reset_password(data: ResetPasswordRequest, db: Session = Depends(get_db)):
    token_row = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token == data.token, PasswordResetToken.expires_at > now_utc(), PasswordResetToken.used == False))
    if not token_row: raise HTTPException(400, "Ссылка устарела")
        
    u = db.get(User, token_row.user_id)
    if not u: raise HTTPException(404, "Не найдено")
        
    u.password_hash = await hash_password_async(data.new_password)
    token_row.used = True
    
    add_notification(db, None, u.id, "Пароль успешно изменен", "Пароль учетной записи был успешно изменен.", "info")
    db.commit()
    return {"message": "Пароль изменен"}

@app.post("/admin/login", response_model=TokenResponse)
@limiter.limit("5/minute")
async def admin_login(request: Request, data: AdminLoginRequest):
    if ADMIN_PASSWORD.startswith(("$2a$", "$2b$", "$2y$")):
        is_valid = await verify_password_async(data.password, ADMIN_PASSWORD)
    else:
        is_valid = hmac.compare_digest(data.password, ADMIN_PASSWORD)
        
    if data.username != ADMIN_USERNAME or not is_valid: 
        raise HTTPException(401, "Неверный логин/пароль")
    return TokenResponse(access_token=create_access_token(ADMIN_USERNAME, timedelta(minutes=ADMIN_TOKEN_EXPIRE), role="admin"))

@app.put("/admin/update_role")
def admin_update_role(data: UpdateUserRoleRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)):
    u = get_or_404(db, User, data.user_id)
    u.role = data.role
    add_notification(db, bg_tasks, u.id, "Изменение должности", f"Ваша должность изменена на: {data.role}.", "info")
    db.commit()
    return {"success": True, "role": u.role}

@app.post("/admin/assign_employee")
def admin_assign_employee(data: AssignEmployeeRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)): 
    return _assign_emp_logic(data, db, bg_tasks)

@app.post("/manager/assign_employee")
def mgr_assign_employee(data: AssignEmployeeRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), u: User = Depends(get_manager_user)): 
    return _assign_emp_logic(data, db, bg_tasks, u.id if u.role == "manager" else None)

@app.delete("/manager/remove_employee_access/{u_id}/{p_id}")
def mgr_rem_emp_access(u_id: int, p_id: int, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), u: User = Depends(get_manager_user)):
    emp, pvz = get_or_404(db, User, u_id), get_or_404(db, PVZ, p_id)
    if u.role == "manager" and pvz.manager_user_id != u.id: raise HTTPException(403, "Вы не руководитель")
    
    if p_id in (emp.assigned_pvz_ids or []):
        emp.assigned_pvz_ids = [p for p in (emp.assigned_pvz_ids or []) if p != p_id]
        if emp.selected_pvz_id == p_id: emp.selected_pvz_id, emp.selected_pvz_expires_at = None, None
        add_notification(db, bg_tasks, emp.id, "Доступ к ПВЗ отозван", f"Доступ к ПВЗ «{pvz.name}» отозван руководителем.", "error")
        db.commit()
        return {"status": "success"}
    return {"status": "info"}

@app.get("/schedule/{p_id}/{y}/{m}")
def get_schedule(p_id: int, y: int, m: int, db: Session = Depends(get_db)):
    return {"data": s.data if (s := db.scalar(select(PVZSchedule).where(PVZSchedule.pvz_id == p_id, PVZSchedule.year == y, PVZSchedule.month == m))) else None}

@app.post("/schedule/{p_id}/{y}/{m}")
def update_schedule(p_id: int, y: int, m: int, req: ScheduleUpdate, db: Session = Depends(get_db)):
    if s := db.scalar(select(PVZSchedule).where(PVZSchedule.pvz_id == p_id, PVZSchedule.year == y, PVZSchedule.month == m)):
        s.data = req.data
    else:
        db.add(PVZSchedule(pvz_id=p_id, year=y, month=m, data=req.data))
    db.commit()

    ws_payload = WSMessage(
        type="schedule",
        event="schedule_updated",
        data={
            "pvz_id": p_id,
            "year": y,
            "month": m,
            "data": req.data
        },
        timestamp=datetime.now(timezone.utc).isoformat()
    )

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(manager.broadcast(ws_payload))
    except RuntimeError:
        if MAIN_LOOP and MAIN_LOOP.is_running():
            try:
                asyncio.run_coroutine_threadsafe(manager.broadcast(ws_payload), MAIN_LOOP)
            except Exception as err:
                print(f"[WS-SCHEDULE-ERROR] Ошибка рассылки обновления графика: {err}")

    return {"status": "ok"}

@app.post("/auth/telegram/update-timezone/{t_id}")
def tg_update_timezone(t_id: str, data: UpdateTimezoneRequest, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    u.timezone = data.timezone
    db.commit()
    return {"status": "success", "timezone": u.timezone}

@app.post("/auth/telegram-link")
def gen_tg_link(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.telegram_token = uuid.uuid4().hex; db.commit(); return {"url": f"https://t.me/n1kel_bot?start={u.telegram_token}"}

@app.post("/auth/telegram-bind")
def bind_tg(data: TelegramBindRequest, db: Session = Depends(get_db)):
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_token == data.token)))
    if db.scalar(select(User).where(User.telegram_id == data.telegram_id, User.id != u.id)): raise HTTPException(400, "Уже привязан")
    u.telegram_id, u.telegram_token = data.telegram_id, None
    db.commit(); return {"status": "ok", "full_name": u.full_name or u.login}

@app.post("/auth/telegram-login-mobile")
async def login_telegram_mobile(
    data: TelegramMobileLoginRequest,
    db: Session = Depends(get_db)
):
    """
    Вход / регистрация через Telegram Native App для Android/iOS.
    Принимает id_token (JWT), выданный Telegram Native SDK / OIDC.
    """
    payload = await verify_telegram_id_token(data.id_token)

    target_uid = str(payload.get("sub") or payload.get("id"))
    username = payload.get("preferred_username") or payload.get("username") or ""

    if not target_uid:
        raise HTTPException(status_code=400, detail="Не удалось извлечь Telegram ID из токена")

    # Ищем пользователя по telegram_id
    u = db.scalar(select(User).where(User.telegram_id == target_uid))

    if not u:
        return {
            "register": True,
            "provider": "telegram",
            "uid": target_uid,
            "username": username
        }

    if not u.is_active:
        raise HTTPException(status_code=403, detail="Аккаунт деактивирован")

    # Генерация авторизационных JWT токенов
    tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
    save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))

    return TokenResponse(
        access_token=create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)),
        refresh_token=tok
    )


@app.post("/auth/telegram-bind-mobile")
async def bind_telegram_mobile(
    data: TelegramMobileBindRequest,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Привязка Telegram ID к текущему профилю из мобильного приложения.
    """
    payload = await verify_telegram_id_token(data.id_token)
    target_uid = str(payload.get("sub") or payload.get("id"))

    if not target_uid:
        raise HTTPException(status_code=400, detail="Не удалось извлечь Telegram ID из токена")

    existing = db.scalar(select(User).where(User.telegram_id == target_uid, User.id != u.id))
    if existing:
        raise HTTPException(status_code=400, detail="Этот Telegram ID уже привязан к другому аккаунту")

    u.telegram_id = target_uid
    db.commit()

    return {
        "status": "success",
        "message": "Telegram аккаунт успешно привязан",
        "telegram_id": target_uid
    }


@app.get("/auth/oauth/telegram/callback")
async def telegram_callback_get(
    request: Request,
    id_token: str = Query(None),
    error: str = Query(None),
    db: Session = Depends(get_db)
):
    """
    Callback для обработки Telegram Native OAuth редиректов из WebBrowser / App URL
    и перенаправления в мобильное приложение через Deep Link (nikelpoint://)
    """
    if error or not id_token:
        return HTMLResponse(content=f"""
            <html>
                <body style="background:#0b1220;color:#fff;font-family:sans-serif;text-align:center;padding-top:50px;">
                    <h2>Ошибка авторизации Telegram</h2>
                    <p>{error or 'ID токен не был получен'}</p>
                    <script>
                        window.location.href = "nikelpoint://oauth?error={error or 'no_token'}";
                    </script>
                </body>
            </html>
        """)

    try:
        payload = await verify_telegram_id_token(id_token)
        target_uid = str(payload.get("sub") or payload.get("id"))
        username = payload.get("preferred_username") or ""
    except Exception as exc:
        return HTMLResponse(content=f"<h2>Ошибка валидации токена Telegram: {exc}</h2>")

    u = db.scalar(select(User).where(User.telegram_id == target_uid))

    if not u:
        redirect_app_url = f"nikelpoint://oauth?register=true&provider=telegram&uid={target_uid}&username={username}"
    elif not u.is_active:
        redirect_app_url = "nikelpoint://oauth?error=account_disabled"
    else:
        tok, jti, exp = create_refresh_token(str(u.id), timedelta(days=30))
        save_obj(db, RefreshToken(user_id=u.id, token_jti=jti, expires_at=exp))
        access_token = create_access_token(str(u.id), timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
        redirect_app_url = f"nikelpoint://oauth?access_token={access_token}&refresh_token={tok}"

    return HTMLResponse(content=f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <title>Авторизация NikelPoint</title>
        </head>
        <body style="background:#0b1220;color:#ffffff;display:flex;justify-content:center;align-items:center;height:100vh;font-family:sans-serif;margin:0;">
            <div style="text-align:center;padding:20px;">
                <h2 style="color:#34d399;">Авторизация Telegram завершена!</h2>
                <p>Возвращаемся в приложение NikelPoint...</p>
            </div>
            <script>
                window.location.href = "{redirect_app_url}";
            </script>
        </body>
        </html>
    """)

@app.get("/auth/telegram/profile/{t_id}", response_model=UserOut)
def tg_profile(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key); return user_to_out(get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id))), db)

@app.get("/auth/telegram/shifts/{t_id}")
def tg_shifts(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    
    user_tz = u.timezone or "Europe/Moscow"
    tz = get_safe_tz(user_tz)
    
    shifts_list = []
    for s in db.scalars(select(Shift).where(Shift.user_id == u.id).order_by(Shift.start_time.desc())).all():
        local_start = s.start_time.astimezone(tz) if s.start_time else None
        local_end = s.end_time.astimezone(tz) if s.end_time else None
        
        shifts_list.append({
            "id": s.id, 
            "pvz": s.pvz_name, 
            "date": local_start.strftime("%d.%m.%Y") if local_start else "-", 
            "start": local_start.strftime("%H:%M") if local_start else "-", 
            "end": local_end.strftime("%H:%M") if local_end else "-", 
            "income": s.income, 
            "status": s.status, 
            "shift_role": s.shift_role, 
            "rating": s.rating, 
            "box_count": s.box_count, 
            "fine_amount": s.fine_amount, 
            "fine_reason": s.fine_reason, 
            "next_staff_name": s.next_staff_name, 
            "next_staff_phone": s.next_staff_phone, 
            "total_hours": round((s.end_time - s.start_time).total_seconds() / 3600.0, 2) if s.end_time and s.start_time else 0.0,
            **shift_stats(s)
        })
    return shifts_list

@app.get("/auth/telegram/fines/{t_id}")
def tg_fines(t_id: str, x_bot_key: str = Header(""), db: Session = Depends(get_db)):
    tg_guard(x_bot_key)
    u = get_or_404(db, User, db.scalar(select(User.id).where(User.telegram_id == t_id)))
    
    user_tz = u.timezone or "Europe/Moscow"
    tz = get_safe_tz(user_tz)
    
    fines_list = []
    for f in db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id).order_by(StandaloneFine.created_at.desc())).all():
        local_created = f.created_at.astimezone(tz) if f.created_at else None
        
        pvz_name = None
        shift_date_str = None
        if f.shift_id:
            shift = db.get(Shift, f.shift_id)
            if shift:
                pvz_name = shift.pvz_name
                shift_date_str = shift.start_time.astimezone(tz).strftime("%d.%m.%Y") if shift.start_time else None
        
        fines_list.append({
            "id": f.id, 
            "amount": f.amount, 
            "reason": f.reason, 
            "created_at": local_created.strftime("%d.%m.%Y") if local_created else "-",
            "shift_id": f.shift_id,
            "pvz_name": pvz_name,
            "shift_date": shift_date_str
        })
    return fines_list

@app.get("/shift/rates")
def get_shift_rates(db: Session = Depends(get_db)):
    return {"main_employee": get_rate_for_role(db, "main_employee"), "additional_employee": get_rate_for_role(db, "additional_employee")}

@app.put("/admin/shift-rates")
def update_shift_rates(data: UpdateShiftRatesRequest, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)):
    for role, rate in [("main_employee", data.main_employee), ("additional_employee", data.additional_employee)]:
        rate_obj = db.scalar(select(ShiftRate).where(ShiftRate.role == role))
        if rate_obj: rate_obj.rate = rate
        else: db.add(ShiftRate(role=role, rate=rate))
    db.commit()
    return {"status": "success", "main_employee": data.main_employee, "additional_employee": data.additional_employee}



# --- WEBSOCKET ENDPOINTS & REAL-TIME NOTIFICATIONS ---

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str | None = Query(None)):
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    try:
        user_id = verify_ws_token(token)
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect(websocket, user_id)

    welcome_msg = WSMessage(
        type="system",
        event="welcome",
        data={"message": f"Connected successfully as user {user_id}", "user_id": user_id},
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    await websocket.send_json(welcome_msg.model_dump())

    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg_json = json.loads(data)
                msg_type = msg_json.get("type")
                msg_event = msg_json.get("event")
                if msg_type == "ping" or msg_event == "ping" or data.strip().lower() == "ping":
                    pong_msg = WSMessage(
                        type="system",
                        event="pong",
                        data={},
                        timestamp=datetime.now(timezone.utc).isoformat()
                    )
                    await websocket.send_json(pong_msg.model_dump())
            except json.JSONDecodeError:
                if data.strip().lower() == "ping":
                    pong_msg = WSMessage(
                        type="system",
                        event="pong",
                        data={},
                        timestamp=datetime.now(timezone.utc).isoformat()
                    )
                    await websocket.send_json(pong_msg.model_dump())
    except WebSocketDisconnect:
        manager.disconnect(websocket, user_id)
    except Exception:
        manager.disconnect(websocket, user_id)


@app.post("/notifications/test/{user_id}")
async def send_test_notification(user_id: int, payload: Dict[str, Any] | None = None):
    data_content = payload if payload is not None else {"text": "Test notification from WS"}
    msg = WSMessage(
        type="notification",
        event="test_notification",
        data=data_content,
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    await manager.send_to_user(user_id, msg)
    return {"status": "sent", "user_id": user_id, "message": msg.model_dump()}


@app.post("/broadcast")
async def broadcast_message(payload: Dict[str, Any] | None = None):
    data_content = payload if payload is not None else {"text": "Broadcast message from WS"}
    msg = WSMessage(
        type="notification",
        event="broadcast",
        data=data_content,
        timestamp=datetime.now(timezone.utc).isoformat()
    )
    await manager.broadcast(msg)
    return {"status": "broadcasted", "message": msg.model_dump()}




# --- UNIFIED ENDPOINTS (ЕДИНЫЕ УНИВЕРСАЛЬНЫЕ ЭНДПОИНТЫ) ---

@app.get("/pvz", response_model=list[PVZOut])
def get_pvz_list(
    sort_by: Literal["id", "name", "address", "timezone", "created_at", "is_active"] = "name",
    order: Literal["asc", "desc"] = "asc",
    db: Session = Depends(get_db),
    u: User = Depends(get_current_user)
):
    stmt = select(PVZ)
    if u.role not in ("owner", "admin"):
        if u.role == "manager":
            stmt = stmt.where(PVZ.manager_user_id == u.id)
        else:
            if not u.assigned_pvz_ids:
                return []
            stmt = stmt.where(PVZ.id.in_(u.assigned_pvz_ids))
            
    sort_col_map = {
        "id": PVZ.id,
        "name": PVZ.name,
        "address": PVZ.address,
        "timezone": PVZ.timezone,
        "created_at": PVZ.created_at,
        "is_active": PVZ.is_active,
    }
    col = sort_col_map.get(sort_by, PVZ.name)
    stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
    return db.scalars(stmt).all()


@app.get("/shifts")
def get_unified_shifts(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    if scope == "my":
        shifts = db.scalars(select(Shift).where(Shift.user_id == u.id)).all()
        fines = db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id)).all()
        prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.user_id == u.id)).all()
        
        items = []
        for s in shifts:
            items.append((_format_history(s, True, db), s.start_time))
        for f in fines:
            items.append((_format_history(f, False, db), f.created_at))
        for p in prizes:
            items.append((_format_prize_history(p, db), p.created_at))
            
        def key_fn(x):
            dct, dt = x
            if sort_by in ("income", "calculated_salary"):
                return float(dct.get("income", 0) or dct.get("amount", 0) or 0)
            elif sort_by in ("fine_amount", "amount"):
                return float(dct.get("fine_amount", 0) or dct.get("amount", 0) or 0)
            elif sort_by in ("pvz", "pvz_name"):
                return str(dct.get("pvz", "") or "")
            elif sort_by in ("user", "userName", "user_full_name"):
                return str(dct.get("userName", "") or "")
            return dt or datetime.min.replace(tzinfo=timezone.utc)
            
        return [x[0] for x in sorted(items, key=key_fn, reverse=reverse)]

    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        stmt = select(Shift)
        if u.role == "manager":
            ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))).all()
                uids_set.update(uids)
            stmt = stmt.where(Shift.user_id.in_(list(uids_set)))
            
        sort_col_map = {
            "id": Shift.id,
            "created_at": Shift.created_at,
            "start_time": Shift.start_time,
            "date": Shift.start_time,
            "end_time": Shift.end_time,
            "income": Shift.income,
            "box_count": Shift.box_count,
            "fine_amount": Shift.fine_amount,
            "pvz": Shift.pvz_name,
            "pvz_name": Shift.pvz_name,
            "user": Shift.user_full_name,
            "userName": Shift.user_full_name,
            "user_full_name": Shift.user_full_name,
        }
        col = sort_col_map.get(sort_by, Shift.id)
        stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
        return db.scalars(stmt).all()

    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")
        shifts = db.scalars(select(Shift)).all()
        
        out = []
        for s in shifts:
            out.append({
                **_format_history(s, True, db),
                "total_hours": round(((ensure_utc(s.end_time) or now_utc()) - ensure_utc(s.start_time)).total_seconds()/3600, 2) if s.start_time else 0,
                "calculated_salary": s.income
            })
            
        def key_fn(x):
            if sort_by in ("income", "calculated_salary"):
                return float(x.get("income", 0) or x.get("amount", 0) or 0)
            elif sort_by in ("fine_amount", "amount"):
                return float(x.get("fine_amount", 0) or x.get("amount", 0) or 0)
            elif sort_by in ("pvz", "pvz_name"):
                return str(x.get("pvz", "") or "")
            elif sort_by in ("user", "userName", "user_full_name"):
                return str(x.get("userName", "") or "")
            return x.get("created_at") or ""
            
        return sorted(out, key=key_fn, reverse=reverse)


@app.post("/shifts/manual", response_model=ShiftOut)
def unified_manual_shift(
    data: ManualShiftRequest, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    if u.role == "manager":
        pvz = get_or_404(db, PVZ, data.pvz_id)
        if pvz.manager_user_id != u.id:
            raise HTTPException(403, "Не ваш ПВЗ")
    return _manual_shift_logic(data, db, bg_tasks)


@app.delete("/shifts/{s_id}")
def unified_delete_shift(
    s_id: int, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    s = get_or_404(db, Shift, s_id)
    if u.role == "manager":
        pvz = db.get(PVZ, s.pvz_id)
        if not pvz or pvz.manager_user_id != u.id:
            raise HTTPException(403, "Вы можете удалять смены только своих сотрудников")
    add_notification(db, bg_tasks, s.user_id, "Смена удалена", f"Смена на ПВЗ «{s.pvz_name}» удалена.", "error")
    db.delete(s)
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return {"success": True}


@app.get("/fines")
def get_unified_fines(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    if scope == "my":
        standalone_fines = db.scalars(select(StandaloneFine).where(StandaloneFine.user_id == u.id)).all()
        shift_fines = db.scalars(select(Shift).where(Shift.user_id == u.id, Shift.fine_amount > 0)).all()
        out = [_format_history(f, False, db) for f in standalone_fines] + \
              [_format_history(s, True, db) for s in shift_fines if not any(sf.shift_id == s.id for sf in standalone_fines)]
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        if u.role in ("owner", "admin"):
            sf_query = select(Shift).where(Shift.fine_amount > 0)
            st_query = select(StandaloneFine)
        else:
            ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))).all()
                uids_set.update(uids)
            uids_list = list(uids_set)
            sf_query = select(Shift).where(Shift.fine_amount > 0, Shift.user_id.in_(uids_list))
            st_query = select(StandaloneFine).where(StandaloneFine.user_id.in_(uids_list))
        
        standalone_fines = db.scalars(st_query).all()
        associated_shift_ids = {f.shift_id for f in standalone_fines if f.shift_id is not None}
        if associated_shift_ids:
            sf_query = sf_query.where(~Shift.id.in_(list(associated_shift_ids)))
        shifts_with_fines = db.scalars(sf_query).all()
        out = [_format_history(f, False, db) for f in standalone_fines] + [_format_history(s, True, db) for s in shifts_with_fines]
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")
        standalone_fines = db.scalars(select(StandaloneFine)).all()
        associated_shift_ids = {f.shift_id for f in standalone_fines if f.shift_id is not None}
        legacy_shifts_query = select(Shift).where(Shift.fine_amount > 0)
        if associated_shift_ids:
            legacy_shifts_query = legacy_shifts_query.where(~Shift.id.in_(list(associated_shift_ids)))
        legacy_shifts = db.scalars(legacy_shifts_query).all()
        out = [_format_history(f, False, db) for f in standalone_fines] + [_format_history(s, True, db) for s in legacy_shifts]
    
    def key_fn(x):
        if sort_by in ("amount", "fine_amount"):
            return float(x.get("fine_amount", 0) or x.get("amount", 0) or 0)
        elif sort_by in ("reason", "fine_reason"):
            return str(x.get("fine_reason", "") or x.get("reason", "") or "")
        elif sort_by in ("user", "userName", "user_full_name"):
            return str(x.get("userName", "") or "")
        elif sort_by in ("pvz", "pvz_name"):
            return str(x.get("pvz", "") or "")
        return x.get("created_at") or ""
        
    return sorted(out, key=key_fn, reverse=reverse)


@app.post("/fines")
def issue_unified_fine(
    data: IssueFineRequest, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    if u.role == "manager":
        target_user = get_or_404(db, User, data.user_id)
        ids = set(db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all())
        if not (ids & set(target_user.assigned_pvz_ids or [])) and target_user.id != u.id:
            raise HTTPException(403, "Вы не можете штрафовать чужих сотрудников")
    return _issue_fine_logic(data, db, bg_tasks)


@app.delete("/fines/{f_id}")
def delete_unified_fine(
    f_id: int, 
    bg_tasks: BackgroundTasks, 
    is_standalone: bool = True, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    if is_standalone:
        f = get_or_404(db, StandaloneFine, f_id)
        if u.role == "manager":
            target_user = db.get(User, f.user_id)
            ids = set(db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all())
            if target_user and not (ids & set(target_user.assigned_pvz_ids or [])) and target_user.id != u.id:
                raise HTTPException(403, "Не ваш сотрудник")
        add_notification(db, bg_tasks, f.user_id, "Штраф отменён", f"Штраф {f.amount} руб. аннулирован.", "success")
        if f.shift_id:
            shift = db.get(Shift, f.shift_id)
            if shift:
                shift.fine_amount = max(0, shift.fine_amount - f.amount)
        db.delete(f)
    else:
        s = get_or_404(db, Shift, f_id)
        if u.role == "manager":
            pvz = db.get(PVZ, s.pvz_id)
            if not pvz or pvz.manager_user_id != u.id:
                raise HTTPException(403, "Не ваш ПВЗ")
        add_notification(db, bg_tasks, s.user_id, "Штраф отменён", f"Штраф {s.fine_amount} руб. аннулирован.", "success")
        s.fine_amount, s.fine_reason = 0, ""
    db.commit()
    return {"status": "success"}


@app.get("/prizes")
def get_unified_prizes(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    reverse = (order == "desc")

    if scope == "my":
        prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.user_id == u.id)).all()
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        if u.role in ("owner", "admin"):
            prizes = db.scalars(select(SeasonalPrize)).all()
        else:
            ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids_set = {u.id}
            if ids:
                uids = db.scalars(select(User.id).where(User.is_active, User.assigned_pvz_ids.overlap(list(ids)))).all()
                uids_set.update(uids)
            prizes = db.scalars(select(SeasonalPrize).where(SeasonalPrize.user_id.in_(list(uids_set)))).all()
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")
        prizes = db.scalars(select(SeasonalPrize)).all()

    out = [_format_prize_history(p, db) for p in prizes]
    
    def key_fn(x):
        if sort_by == "amount":
            return float(x.get("amount", 0) or 0)
        elif sort_by == "season":
            return str(x.get("season", "") or "")
        elif sort_by == "rank":
            return int(x.get("rank", 0) or 0)
        elif sort_by in ("user", "userName", "user_full_name"):
            return str(x.get("userName", "") or "")
        return x.get("created_at") or ""
    return sorted(out, key=key_fn, reverse=reverse)


@app.post("/prizes")
def issue_unified_prize(
    data: IssuePrizeRequest, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    if u.role == "manager":
        target_user = get_or_404(db, User, data.user_id)
        ids = set(db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all())
        if not (ids & set(target_user.assigned_pvz_ids or [])) and target_user.id != u.id:
            raise HTTPException(403, "Вы не можете премировать чужих сотрудников")
    return _issue_prize_logic(data, db, bg_tasks)


@app.delete("/prizes/{prize_id}")
def delete_unified_prize(
    prize_id: int, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    prize = get_or_404(db, SeasonalPrize, prize_id)
    if u.role == "manager":
        target_user = db.get(User, prize.user_id)
        ids = set(db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all())
        if target_user and not (ids & set(target_user.assigned_pvz_ids or [])) and target_user.id != u.id:
            raise HTTPException(403, "Не ваш сотрудник")
    add_notification(db, bg_tasks, prize.user_id, "Премия отменена", f"Премия в размере {prize.amount} руб. была аннулирована.", "error")
    db.delete(prize)
    db.commit()
    broadcast_data_update("leaderboard_updated")
    return {"status": "success"}


@app.get("/applications")
def get_unified_applications(
    scope: Literal["my", "managed", "all"] = "my",
    sort_by: str = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role == "admin" and scope == "my":
        scope = "all"

    stmt = select(UserApplication)

    if scope == "my":
        stmt = stmt.where(UserApplication.user_id == u.id)
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        if u.role == "manager":
            pvz_ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids = set(db.scalars(select(User.id).where(User.assigned_pvz_ids.overlap(list(pvz_ids)))).all()) if pvz_ids else set()
            uids.add(u.id)
            stmt = stmt.where(UserApplication.user_id.in_(list(uids)))
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ только для администраторов")

    sort_col_map = {
        "id": UserApplication.id,
        "created_at": UserApplication.created_at,
        "status": UserApplication.status,
        "type": UserApplication.type,
        "user_full_name": UserApplication.user_full_name,
        "user": UserApplication.user_full_name,
        "userName": UserApplication.user_full_name,
    }
    col = sort_col_map.get(sort_by, UserApplication.created_at)
    stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
    return db.scalars(stmt).all()


@app.post("/applications", status_code=201)
async def create_unified_application(
    bg_tasks: BackgroundTasks,
    type: str = Form(...),
    file: UploadFile = File(...),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    await validate_file(file)
    try:
        tg_id = await upload_to_telegram(file)
        app_obj = UserApplication(
            user_id=u.id,
            user_full_name=u.full_name or u.login,
            type=type,
            text=f"Прикреплен документ: {file.filename}",
            telegram_file_id=tg_id,
            original_name=file.filename,
            status="pending",
            is_signed=True
        )
        db.add(app_obj)
        db.commit()
        db.refresh(app_obj)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка сервера при сохранении документа: {str(e)}")
    
    add_notification(db, bg_tasks, u.id, "Заявление отправлено на проверку", f"Заявление по типу «{type}» успешно получено.", "success")
    m_id = db.get(PVZ, u.selected_pvz_id).manager_user_id if u.selected_pvz_id and db.get(PVZ, u.selected_pvz_id) else db.scalar(select(User.id).where(User.role.in_(["manager", "owner"])))
    if m_id:
        add_notification(db, bg_tasks, m_id, "Новое заявление сотрудника", f"Сотрудник {u.full_name or u.login} отправил заявление «{type}».", "application_request")
    db.commit()
    return {"success": True, "application_id": app_obj.id}


@app.post("/applications/{app_id}/resolve")
def resolve_unified_application(
    app_id: int, 
    data: ResolveAppRequest, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
    app_obj = get_or_404(db, UserApplication, app_id)
    if data.status not in {"approved", "rejected"}:
        raise HTTPException(400, "Неверный статус")
    
    if u.role == "manager":
        target_user = db.get(User, app_obj.user_id)
        ids = set(db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all())
        if target_user and not (ids & set(target_user.assigned_pvz_ids or [])) and target_user.id != u.id:
            raise HTTPException(403, "Вы не можете рассматривать заявления чужих сотрудников")
            
    app_obj.status = data.status
    is_appr = data.status == "approved"
    reason_text = f" Причина: {data.reason}" if data.reason else ""
    add_notification(db, bg_tasks, app_obj.user_id, "Заявление одобрено" if is_appr else "Заявление отклонено", f"Ваше заявление «{app_obj.type}» было {'одобрено' if is_appr else 'отклонено'}.{reason_text}".strip(), "success" if is_appr else "error")
    db.commit()
    return {"status": "success"}


@app.get("/users", response_model=list[UserOut])
def get_unified_users(
    scope: Literal["managed", "all"] = "managed",
    sort_by: str = "id",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if u.role not in ("manager", "owner", "admin"):
        raise HTTPException(403, "Доступ запрещен")
        
    stmt = select(User).where(User.is_active)
    if scope == "managed" and u.role == "manager":
        ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
        if not ids:
            return []
        stmt = stmt.where(User.assigned_pvz_ids.overlap(list(ids)))
        
    sort_col_map = {
        "id": User.id,
        "full_name": User.full_name,
        "login": User.login,
        "email": User.email,
        "role": User.role,
        "created_at": User.created_at,
        "is_active": User.is_active,
    }
    col = sort_col_map.get(sort_by, User.id)
    stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
    users = db.scalars(stmt).all()
    return fetch_users_with_stats(db, users)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000)
