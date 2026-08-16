# File: max_bot/max_config.py
import os
import logging
from dotenv import load_dotenv

load_dotenv()

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("max_bot")

MAX_TOKEN = os.getenv("MAX_TOKEN", "")
# По умолчанию используем локальный сетевой адрес контейнера для мгновенной связи с базой данных
BACKEND_URL = os.getenv("BACKEND_URL", "https://nikelpoint-backend.onrender.com").rstrip("/")
BOT_INTERNAL_KEY = os.getenv("INTERNAL_BOT_KEY", "")
SITE_URL = os.getenv("SITE_URL", "http://127.0.0.1:5173")

SHIFTS_PER_PAGE = 5
MAX_API_URL = "https://platform-api2.max.ru"

# По умолчанию False, чтобы Телеграм и MAX-аккаунты не затирали друг друга в UNIQUE-полях БД
REUSE_TELEGRAM_ENDPOINTS = os.getenv("REUSE_TELEGRAM_ENDPOINTS", "False").lower() in ("true", "1", "yes")

if not MAX_TOKEN:
    logger.warning("Переменная окружения MAX_TOKEN не установлена.")