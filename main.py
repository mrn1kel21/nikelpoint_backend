import sys
import logging
import asyncio
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from sqlalchemy import select

# Добавление путей для внутренних ботов в sys.path
project_root = Path(__file__).resolve().parent
sys.path.append(str(project_root / "max_bot"))
sys.path.append(str(project_root / "telegram_bot"))

from max_bot.certs_loader import init_russian_certs
from max_bot.bot import process_bot_started, process_callback, process_message

# Импорт ядра, базы данных и конфигураций
from app.core.config import IS_RENDER
from app.core.database import engine, Base, SessionLocal
from app.models.shift import ShiftRate

# Импорт сервисов и фоновых задач
from app.services import websocket as ws_service
from app.services.websocket import heartbeat_loop
from app.services.shift_tasks import auto_close_shifts_loop

# Импорт роутеров
from app.routers import (
    auth_router, users_router, pvz_router, shifts_router,
    schedule_router, fines_prizes_router, files_apps_router, notifications_router
)

logger = logging.getLogger("main")

# Ограничитель частоты запросов (Rate Limiter)
limiter = Limiter(key_func=get_remote_address)

# --- УПРАВЛЕНИЕ ЖИЗНЕННЫМ ЦИКЛОМ ПРИЛОЖЕНИЯ (LIFESPAN) ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Захватываем главный Event Loop для WebSocket-сервиса
    main_loop = asyncio.get_running_loop()
    ws_service.MAIN_LOOP = main_loop
    print(f"[BACKEND] Главный Event Loop зарегистрирован: {main_loop}")

    # 2. Инициализация российских сертификатов Минцифры
    try:
        init_russian_certs()
        print("[BACKEND] Российские сертификаты успешно инициализированы.")
    except Exception as e:
        logger.warning(f"Ошибка загрузки сертификатов: {e}")

    # 3. Создание таблиц и начальных ставок в БД
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        for r_name in ["main_employee", "additional_employee"]:
            if not db.scalar(select(ShiftRate).where(ShiftRate.role == r_name)):
                db.add(ShiftRate(role=r_name, rate=0))
        db.commit()

    # 4. Запуск Telegram-бота, MAX вебхука и фоновых задач
    from telegram_bot.bot import bot as tg_bot, dp as tg_dp
    tg_task = asyncio.create_task(tg_dp.start_polling(tg_bot))
    print("[BACKEND] Telegram бот запущен.")
    print("[BACKEND] MAX бот работает в режиме Webhook.")

    # 👈 АВТО-РЕГИСТРАЦИЯ ВЕБХУКА MAX ПРИ СТАРТЕ СЕРВЕРА
    from app.services.max_bot import register_max_webhook  # 👈 Импортируем из нового max_bot.py
    asyncio.create_task(register_max_webhook())

    auto_close_task = asyncio.create_task(auto_close_shifts_loop())
    ws_heartbeat_task = asyncio.create_task(heartbeat_loop())

    yield  # --- Сервер принимает запросы ---

    # 5. Грациозная остановка (Shutdown)
    print("[BACKEND] Остановка фоновых задач и сессий...")
    ws_heartbeat_task.cancel()
    auto_close_task.cancel()

    try:
        await tg_dp.stop_polling()
        await tg_bot.session.close()
        tg_task.cancel()
        print("[BACKEND] Telegram бот остановлен.")
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка при остановке Telegram бота: {e}")

    try:
        from max_bot.bot import close_session as close_max_session
        await close_max_session()
        print("[BACKEND] Сессия MAX бота закрыта.")
    except Exception as e:
        print(f"[BACKEND-ERROR] Ошибка закрытия сессии MAX: {e}")

    engine.dispose()

# --- ИНИЦИАЛИЗАИЯ ПРИЛОЖЕНИЯ FASTAPI ---
app = FastAPI(
    title="NikelPoint API",
    version="1.1.0",
    lifespan=lifespan,
    # Выключаем /docs для анонимов на Render, оставляем активным на localhost
    docs_url=None if IS_RENDER else "/docs",
    redoc_url=None if IS_RENDER else "/redoc",
    openapi_url=None if IS_RENDER else "/openapi.json"
)

# Ограничение частоты запросов
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Мидлвары (CORS и сжатие GZip)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://nikelpoint-frontend.vercel.app",
        "https://nikelpoint-backend.onrender.com",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://192.168.0.102:5173",
    ],
    # Разрешает запросы с любых поддоменов Vercel (например, с превью-ссылок)
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# --- ПОДКЛЮЧЕНИЕ ВСЕХ МОДУЛЬНЫХ РОУТЕРОВ ---
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(pvz_router)
app.include_router(shifts_router)
app.include_router(schedule_router)
app.include_router(fines_prizes_router)
app.include_router(files_apps_router)
app.include_router(notifications_router)

# --- ТОЧКА ВХОДА ДЛЯ ЛОКАЛЬНОГО ЗАПУСКА ---
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)