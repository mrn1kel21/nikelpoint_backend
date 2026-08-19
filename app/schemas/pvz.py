from datetime import datetime
from typing import Dict, Any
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

class CreatePVZRequest(BaseSchema):
    name: str
    address: str
    allowed_ips: str | None = None
    manager_user_id: int | None = None
    timezone: str | None = "Europe/Moscow"

class UpdatePVZRequest(BaseSchema):
    name: str | None = None
    address: str | None = None
    allowed_ips: str | None = None
    manager_user_id: int | None = None
    has_active_shift: bool | None = None
    timezone: str | None = None
    is_active: bool | None = None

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