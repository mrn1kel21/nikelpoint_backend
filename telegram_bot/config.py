import os
import logging
from aiogram import Bot, Dispatcher
from dotenv import load_dotenv

load_dotenv()

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("telegram_bot")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BACKEND_URL = os.getenv("BACKEND_URL", "https://nikelpoint-backend.onrender.com").rstrip("/")
PROXY_URL = os.getenv("TELEGRAM_PROXY")
BOT_INTERNAL_KEY = os.getenv("INTERNAL_BOT_KEY", "")
SITE_URL = os.getenv("SITE_URL", "https://nikelpoint-frontend.vercel.app")

# Пагинация для списков в боте
SHIFTS_PER_PAGE = 5
FINES_PER_PAGE = 5
PRIZES_PER_PAGE = 5

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()