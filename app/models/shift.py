from datetime import datetime, timezone
from sqlalchemy import String, Float, Boolean, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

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
    box_count: Mapped[int] = mapped_column(Integer, default=0)
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    
    # Статистика упаковки/расходников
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

class ShiftRate(Base):
    __tablename__ = "shift_rates"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    rate: Mapped[int] = mapped_column(default=0)