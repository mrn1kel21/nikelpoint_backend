import os
import re
from pathlib import Path
from dotenv import load_dotenv
from fastapi import HTTPException, UploadFile

try:
    import magic
except ImportError:
    magic = None

load_dotenv()

# --- ФЛАГИ ОКРУЖЕНИЯ ---
IS_VERCEL = os.getenv("VERCEL") == "1"
IS_RENDER = os.getenv("RENDER") == "true" or os.getenv("RENDER_SERVICE_ID") is not None

# --- ПУТИ К ДИРЕКТОРИЯМ ---
if IS_VERCEL:
    UPLOAD_DIR = Path("/tmp/uploads")
    TEMPLATES_DIR = Path("/tmp/templates")
else:
    UPLOAD_DIR = Path("uploads").resolve()
    TEMPLATES_DIR = Path("templates").resolve()

# Безопасное создание папок
try:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass

MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

# Автосоздание шаблонов при отсутствии
for t_name in ["sick", "vacation", "resignation", "other"]:
    t_file = TEMPLATES_DIR / f"{t_name}.pdf"
    if not t_file.exists():
        try:
            t_file.write_text(
                f"ОБРАЗЕЦ ЗАЯВЛЕНИЯ: {t_name.upper()}\n\n"
                f"Я, ___________________________________, прошу предоставить мне {t_name.upper()} "
                f"с «___» __________ 202__ г.\n\nПодпись: _______________  Дата: ___________",
                encoding="utf-8"
            )
        except OSError:
            pass

async def validate_file(file: UploadFile, max_size: int = MAX_FILE_SIZE):
    """Валидация размера и расширения/MIME-типа загружаемых файлов."""
    content = await file.read(max_size + 1)
    if len(content) > max_size:
        raise HTTPException(
            status_code=400,
            detail=f"Размер файла превышает максимально допустимый лимит {max_size / (1024 * 1024)} МБ."
        )
    await file.seek(0)
    header_chunk = content[:2048]
    mime_type = None
    if magic:
        try:
            mime_type = magic.from_buffer(header_chunk, mime=True)
        except Exception:
            pass
            
    if not mime_type:
        mime_type = file.content_type or "application/octet-stream"
        
    allowed_mimes = ["image/jpeg", "image/png", "application/pdf", "image/webp"]
    if mime_type not in allowed_mimes:
        raise HTTPException(
            status_code=400,
            detail=f"Неподдерживаемый тип файла: {mime_type}. Допускаются только форматы JPEG, PNG, WEBP и PDF."
        )

# --- БЕЗОПАСНОСТЬ И JWT ---
SECRET_KEY = os.getenv("SECRET_KEY", "super-secret-key-change-me")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 1440  # 24 часа

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")
ADMIN_TOKEN_EXPIRE = int(os.getenv("ADMIN_TOKEN_EXPIRE_MINUTES", "720"))

# --- БАЗА ДАННЫХ ---
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./app.db")

# Заменяем старый префикс Render на явный драйвер psycopg v3
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://") and "+psycopg" not in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

is_external_pg = "postgresql" in DATABASE_URL and any(
    host in DATABASE_URL for host in [".render.com", "oregon-postgres", "supabase.co", "supabase.com", "pooler.supabase.com"]
)

CONNECT_ARGS = {}
if is_external_pg:
    DATABASE_URL = re.sub(r"[?&]sslmode=[^&]+", "", DATABASE_URL)
    DATABASE_URL = re.sub(r"[?&]ssl=[^&]+", "", DATABASE_URL)
    separator = "&" if "?" in DATABASE_URL else "?"
    DATABASE_URL += f"{separator}sslmode=require"
    CONNECT_ARGS = {
        "sslmode": "require",
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5
    }

# --- ИНТЕГРАЦИИ И ВНЕШНИЕ СЕРВИСЫ ---
INTERNAL_BOT_KEY = os.getenv("INTERNAL_BOT_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_CLIENT_SECRET") or ""
TELEGRAM_CLIENT_ID = os.getenv("TELEGRAM_CLIENT_ID", "")
TELEGRAM_CLIENT_ID_ANDROID = os.getenv("TELEGRAM_CLIENT_ID_ANDROID", "")
TELEGRAM_STORAGE_CHAT_ID = os.getenv("TELEGRAM_STORAGE_CHAT_ID", "")
TELEGRAM_CLIENT_SECRET = os.getenv("TELEGRAM_CLIENT_SECRET")

YANDEX_CLIENT_ID = os.getenv("YANDEX_CLIENT_ID", "")
YANDEX_CLIENT_SECRET = os.getenv("YANDEX_CLIENT_SECRET", "")
YANDEX_CLIENT_ID_ANDROID = os.getenv("YANDEX_CLIENT_ID_ANDROID", "")
YANDEX_CLIENT_SECRET_ANDROID = os.getenv("YANDEX_CLIENT_SECRET_ANDROID", "")

VK_CLIENT_ID = os.getenv("VK_CLIENT_ID", "")
VK_CLIENT_SECRET = os.getenv("VK_CLIENT_SECRET", "")
VK_CLIENT_ID_ANDROID = os.getenv("VK_CLIENT_ID_ANDROID", "")
VK_CLIENT_SECRET_ANDROID = os.getenv("VK_CLIENT_SECRET_ANDROID", "")

VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "BO6BG1DtfQDuk-KES4K4QoJUZZY6Lgw9M2yx_g1j57x2nh7gCM9d3K-k2apvB9wSKC05RHI7CkgkVP8CniUnTP0")
VAPID_CLAIMS = {"sub": os.getenv("VAPID_ADMIN_EMAIL", "mailto:nikolaikuzm0@gmail.com")}

SITE_URL = os.getenv("SITE_URL", "https://mrnikel.ru")

SHIFT_KEYS = ("pkg_mailka", "pkg_medium", "pkg_large", "tape", "re_16_25", "re_25_40", "re_30_40", "re_50_60", "re_70_80")
ALLOWED_USER_ROLES = {"user", "employee", "manager", "owner"}
REPORT_NAMES = {"returns": "Скриншот возвратов", "audit": "Аудит", "inventory": "Инвентаризация", "utilities": "Показания ЖКХ"}

YC_WB_FUNCTION_URL = os.getenv("YC_WB_FUNCTION_URL", "")
YC_WB_FUNCTION_KEY = os.getenv("YC_WB_FUNCTION_KEY", "")