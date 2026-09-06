import re
from datetime import datetime
from pydantic import BaseModel, EmailStr, Field, field_validator
from app.schemas.base import BaseSchema
from app.core.config import ALLOWED_USER_ROLES

class SeasonalPrizeOut(BaseSchema):
    id: int
    season: str = "Премия"
    rank: int = 0
    amount: int = 0
    congratulations: str = ""
    created_at: datetime | None = None

class UserOut(BaseSchema):
    id: int
    login: str
    email: str
    role: str = "user"
    is_active: bool = True
    lite_mode: bool = False
    use_bottom_menu: bool = True
    selected_pvz_id: int | None = None
    selected_pvz_expires_at: datetime | None = None
    full_name: str | None = None
    phone: str | None = None
    birth_date: str | None = None
    address: str | None = None
    bank_name: str | None = None
    card_number: str | None = None
    passport_url: str | None = None
    registration_url: str | None = None
    inn_url: str | None = None
    snils_url: str | None = None
    avatar_url: str | None = None           # 👈 Миниатюра (быстрая)
    avatar_full_url: str | None = None      # 👈 Оригинал высокого качества
    avatar_path: str | None = None
    timezone: str | None = "Europe/Moscow"
    assigned_pvz_ids: list[int] = Field(default_factory=list)
    telegram_id: str | None = None
    max_id: str | None = None
    yandex_id: str | None = None
    vk_id: str | None = None
    google_id: str | None = None
    mailru_id: str | None = None
    is_email_verified: bool = False
    created_at: datetime | None = None
    main_shifts_count: int = 0
    additional_shifts_count: int = 0
    has_active_shift: bool = False
    has_pin_code: bool = False
    seasonal_prizes: list[SeasonalPrizeOut] = Field(default_factory=list)

class UpdateProfileRequest(BaseSchema):
    full_name: str
    birth_date: str
    phone: str
    address: str
    bank_name: str
    card_number: str
    timezone: str | None = "Europe/Moscow"

    @field_validator("phone", "card_number", mode="before")
    def clean_digits(cls, v):
        return re.sub(r"\D", "", v) if v else v

class UpdateUserRoleRequest(BaseSchema):
    user_id: int
    role: str

    @field_validator("role")
    def validate_role(cls, v):
        role = "owner" if v.lower() == "admin" else v.lower()
        if role not in ALLOWED_USER_ROLES:
            raise ValueError("Недопустимая роль")
        return role

class UpdateUserStatusRequest(BaseSchema):
    user_id: int
    is_active: bool

class UpdateLiteModeRequest(BaseSchema):
    lite_mode: bool

class UpdateMenuPreferenceRequest(BaseModel):
    use_bottom_menu: bool

class UpdateTimezoneRequest(BaseModel):
    timezone: str