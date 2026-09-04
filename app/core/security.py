import uuid
import bcrypt
import anyio
import hmac
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.config import (
    SECRET_KEY, ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES,
    ADMIN_USERNAME, INTERNAL_BOT_KEY
)
from app.core.database import get_db, get_or_404

security = HTTPBearer()

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def ensure_utc(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else (dt.astimezone(timezone.utc) if dt else None)

# --- ХЕШИРОВАНИЕ ПАРОЛЕЙ ---
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

def verify_password(p: str, h: str) -> bool:
    return bcrypt.checkpw(p.encode(), h.encode())

async def hash_password_async(password: str) -> str:
    return await anyio.to_thread.run_sync(hash_password, password)

async def verify_password_async(p: str, h: str) -> bool:
    return await anyio.to_thread.run_sync(verify_password, p, h)

# --- ГЕНЕРАЦИЯ И ДЕКОДИРОВАНИЕ JWT ---
def create_access_token(sub: str, exp_delta: timedelta, role: str | None = None) -> str:
    data = {"sub": sub, "exp": now_utc() + exp_delta}
    if role:
        data["role"] = role
    return jwt.encode(data, SECRET_KEY, algorithm=ALGORITHM)

def create_refresh_token(sub: str, exp_delta: timedelta) -> tuple[str, str, datetime]:
    exp, jti = now_utc() + exp_delta, uuid.uuid4().hex
    return jwt.encode({"sub": sub, "exp": exp, "jti": jti, "typ": "refresh"}, SECRET_KEY, algorithm=ALGORITHM), jti, exp

def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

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

def tg_guard(x_bot_key: str):
    if not INTERNAL_BOT_KEY or not x_bot_key or not hmac.compare_digest(x_bot_key, INTERNAL_BOT_KEY):
        raise HTTPException(status_code=403, detail="Forbidden: Invalid or missing bot key")

# --- ЗАВИСИМОСТИ FASTAPI ---
def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(security), 
    db: Session = Depends(get_db)
):
    from app.models.user import User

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
        raise HTTPException(status_code=401, detail="Invalid token sub")

    # Безопасный сброс выбранного ПВЗ по истечении 12 часов
    if user.selected_pvz_expires_at and now_utc() > ensure_utc(user.selected_pvz_expires_at):
        user.selected_pvz_id = None
        user.selected_pvz_expires_at = None
        try:
            db.execute(
                update(User)
                .where(User.id == user.id, User.selected_pvz_expires_at < now_utc())
                .values(selected_pvz_id=None, selected_pvz_expires_at=None)
            )
            db.commit()
        except Exception:
            db.rollback()
            # В памяти для текущего запроса значения гарантированно остаются сброшенными
            user.selected_pvz_id = None
            user.selected_pvz_expires_at = None

    return user

def require_roles(roles: set[str]):
    def checker(u = Depends(get_current_user)):
        if u.role not in roles:
            raise HTTPException(status_code=403, detail="Доступ запрещен")
        return u
    return checker

get_manager_user = require_roles({"manager", "owner", "admin"})

def get_current_admin(creds: HTTPAuthorizationCredentials = Depends(security)) -> str:
    payload = decode_token(creds.credentials)
    if payload.get("role") == "admin" and str(payload.get("sub")) == ADMIN_USERNAME:
        return ADMIN_USERNAME
    raise HTTPException(status_code=403, detail="Forbidden")