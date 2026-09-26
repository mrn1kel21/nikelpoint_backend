import sys
import logging
import asyncio
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import select

project_root = Path(__file__).resolve().parent
sys.path.append(str(project_root / "max_bot"))
sys.path.append(str(project_root / "telegram_bot"))

from max_bot.certs_loader import init_russian_certs
from app.core.config import IS_RENDER
from app.core.limiter import limiter
from app.core.database import engine, Base, SessionLocal, check_and_add_application_columns
from app.models.shift import ShiftRate

from app.services import websocket as ws_service
from app.services.websocket import heartbeat_loop
from app.services.shift_tasks import auto_close_shifts_loop

from app.services.wb_rating import auto_sync_wb_ratings_loop

from app.routers import (
    auth_router, users_router, pvz_router, shifts_router,
    schedule_router, fines_prizes_router, files_apps_router, notifications_router
)

logger = logging.getLogger("main")

@asynccontextmanager
async def lifespan(app: FastAPI):
    ws_service.MAIN_LOOP = asyncio.get_running_loop()
    print(f"[BACKEND] Главный Event Loop зарегистрирован: {ws_service.MAIN_LOOP}")

    try:
        init_russian_certs()
        print("[BACKEND] Сертификаты Минцифры инициализированы.")
    except Exception as e:
        logger.warning(f"Ошибка загрузки сертификатов: {e}")

    Base.metadata.create_all(bind=engine)
    check_and_add_application_columns()

    with SessionLocal() as db:
        for r_name in ["main_employee", "additional_employee"]:
            if not db.scalar(select(ShiftRate).where(ShiftRate.role == r_name)):
                db.add(ShiftRate(role=r_name, rate=0))
        db.commit()

    from telegram_bot.bot import bot as tg_bot, dp as tg_dp
    tg_task = asyncio.create_task(tg_dp.start_polling(tg_bot))
    print("[BACKEND] Telegram бот успешно запущен.")

    from app.services.max_bot import register_max_webhook
    asyncio.create_task(register_max_webhook())

    auto_close_task = asyncio.create_task(auto_close_shifts_loop())
    ws_heartbeat_task = asyncio.create_task(heartbeat_loop())
    
    # 👇 Запуск автосинхронизации рейтингов WB (каждые 2 часа)
    wb_sync_task = asyncio.create_task(auto_sync_wb_ratings_loop(interval_hours=2))

    yield

    ws_heartbeat_task.cancel()
    auto_close_task.cancel()
    wb_sync_task.cancel()  # 👈 Остановка задачи при выключении

    try:
        await tg_dp.stop_polling()
        await tg_bot.session.close()
        tg_task.cancel()
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка при остановке Telegram бота: {e}")

    try:
        from max_bot.bot import close_session as close_max_session
        await close_max_session()
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка закрытия сессии MAX: {e}")

    try:
        from app.services.email import close_email_client
        await close_email_client()
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка закрытия email клиента: {e}")

    try:
        from telegram_bot.utils import close_bot_session
        await close_bot_session()
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка закрытия сессии Telegram: {e}")

    engine.dispose()

app = FastAPI(
    title="NikelPoint API",
    version="1.1.0",
    lifespan=lifespan,
    docs_url=None if IS_RENDER else "/docs",
    redoc_url=None if IS_RENDER else "/redoc",
    openapi_url=None if IS_RENDER else "/openapi.json"
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://mrnikel.ru",               # 👈 Ваш новый фронтенд
        "https://www.mrnikel.ru",           # 👈 Фронтенд с www
        "https://api.mrnikel.ru",           # 👈 Ваш новый бэкенд
        "https://nikelpoint-frontend.vercel.app",
        "https://nikelpoint-backend.onrender.com",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://192.168.0.102:5173",
        "http://192.168.0.104:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://192.168.0.102:5174",
        "http://192.168.0.104:5174",
    ],
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(pvz_router)
app.include_router(shifts_router)
app.include_router(schedule_router)
app.include_router(fines_prizes_router)
app.include_router(files_apps_router)
app.include_router(notifications_router)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000)