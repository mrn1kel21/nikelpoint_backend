# ================================================================================
# FILE: app/routers/files_apps.py
# ================================================================================

import mimetypes
import re
from typing import Literal
import httpx
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form, BackgroundTasks, Query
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
from app.services.websocket import broadcast_data_update

router = APIRouter(tags=["Files & Applications"])


def _save_file_db(
    db: Session,
    tg_id: str,
    file: UploadFile,
    user_id: int,
    cat: str = None,
    pvz_id: int = None,
    shift_id: int = None
) -> StoredFile:
    return save_obj(db, StoredFile(
        telegram_file_id=tg_id,
        original_name=file.filename,
        content_type=file.content_type,
        uploaded_by=user_id,
        file_category=cat,
        pvz_id=pvz_id,
        shift_id=shift_id,
        report_type=cat
    ))


# --- ЗАГРУЗКА И ОТДАЧА ФАЙЛОВ ---

@router.post("/upload")
async def upload_generic_file(
    file: UploadFile = File(...),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Универсальная загрузка единичного файла."""
    await validate_file(file)
    tg_id = await upload_to_telegram(file)
    f = _save_file_db(db, tg_id, file, u.id, "generic")
    broadcast_data_update("data_updated")
    return {"id": f.id, "telegram_file_id": tg_id, "url": f"/files/{tg_id}"}


@router.post("/returns/{shift_id}")
async def upload_returns_photo(
    shift_id: int,
    files: list[UploadFile] = File(...),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Загрузка скриншотов возвратов для активной смены."""
    s = get_or_404(db, Shift, shift_id, "Смена не найдена")
    if s.user_id != u.id or s.status == "closed":
        raise HTTPException(status_code=403, detail="Загрузка возвратов доступна только для своей открытой смены")

    for file in files:
        await validate_file(file)

    ids = await upload_files_to_telegram(files, f"📸 Возвраты\n👤 {u.full_name or u.login}\n🆔 Смена #{s.id}")
    saved_ids = [
        _save_file_db(db, tg_id, f, u.id, "returns", s.pvz_id, s.id).id
        for tg_id, f in zip(ids, files)
    ]
    broadcast_data_update("data_updated")
    return {"success": True, "stored_file_ids": saved_ids}


@router.post("/reports/{pvz_id}/{report_type}")
async def upload_report(
    pvz_id: int,
    report_type: str,
    files: list[UploadFile] = File(...),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Загрузка отчетов аудита, инвентаризации, показаний ЖКХ."""
    for file in files:
        await validate_file(file)

    active = db.scalar(
        select(Shift).where(Shift.user_id == u.id, Shift.pvz_id == pvz_id, Shift.status == "active")
    )
    shift_id = getattr(active, "id", None)

    ids = await upload_files_to_telegram(
        files,
        f"📄 {REPORT_NAMES.get(report_type, 'Документ')}\n👤 {u.full_name or u.login}"
    )

    saved_ids = [
        _save_file_db(db, tg_id, f, u.id, report_type, pvz_id, shift_id).id
        for tg_id, f in zip(ids, files)
    ]

    broadcast_data_update("data_updated")
    return {"success": True, "stored_file_ids": saved_ids}


@router.get("/files/{file_id:path}")
async def serve_file(file_id: str):
    """Отдача аватарок, фото смен и документов с локальным дисковым кэшированием."""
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
        raise HTTPException(status_code=500, detail="Telegram Bot Token не настроен на сервере")

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            res = await client.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile",
                params={"file_id": file_id}
            )
            if not res.is_success:
                raise HTTPException(status_code=404, detail="Файл не найден в Telegram-хранилище")

            data = res.json()
            if not data.get("ok") or "result" not in data or "file_path" not in data["result"]:
                raise HTTPException(status_code=404, detail="Файл не найден или устарел в Telegram")

            tg_file_path = data["result"]["file_path"]
            download_url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{tg_file_path}"

            file_res = await client.get(download_url)
            if not file_res.is_success:
                raise HTTPException(status_code=404, detail="Не удалось скачать файл из Telegram")

            file_bytes = file_res.content

            try:
                UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                local_cached.write_bytes(file_bytes)
            except Exception as e:
                print(f"[CACHE-FILE-ERROR] {e}")

            media_type = mimetypes.guess_type(tg_file_path)[0] or "application/octet-stream"
            return Response(
                content=file_bytes,
                media_type=media_type,
                headers={"Cache-Control": "public, max-age=31536000, immutable"}
            )
    except HTTPException:
        raise
    except Exception as e:
        print(f"[SERVE-FILE-ERROR] {e}")
        raise HTTPException(status_code=502, detail=f"Ошибка загрузки файла: {e}")


@router.get("/stored-files", response_model=list[StoredFileOut])
def get_stored_files(
    sort_by: Literal["id", "original_name", "content_type", "created_at", "file_category"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    pvz_id: int | None = Query(None),
    report_type: str | None = Query(None),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Получение файлов отчетов с разграничением прав по ПВЗ."""
    stmt = select(StoredFile)

    # Разграничение видимости по ролям
    if u.role not in ("owner", "admin"):
        if u.role == "manager":
            managed_pvz_ids = db.scalars(
                select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)
            ).all()
            stmt = stmt.where(
                (StoredFile.pvz_id.in_(managed_pvz_ids)) | (StoredFile.uploaded_by == u.id)
            )
        else:
            allowed_pvz_ids = set(u.assigned_pvz_ids or [])
            if u.selected_pvz_id:
                allowed_pvz_ids.add(u.selected_pvz_id)
            stmt = stmt.where(
                (StoredFile.pvz_id.in_(list(allowed_pvz_ids))) | (StoredFile.uploaded_by == u.id)
            )

    if pvz_id:
        stmt = stmt.where(StoredFile.pvz_id == pvz_id)
    if report_type and report_type != "all":
        stmt = stmt.where(
            (StoredFile.report_type == report_type) | (StoredFile.file_category == report_type)
        )

    col = getattr(StoredFile, sort_by, StoredFile.created_at)
    stmt = stmt.order_by(col.desc() if order == "desc" else col.asc())
    return db.scalars(stmt).all()


@router.delete("/stored-files/{file_id}")
def delete_stored_file(
    file_id: int,
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Удаление файла из базы данных и дискового кэша."""
    f = get_or_404(db, StoredFile, file_id, "Файл не найден")
    if f.uploaded_by != u.id and u.role not in {"manager", "owner", "admin"}:
        raise HTTPException(status_code=403, detail="Доступ запрещен")

    # Удаляем закешированный файл с диска
    if f.telegram_file_id:
        safe_name = re.sub(r"[^a-zA-Z0-9_\-.]", "_", f.telegram_file_id)
        local_cached = UPLOAD_DIR / safe_name
        if local_cached.exists():
            try:
                local_cached.unlink()
            except Exception:
                pass

    db.delete(f)
    db.commit()
    broadcast_data_update("data_updated")
    return {"status": "success"}


# --- ЗАЯВЛЕНИЯ И ШАБЛОНЫ ---

@router.get("/auth/templates/{doc_type}")
def download_template(doc_type: str):
    """Скачивание бланка-образца заявления."""
    if doc_type not in {"sick", "vacation", "resignation", "other"}:
        raise HTTPException(status_code=400, detail="Неверный тип шаблона")
    file_path = TEMPLATES_DIR / f"{doc_type}.pdf"
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Файл шаблона не найден")

    download_names = {
        "sick": "Больничный.pdf",
        "vacation": "Отпуск.pdf",
        "resignation": "Увольнение.pdf",
        "other": "Другое заявление.pdf"
    }
    return FileResponse(
        file_path,
        media_type="application/pdf",
        filename=download_names.get(doc_type, "shablon.pdf")
    )


@router.get("/applications")
def get_applications(
    scope: Literal["my", "managed", "all"] = "my",
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Получение списка поданных заявлений с учетом области видимости."""
    stmt = select(UserApplication)
    if scope == "my":
        stmt = stmt.where(UserApplication.user_id == u.id)
    elif scope == "managed":
        if u.role not in ("manager", "owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ запрещен")
        if u.role == "manager":
            pvz_ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
            uids = set(db.scalars(select(User.id).where(User.assigned_pvz_ids.overlap(list(pvz_ids)))).all()) if pvz_ids else set()
            uids.add(u.id)
            stmt = stmt.where(UserApplication.user_id.in_(list(uids)))
    elif scope == "all":
        if u.role not in ("owner", "admin"):
            raise HTTPException(status_code=403, detail="Доступ запрещен")

    return db.scalars(stmt.order_by(UserApplication.created_at.desc())).all()


@router.post("/applications", status_code=201)
async def create_application(
    bg_tasks: BackgroundTasks,
    type: str = Form(...),
    file: UploadFile = File(...),
    u: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Подача сотрудником заявления с уведомлением руководства."""
    await validate_file(file)
    tg_id = await upload_to_telegram(file)

    app_obj = UserApplication(
        user_id=u.id,
        user_full_name=u.full_name or u.login,
        type=type,
        text=f"Прикреплен документ: {file.filename}",
        telegram_file_id=tg_id,
        original_name=file.filename,
        status="pending",
        is_signed=True
    )
    db.add(app_obj)
    db.commit()
    db.refresh(app_obj)

    # 1. Уведомление сотруднику
    add_notification(
        db, bg_tasks, u.id,
        "Заявление отправлено на проверку",
        f"Ваше заявление по типу «{type}» успешно получено.",
        "success"
    )

    # 2. Уведомление руководителю(ям) ПВЗ сотрудника или администраторам
    manager_ids = set()
    if u.assigned_pvz_ids:
        pvz_managers = db.scalars(
            select(PVZ.manager_user_id).where(
                PVZ.id.in_(u.assigned_pvz_ids),
                PVZ.manager_user_id.isnot(None)
            )
        ).all()
        manager_ids.update([m for m in pvz_managers if m and m != u.id])

    if not manager_ids:
        admin_ids = db.scalars(
            select(User.id).where(User.role.in_(["admin", "owner"]), User.id != u.id)
        ).all()
        manager_ids.update(admin_ids)

    for mgr_id in manager_ids:
        add_notification(
            db, bg_tasks, mgr_id,
            "Новое заявление от сотрудника",
            f"Сотрудник {u.full_name or u.login} подал заявление «{type}».",
            "application_request"
        )

    broadcast_data_update("application_updated")
    return {"success": True, "application_id": app_obj.id}


@router.post("/applications/{app_id}/resolve")
def resolve_application(
    app_id: int,
    data: ResolveAppRequest,
    bg_tasks: BackgroundTasks,
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    """Одобрение или отклонение заявления руководителем."""
    app_obj = get_or_404(db, UserApplication, app_id, "Заявление не найдено")
    if data.status not in {"approved", "rejected"}:
        raise HTTPException(status_code=400, detail="Некорректный статус решения")

    # Проверка прав: менеджер может одобрять только заявления своих сотрудников
    if u.role == "manager" and app_obj.user_id != u.id:
        managed_pvz_ids = db.scalars(
            select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)
        ).all()
        applicant = db.get(User, app_obj.user_id)
        applicant_pvz_ids = set(applicant.assigned_pvz_ids or []) if applicant else set()
        if not applicant_pvz_ids.intersection(set(managed_pvz_ids)):
            raise HTTPException(status_code=403, detail="Вы можете рассматривать заявления только сотрудников своих ПВЗ")

    app_obj.status = data.status
    clean_reason = data.reason.strip() if data.reason else None

    # Сохраняем причину отказа в заявлении
    if data.status == "rejected":
        app_obj.reject_reason = clean_reason
    else:
        app_obj.reject_reason = None

    is_appr = data.status == "approved"
    reason_text = f" Причина: {clean_reason}" if clean_reason else ""

    add_notification(
        db, bg_tasks, app_obj.user_id,
        "Заявление одобрено" if is_appr else "Заявление отклонено",
        f"Ваше заявление «{app_obj.type}» было {'одобрено' if is_appr else 'отклонено'}.{reason_text}".strip(),
        "success" if is_appr else "error",
        status=data.status,
        reject_reason=clean_reason if not is_appr else None
    )

    db.commit()
    broadcast_data_update("application_updated")
    return {"status": "success"}