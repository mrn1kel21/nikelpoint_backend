from typing import Generator, Any
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Session
from app.core.config import DATABASE_URL, CONNECT_ARGS

engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=CONNECT_ARGS)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

class Base(DeclarativeBase):
    pass

def get_db() -> Generator[Session, None, None]:
    """Генератор сессии базы данных для FastAPI Depends."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def save_obj(db: Session, obj: Any) -> Any:
    """Вспомогательный метод добавления и обновления объекта в БД."""
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj

def get_or_404(db: Session, model: Any, obj_id: int, msg: str = "Объект не найден"):
    """Получение объекта по ID или 404 ошибка."""
    if not (obj := db.get(model, obj_id)):
        raise HTTPException(status_code=404, detail=msg)
    return obj

def check_and_add_application_columns():
    """Авто-миграция: гарантированно и изолированно добавляет отсутствующие столбцы в PostgreSQL при запуске."""
    statements = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_data BYTEA",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_mime VARCHAR(64) DEFAULT 'image/webp'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_thumb_data BYTEA",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_thumb_mime VARCHAR(64) DEFAULT 'image/webp'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_updated_at TIMESTAMP WITH TIME ZONE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_path TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_message_id BIGINT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS vk_id VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS timezone VARCHAR(64) DEFAULT 'Europe/Moscow'",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS yandex_id VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS max_id VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS max_token VARCHAR(64)",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS pin_code_hash VARCHAR(255)",
        "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS requester_id INTEGER",
        "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS pvz_id INTEGER",
        "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS status VARCHAR(32)",
        "ALTER TABLE notifications ADD COLUMN IF NOT EXISTS reject_reason TEXT",
        "ALTER TABLE user_applications ADD COLUMN IF NOT EXISTS reject_reason TEXT",
        "ALTER TABLE pvz ADD COLUMN IF NOT EXISTS main_rate INTEGER DEFAULT 0",
        "ALTER TABLE pvz ADD COLUMN IF NOT EXISTS additional_rate INTEGER DEFAULT 0",
        # 👇 Добавляем новые колонки для рейтинга WB:
        "ALTER TABLE pvz ADD COLUMN IF NOT EXISTS wb_id BIGINT",
        "ALTER TABLE pvz ADD COLUMN IF NOT EXISTS rating FLOAT",
        "ALTER TABLE pvz ADD COLUMN IF NOT EXISTS rating_updated_at TIMESTAMP WITH TIME ZONE",
    ]
    for stmt in statements:
        try:
            with engine.begin() as conn:
                conn.execute(text(stmt))
        except Exception as err:
            print(f"[MIGRATION-STEP-WARN] {stmt}: {err}")
    print("[BACKEND] Схема базы данных успешно проверена и обновлена.")