from app.routers.auth import router as auth_router
from app.routers.users import router as users_router
from app.routers.pvz import router as pvz_router
from app.routers.shifts import router as shifts_router
from app.routers.schedule import router as schedule_router
from app.routers.fines_prizes import router as fines_prizes_router
from app.routers.files_apps import router as files_apps_router
from app.routers.notifications import router as notifications_router

__all__ = [
    "auth_router",
    "users_router",
    "pvz_router",
    "shifts_router",
    "schedule_router",
    "fines_prizes_router",
    "files_apps_router",
    "notifications_router"
]