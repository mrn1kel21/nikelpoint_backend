from datetime import datetime
from pydantic import BaseModel
from app.schemas.base import BaseSchema

class NotificationOut(BaseSchema):
    id: int
    user_id: int
    title: str
    text: str
    type: str
    read: bool
    requester_id: int | None = None
    pvz_id: int | None = None
    status: str | None = None
    reject_reason: str | None = None  # 👈 Добавлено
    created_at: datetime

class IssueFineRequest(BaseSchema):
    user_id: int
    amount: int
    reason: str
    shift_id: int | None = None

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

class ApplicationCreate(BaseSchema):
    type: str
    text: str
    is_signed: bool

class ResolveAppRequest(BaseSchema):
    status: str
    reason: str | None = None

class StoredFileOut(BaseSchema):
    id: int
    telegram_file_id: str
    original_name: str
    content_type: str | None
    uploaded_by: int
    file_category: str | None
    pvz_id: int | None = None
    report_type: str | None = None
    created_at: datetime

class BulkDeleteRequest(BaseSchema):
    ids: list[int]

class PushSubscriptionModel(BaseSchema):
    endpoint: str
    keys: dict