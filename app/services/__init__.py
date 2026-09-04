from app.services.websocket import (
    manager,
    heartbeat_loop,
    broadcast_data_update,
    broadcast_pvz_shift_status,
)
from app.services.telegram import (
    upload_to_telegram,
    upload_avatar_to_telegram,
    delete_telegram_message,
    upload_files_to_telegram,
    upload_registration_docs_to_telegram,
    verify_telegram_id_token,
    exchange_vk_code_for_user_info,
    file_url,
)
from app.services.max_bot import register_max_webhook
from app.services.push import add_notification, dispatch_web_pushes
from app.services.email import send_email_via_mailersend
from app.services.shift_tasks import (
    auto_close_shifts_loop,
    get_rate_for_role,
    get_safe_tz,
    _format_history,         # 👈 Добавлен импорт
    _format_prize_history   # 👈 Добавлен импорт
)

__all__ = [
    "manager",
    "heartbeat_loop",
    "broadcast_data_update",
    "broadcast_pvz_shift_status",
    "upload_to_telegram",
    "upload_avatar_to_telegram",
    "delete_telegram_message",
    "upload_files_to_telegram",
    "upload_registration_docs_to_telegram",
    "verify_telegram_id_token",
    "exchange_vk_code_for_user_info",
    "file_url",
    "register_max_webhook",
    "add_notification",
    "dispatch_web_pushes",
    "send_email_via_mailersend",
    "auto_close_shifts_loop",
    "get_rate_for_role",
    "get_safe_tz",
    "_format_prize_history",
    "_format_history"
]