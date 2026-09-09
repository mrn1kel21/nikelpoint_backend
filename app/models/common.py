from datetime import datetime, timezone
from sqlalchemy import String, Text, Integer, ForeignKey, DateTime, Boolean, JSON
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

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
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True) # 👈 Добавлено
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
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True) # 👈 Добавлено
    is_signed: Mapped[bool] = mapped_column(default=False)
    telegram_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    original_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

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