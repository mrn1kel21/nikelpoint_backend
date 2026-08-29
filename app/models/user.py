from datetime import datetime, timezone
from sqlalchemy import String, Text, Integer, BigInteger, ForeignKey, DateTime, Boolean, LargeBinary
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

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
    
    # Хранение бинарных данных аватарки прямо в БД + метаданные
    avatar_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True) # Исходник (Full HD / 4K)
    avatar_mime: Mapped[str | None] = mapped_column(String(64), default="image/jpeg", nullable=True)
    avatar_thumb_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True) # Миниатюра (250x250)
    avatar_thumb_mime: Mapped[str | None] = mapped_column(String(64), default="image/webp", nullable=True)
    avatar_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    
    # Хранение ID файла и ID сообщения в Telegram (резервный бэкап)
    avatar_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    avatar_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    
    lite_mode: Mapped[bool] = mapped_column(default=False)
    use_bottom_menu: Mapped[bool] = mapped_column(default=False)
    selected_pvz_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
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