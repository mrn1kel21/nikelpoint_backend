from datetime import datetime, timezone
from sqlalchemy import Column, Integer, BigInteger, Float, ForeignKey, JSON, UniqueConstraint, String, Text, DateTime
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

def now_utc() -> datetime:
    return datetime.now(timezone.utc)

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
    
    # Индивидуальные ставки (руб/час)
    main_rate: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    additional_rate: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # 👇 Интеграция с картами Wildberries
    wb_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    rating_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)

class PVZSchedule(Base):
    __tablename__ = "pvz_schedules"

    id = Column(Integer, primary_key=True, index=True)
    pvz_id = Column(Integer, ForeignKey("pvz.id", ondelete="CASCADE"), nullable=False)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)
    data = Column(JSON, nullable=False)

    __table_args__ = (
        UniqueConstraint("pvz_id", "year", "month", name="_pvz_year_month_uc"),
    )