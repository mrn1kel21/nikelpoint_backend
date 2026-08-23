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
    """Авто-миграция: добавляет отсутствующие столбцы в таблицы при запуске."""
    try:
        inspector = inspect(engine)
        
        # 1. Таблица users
        if "users" in inspector.get_table_names():
            columns_users = [col["name"] for col in inspector.get_columns("users")]
            if columns_users:
                if "vk_id" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN vk_id VARCHAR(64) UNIQUE"))
                if "timezone" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN timezone VARCHAR(64) DEFAULT 'Europe/Moscow'"))
                if "avatar_path" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN avatar_path TEXT"))
                if "avatar_message_id" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN avatar_message_id INTEGER"))
                if "yandex_id" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN yandex_id VARCHAR(64) UNIQUE"))
                if "max_id" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN max_id VARCHAR(64) UNIQUE"))
                if "max_token" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN max_token VARCHAR(64)"))
                if "pin_code_hash" not in columns_users:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN pin_code_hash VARCHAR(255)"))

        # 2. Таблица notifications
        if "notifications" in inspector.get_table_names():
            columns_notifications = [col["name"] for col in inspector.get_columns("notifications")]
            if columns_notifications:
                if "requester_id" not in columns_notifications:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE notifications ADD COLUMN requester_id INTEGER"))
                if "pvz_id" not in columns_notifications:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE notifications ADD COLUMN pvz_id INTEGER"))
                if "status" not in columns_notifications:
                    with engine.begin() as conn:
                        conn.execute(text("ALTER TABLE notifications ADD COLUMN status VARCHAR(32)"))

    except Exception as e:
        print(f"[MIGRATION-ERROR] Ошибка при проверке схемы базы данных: {e}")