from datetime import datetime
from pydantic import BaseModel
from app.schemas.base import BaseSchema

class ShiftStats(BaseSchema):
    pkg_mailka: int = 0
    pkg_medium: int = 0
    pkg_large: int = 0
    tape: int = 0
    re_16_25: int = 0
    re_25_40: int = 0
    re_30_40: int = 0
    re_50_60: int = 0
    re_70_80: int = 0

class ShiftOpenRequest(BaseSchema):
    pvz_id: int
    shift_role: str
    box_count: int = 0

class ShiftCloseRequest(ShiftStats):
    shift_id: int
    rating: float | None = None
    next_staff_name: str | None = None
    next_staff_phone: str | None = None

class ShiftOut(ShiftStats, BaseSchema):
    id: int
    user_id: int
    user_full_name: str
    pvz_id: int
    pvz_name: str
    shift_role: str | None = None
    start_time: datetime
    end_time: datetime | None = None
    status: str
    income: float
    rating: float | None = None
    box_count: int
    next_staff_name: str | None = None
    next_staff_phone: str | None = None
    fine_amount: int = 0
    fine_reason: str = ""
    is_manual: bool | None = False

class ManualShiftRequest(BaseSchema):
    user_id: int
    pvz_id: int
    start_time: datetime
    end_time: datetime
    income: float
    shift_role: str | None = "main_employee"

class UpdateShiftRatesRequest(BaseModel):
    main_employee: int
    additional_employee: int

class PvzShiftsResponse(BaseSchema):
    main_employee: ShiftOut | None = None
    additional_employee: ShiftOut | None = None