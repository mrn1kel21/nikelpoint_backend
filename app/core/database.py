from typing import Generator, Any
from fastapi import HTTPException
from sqlalchemy import create_engine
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