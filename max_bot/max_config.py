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

MAX_TOKEN = os.getenv("MAX_BOT_TOKEN") or os.getenv("MAX_TOKEN", "f9LHodD0cOJvm09n1-yZArz9WOQ9ifORT8eDA-ufZlGas2tKq0PKnv_gI2JG51eq6IJjP155Hm9x756IlRom")
BACKEND_URL = os.getenv("BACKEND_URL", "https://nikelpoint-backend.onrender.com").rstrip("/")
BOT_INTERNAL_KEY = os.getenv("INTERNAL_BOT_KEY", "")
SITE_URL = os.getenv("SITE_URL", "https://nikelpoint-frontend.vercel.app")

SHIFTS_PER_PAGE = 5
FINES_PER_PAGE = 5
PRIZES_PER_PAGE = 5
MAX_API_URL = "https://platform-api2.max.ru"

REUSE_TELEGRAM_ENDPOINTS = os.getenv("REUSE_TELEGRAM_ENDPOINTS", "False").lower() in ("true", "1", "yes")

if not MAX_TOKEN:
    logger.warning("Переменная окружения MAX_TOKEN не установлена.")