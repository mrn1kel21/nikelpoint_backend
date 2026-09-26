from datetime import datetime
from typing import Dict, Any
from pydantic import Field
from app.schemas.base import BaseSchema

class PVZOut(BaseSchema):
    id: int
    name: str
    address: str
    allowed_ips: str | None = None
    manager_user_id: int | None = None
    timezone: str | None = "Europe/Moscow"
    has_active_shift: bool
    is_active: bool
    created_at: datetime
    main_rate: int = 0
    additional_rate: int = 0
    # 👇 Новые поля
    wb_id: int | None = None
    rating: float | None = None
    rating_updated_at: datetime | None = None

class CreatePVZRequest(BaseSchema):
    name: str
    address: str
    allowed_ips: str | None = None
    manager_user_id: int | None = None
    timezone: str | None = "Europe/Moscow"
    main_rate: int = Field(..., ge=0, description="Ставка основного сотрудника (₽/час)")
    additional_rate: int = Field(..., ge=0, description="Ставка дополнительного сотрудника (₽/час)")
    # 👇 Опциональный ID ПВЗ на картах WB
    wb_id: int | None = None

class UpdatePVZRequest(BaseSchema):
    name: str | None = None
    address: str | None = None
    allowed_ips: str | None = None
    manager_user_id: int | None = None
    has_active_shift: bool | None = None
    timezone: str | None = None
    is_active: bool | None = None
    main_rate: int | None = Field(None, ge=0)
    additional_rate: int | None = Field(None, ge=0)
    # 👇 Возможность изменить или привязать WB ID
    wb_id: int | None = None
    rating: float | None = None

class UpdateSelectedPvz(BaseSchema):
    pvz_id: int | None = None

class ScheduleUpdate(BaseSchema):
    data: Dict[str, Any]

class ResolveAccessRequest(BaseSchema):
    status: str
    reason: str | None = None

class AssignEmployeeRequest(BaseSchema):
    pvz_id: int
    full_name: str
    phone: str