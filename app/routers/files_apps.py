import mimetypes
import re
from typing import Literal
import httpx
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form, BackgroundTasks
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import TEMPLATES_DIR, UPLOAD_DIR, TELEGRAM_BOT_TOKEN, REPORT_NAMES, validate_file
from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.common import UserApplication, StoredFile
from app.models.shift import Shift
from app.models.pvz import PVZ
from app.models.user import User
from app.schemas.common import StoredFileOut, ResolveAppRequest
from app.services.telegram import upload_to_telegram, upload_files_to_telegram
from app.services.push import add_notification

router = APIRouter(tags=["Files & Applications"])

def _save_file_db(
    db: Session, tg_id: str, file: UploadFile, user_id: int, 
    cat: str = None, pvz_id: int = None, shift_id: int = None
) -> StoredFile:
    return save_obj(db, StoredFile(
        telegram_file_id=tg_id, original_name=file.filename, 
        content_type=file.content_type, uploaded_by=user_id, 
        file_category=cat, pvz_id=pvz_id, shift_id=shift_id, report_type=cat
    ))

# --- ЗАГРУЗКА И РАЗДАЧА ФАЙЛОВ ---

@router.post("/upload")
async def upload_generic_file(
    file: UploadFile = File(...), 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    await validate_file(file)
    tg_id = await upload_to_telegram(file)
    f = _save_file_db(db, tg_id, file, u.id, "generic")
    return {"id": f.id, "telegram_file_id": tg_id, "url": f"/files/{tg_id}"}

@router.post("/returns/{shift_id}")
async def upload_returns_photo(
    shift_id: int, 
    files: list[UploadFile] = File(...), 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    s = get_or_404(db, Shift, shift_id)
    if s.user_id != u.id or s.status == "closed":
        raise HTTPException(403, "Чужая смена")
    
    for file in files:
        await validate_file(file)
        
    ids = await upload_files_to_telegram(files, f"📸 Возвраты\n👤 {u.full_name or u.login}\n🆔 {s.id}")
    return {
        "success": True, 
        "stored_file_ids": [_save_file_db(db, tg_id, f, u.id, "returns", s.pvz_id, s.id).id for tg_id, f in zip(ids, files)]
    }

@router.post("/reports/{pvz_id}/{report_type}")
async def upload_report(
    pvz_id: int, 
    report_type: str, 
    files: list[UploadFile] = File(...), 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    for file in files:
        await validate_file(file)

    active = db.scalar(select(Shift).where(Shift.user_id == u.id, Shift.pvz_id == pvz_id, Shift.status == "active"))
    ids = await upload_files_to_telegram(files, f"📄 {REPORT_NAMES.get(report_type, 'Документ')}\n👤 {u.full_name or u.login}")
    return {
        "success": True, 
        "stored_file_ids": [_save_file_db(db, tg_id, f, u.id, report_type, pvz_id, getattr(active, 'id', None)).id for tg_id, f in zip(ids, files)]
    }

@router.get("/files/{file_id:path}")
async def serve_file(file_id: str):
    """Публичный эндпоинт для раздачи аватарок, фото смен и документов в браузере с локальным кэшированием."""
    # 1. Проверяем локальный файл
    safe_name = re.sub(r"[^a-zA-Z0-9_\-.]", "_", file_id)
    local_cached = UPLOAD_DIR / safe_name
    if local_cached.is_file():
        media_type = mimetypes.guess_type(str(local_cached))[0] or "image/webp"
        return FileResponse(
            local_cached,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=31536000, immutable"}
        )

    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(500, "Telegram Bot Token не настроен")

    # 2. Скачиваем файл из Telegram и кэшируем
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            res = await client.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile",
                params={"file_id": file_id}
            )
            if not res.is_success:
                raise HTTPException(404, "Файл не найден в Telegram")

            data = res.json()
            if not data.get("ok") or "result" not in data or "file_path" not in data["result"]:
                raise HTTPException(404, "Файл не найден или устарел в Telegram")

            tg_file_path = data["result"]["file_path"]
            download_url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{tg_file_path}"

            file_res = await client.get(download_url)
            if not file_res.is_success:
                raise HTTPException(404, "Не удалось скачать файл из Telegram")

            file_bytes = file_res.content

            # Сохраняем в кэш
            try:
                local_cached.write_bytes(file_bytes)
            except Exception as e:
                print(f"[CACHE-FILE-ERROR] {e}")

            media_type = mimetypes.guess_type(tg_file_path)[0] or "image/webp"
            return Response(
                content=file_bytes,
                media_type=media_type,
                headers={"Cache-Control": "public, max-age=31536000, immutable"}
            )
    except HTTPException:
        raise
    except Exception as e:
        print(f"[SERVE-FILE-ERROR] {e}")
        raise HTTPException(502, f"Ошибка загрузки файла: {e}")

@router.get("/stored-files", response_model=list[StoredFileOut])
def get_stored_files(
    sort_by: Literal["id", "original_name", "content_type", "created_at", "file_category"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    col = getattr(StoredFile, sort_by, StoredFile.created_at)
    stmt = select(StoredFile).order_by(col.desc() if order == "desc" else col.asc())
    return db.scalars(stmt).all()

@router.delete("/stored-files/{file_id}")
def delete_stored_file(file_id: int, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    f = get_or_404(db, StoredFile, file_id)
    if f.uploaded_by != u.id and u.role not in {"manager", "owner", "admin"}:
        raise HTTPException(403, "Доступ запрещен")
    db.delete(f)
    db.commit()
    return {"status": "success"}

# --- ШАБЛОНЫ И ЗАЯВЛЕНИЯ ---

@router.get("/auth/templates/{doc_type}")
def download_template(doc_type: str):
    """Публичный эндпоинт скачивания бланков заявлений."""
    if doc_type not in {"sick", "vacation", "resignation", "other"}:
        raise HTTPException(400, "Неверный тип шаблона")
    file_path = TEMPLATES_DIR / f"{doc_type}.pdf"
    if not file_path.exists():
        raise HTTPException(404, "Файл шаблона не найден")
    
    download_names = {
        "sick": "Больничный.pdf",
        "vacation": "Отпуск.pdf",
        "resignation": "Увольнение.pdf",
        "other": "Другое заявление.pdf"
    }
    return FileResponse(file_path, media_type="application/pdf", filename=download_names.get(doc_type, "shablon.pdf"))

@router.get("/applications")
def get_applications(
    scope: Literal["my", "managed", "all"] = "my",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    stmt = select(UserApplication)
    if scope == "my":
        stmt = stmt.where(UserApplication.user_id == u.id)
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")
        if u.role == "manager":
            pvz_ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids = set(db.scalars(select(User.id).where(User.assigned_pvz_ids.overlap(list(pvz_ids)))).all()) if pvz_ids else set()
            uids.add(u.id)
            stmt = stmt.where(UserApplication.user_id.in_(list(uids)))
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(403, "Доступ запрещен")

    return db.scalars(stmt.order_by(UserApplication.created_at.desc())).all()

@router.post("/applications", status_code=201)
async def create_application(
    bg_tasks: BackgroundTasks, 
    type: str = Form(...), 
    file: UploadFile = File(...), 
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    await validate_file(file)
    tg_id = await upload_to_telegram(file)
    app_obj = UserApplication(
        user_id=u.id, user_full_name=u.full_name or u.login, 
        type=type, text=f"Прикреплен документ: {file.filename}", 
        telegram_file_id=tg_id, original_name=file.filename, 
        status="pending", is_signed=True
    )
    db.add(app_obj)
    db.commit()
    db.refresh(app_obj)

    add_notification(db, bg_tasks, u.id, "Заявление отправлено на проверку", f"Заявление по типу «{type}» успешно получено.", "success")
    return {"success": True, "application_id": app_obj.id}

@router.post("/applications/{app_id}/resolve")
def resolve_application(
    app_id: int, 
    data: ResolveAppRequest, 
    bg_tasks: BackgroundTasks, 
    u: User = Depends(get_manager_user), 
    db: Session = Depends(get_db)
):
    app_obj = get_or_404(db, UserApplication, app_id)
    if data.status not in {"approved", "rejected"}:
        raise HTTPException(400, "Неверный статус")
    
    app_obj.status = data.status
    is_appr = data.status == "approved"
    reason_text = f" Причина: {data.reason}" if data.reason else ""
    add_notification(db, bg_tasks, app_obj.user_id, "Заявление одобрено" if is_appr else "Заявление отклонено", f"Ваше заявление «{app_obj.type}» было {'одобрено' if is_appr else 'отклонено'}.{reason_text}".strip(), "success" if is_appr else "error")
    db.commit()
    return {"status": "success"}