import io
import os
import re
import traceback
from typing import Literal, List
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, BackgroundTasks, Response, Query, Request
from sqlalchemy import select, text
from sqlalchemy.orm import Session

try:
    from PIL import Image as PILImage, ImageOps
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user, get_current_admin, now_utc
from app.models.user import User
from app.models.shift import Shift
from app.models.pvz import PVZ
from app.models.common import SeasonalPrize
from app.schemas.user import (
    UserOut, UpdateProfileRequest, UpdateUserRoleRequest, UpdateUserStatusRequest, SeasonalPrizeOut,
    UpdateLiteModeRequest, UpdateMenuPreferenceRequest, UpdateTimezoneRequest
)
from app.schemas.pvz import UpdateSelectedPvz, AssignEmployeeRequest
from app.services.telegram import upload_avatar_to_telegram, delete_telegram_message, file_url
from app.services.push import add_notification
from app.services.ip_timezone import get_timezone_from_ip
from app.core.config import validate_file, UPLOAD_DIR

router = APIRouter(tags=["Users"])


def create_avatar_thumbnail(image_bytes: bytes, max_size=(250, 250), quality=75) -> tuple[bytes, str]:
    """Создает оптимизированную миниатюру WebP из исходного изображения."""
    if not HAS_PIL:
        return image_bytes, "image/webp"
    try:
        with PILImage.open(io.BytesIO(image_bytes)) as img:
            img = ImageOps.exif_transpose(img) # Корректируем поворот камеры смартфона
            img.thumbnail(max_size, PILImage.Resampling.LANCZOS)
            
            # Конвертируем в RGB если нужно
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                out_format = "WEBP"
                mime = "image/webp"
            else:
                img = img.convert("RGB")
                out_format = "WEBP"
                mime = "image/webp"

            buffer = io.BytesIO()
            img.save(buffer, format=out_format, quality=quality, optimize=True)
            return buffer.getvalue(), mime
    except Exception as e:
        print(f"[THUMBNAIL-ERROR] {e}")
        return image_bytes, "image/webp"


def fetch_users_with_stats(db: Session, users: List[User]) -> List[UserOut]:
    if not users:
        return []
    user_ids = [u.id for u in users]
    
    main_counts = dict(db.execute(
        select(Shift.user_id, text("count(*)")).where(
            Shift.user_id.in_(user_ids), Shift.shift_role == "main_employee", Shift.status.in_(["closed", "forced_closed", "auto_closed"])
        ).group_by(Shift.user_id)
    ).all())
    
    add_counts = dict(db.execute(
        select(Shift.user_id, text("count(*)")).where(
            Shift.user_id.in_(user_ids), Shift.shift_role == "additional_employee", Shift.status.in_(["closed", "forced_closed", "auto_closed"])
        ).group_by(Shift.user_id)
    ).all())
    
    active_shift_user_ids = set(db.scalars(select(Shift.user_id).where(Shift.user_id.in_(user_ids), Shift.status == "active")).all())

    prizes = db.scalars(
        select(SeasonalPrize).where(
            SeasonalPrize.user_id.in_(user_ids)
        ).order_by(SeasonalPrize.created_at.desc())
    ).all()
    
    prizes_map = {}
    for p in prizes:
        p_out = SeasonalPrizeOut(
            id=p.id, 
            season=p.season or "Премия", 
            rank=p.rank or 0, 
            amount=p.amount or 0, 
            congratulations=p.congratulations or "", 
            created_at=p.created_at
        )
        prizes_map.setdefault(p.user_id, []).append(p_out)
    
    backend_base = os.getenv("BACKEND_URL", "https://api.mrnikel.ru").rstrip("/")
    out_list = []

    for u in users:
        dump = {
            c.name: getattr(u, c.name, None) 
            for c in User.__table__.columns 
            if c.name not in ("avatar_data", "avatar_thumb_data")
        }
        
        raw_assigned = u.assigned_pvz_ids
        clean_assigned = list(raw_assigned) if raw_assigned else []

        # Формируем ссылки: avatar_url (миниатюра) и avatar_full_url (исходник)
        avatar_url_val = None
        avatar_full_url_val = None

        if u.avatar_updated_at is not None:
            v_param = int(u.avatar_updated_at.timestamp())
            avatar_url_val = f"{backend_base}/users/{u.id}/avatar?size=thumb&v={v_param}"
            avatar_full_url_val = f"{backend_base}/users/{u.id}/avatar?size=full&v={v_param}"
        elif u.avatar_path:
            avatar_url_val = file_url(u.avatar_path)
            avatar_full_url_val = file_url(u.avatar_path)

        dump.update({
            "id": u.id if u.id is not None else -1,
            "login": u.login or "user",
            "email": u.email or "user@domain.local",
            "role": u.role or "user",
            "is_active": bool(u.is_active if u.is_active is not None else True),
            "lite_mode": bool(u.lite_mode or False),
            "use_bottom_menu": bool(u.use_bottom_menu if u.use_bottom_menu is not None else True),
            "is_email_verified": bool(u.is_email_verified or False),
            "passport_url": file_url(u.passport_path),
            "registration_url": file_url(u.registration_path),
            "inn_url": file_url(u.inn_path),
            "snils_url": file_url(u.snils_path),
            "avatar_url": avatar_url_val,
            "avatar_full_url": avatar_full_url_val,
            "avatar_path": u.avatar_path,
            "main_shifts_count": main_counts.get(u.id, 0),
            "additional_shifts_count": add_counts.get(u.id, 0),
            "has_active_shift": u.id in active_shift_user_ids,
            "has_pin_code": bool(u.pin_code_hash),
            "seasonal_prizes": prizes_map.get(u.id, []),
            "assigned_pvz_ids": clean_assigned
        })
        out_list.append(UserOut(**dump))
    return out_list


@router.get("/users/{user_id}/avatar")
def get_user_avatar(
    user_id: int,
    size: Literal["thumb", "full"] = "thumb",
    db: Session = Depends(get_db)
):
    """
    Быстрая отдача аватара из базы данных.
    ?size=thumb — легковесная сжатая миниатюра.
    ?size=full  — оригинальное изображение без потери качества.
    """
    user = db.get(User, user_id)
    if not user or (not user.avatar_data and not getattr(user, "avatar_thumb_data", None)):
        raise HTTPException(status_code=404, detail="Аватар не найден")

    if size == "full":
        data = user.avatar_data or user.avatar_thumb_data
        media_type = user.avatar_mime or "image/jpeg"
    else:
        data = getattr(user, "avatar_thumb_data", None) or user.avatar_data
        media_type = getattr(user, "avatar_thumb_mime", None) or user.avatar_mime or "image/webp"

    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=86400, stale-while-revalidate=3600",
        }
    )


@router.post("/auth/avatar", response_model=UserOut)
async def upload_avatar(
    file: UploadFile = File(...),  # 👈 Бэкенд ждёт поле с именем "file"!
    u: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    """Загрузка аватара с сохранением оригинала и генерацией миниатюры."""
    try:
        await validate_file(file)
        
        # 1. Считываем байты оригинала
        await file.seek(0)
        file_bytes = await file.read()
        mime_type = file.content_type or "image/jpeg"

        # 2. Генерируем сжатую миниатюру 250x250
        thumb_bytes, thumb_mime = create_avatar_thumbnail(file_bytes, max_size=(250, 250), quality=75)

        # 3. Резервный бэкап в Telegram
        tg_file_id = None
        tg_msg_id = None
        try:
            await file.seek(0)
            caption = f"👤 Аватар пользователя\n🆔 ID: {u.id}\n📋 ФИО: {u.full_name or u.login}"
            tg_file_id, tg_msg_id = await upload_avatar_to_telegram(file, caption)
        except Exception as tg_err:
            print(f"[TG-AVATAR-BACKUP-WARN] Не удалось отправить аватар в Telegram: {tg_err}")

        # 4. Сохраняем и оригинал, и миниатюру в БД
        if u.id != -1:
            db_user = db.get(User, u.id)
            if db_user:
                if db_user.avatar_message_id:
                    try:
                        await delete_telegram_message(db_user.avatar_message_id)
                    except Exception:
                        pass

                db_user.avatar_data = file_bytes               # Исходник высокого качества
                db_user.avatar_mime = mime_type
                db_user.avatar_thumb_data = thumb_bytes         # Легкая миниатюра
                db_user.avatar_thumb_mime = thumb_mime
                db_user.avatar_updated_at = now_utc()
                db_user.avatar_path = tg_file_id
                db_user.avatar_message_id = int(tg_msg_id) if tg_msg_id else None

                db.commit()
                db.refresh(db_user)
                u = db_user
        else:
            u.avatar_data = file_bytes
            u.avatar_mime = mime_type
            u.avatar_thumb_data = thumb_bytes
            u.avatar_thumb_mime = thumb_mime
            u.avatar_updated_at = now_utc()
            u.avatar_path = tg_file_id
            u.avatar_message_id = int(tg_msg_id) if tg_msg_id else None

        return fetch_users_with_stats(db, [u])[0]
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка сохранения аватара: {str(e)}")


@router.delete("/auth/avatar", response_model=UserOut)
async def delete_avatar(u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        if u.avatar_message_id:
            try:
                await delete_telegram_message(u.avatar_message_id)
            except Exception:
                pass
                
        if u.avatar_path:
            safe_name = re.sub(r"[^a-zA-Z0-9_\-.]", "_", u.avatar_path)
            cached_file = UPLOAD_DIR / safe_name
            if cached_file.exists():
                try:
                    cached_file.unlink()
                except Exception:
                    pass
                    
        # Полная очистка аватарки в БД
        if u.id != -1:
            db_user = db.get(User, u.id)
            if db_user:
                db_user.avatar_data = None
                db_user.avatar_mime = None
                db_user.avatar_thumb_data = None
                db_user.avatar_thumb_mime = None
                db_user.avatar_updated_at = None
                db_user.avatar_path = None
                db_user.avatar_message_id = None
                db.commit()
                db.refresh(db_user)
                u = db_user
        else:
            u.avatar_data = None
            u.avatar_mime = None
            u.avatar_thumb_data = None
            u.avatar_thumb_mime = None
            u.avatar_updated_at = None
            u.avatar_path = None
            u.avatar_message_id = None

        return fetch_users_with_stats(db, [u])[0]
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка удаления аватара: {str(e)}")


@router.get("/auth/me", response_model=UserOut)
async def auth_me(request: Request, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    detected_timezone = await get_timezone_from_ip(request)
    if detected_timezone and detected_timezone != u.timezone:
        u.timezone = detected_timezone
        db.commit()
    return fetch_users_with_stats(db, [u])[0]

@router.put("/auth/profile", response_model=UserOut)
def update_profile(data: UpdateProfileRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    for k, v in data.model_dump().items(): setattr(u, k, v)
    save_obj(db, u)
    return fetch_users_with_stats(db, [u])[0]

@router.put("/users/me/selected-pvz", response_model=UserOut)
def update_selected_pvz(req: UpdateSelectedPvz, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if req.pvz_id:
        p_obj = get_or_404(db, PVZ, req.pvz_id)
        if p_obj.timezone: u.timezone = p_obj.timezone
    u.selected_pvz_id, u.selected_pvz_expires_at = (req.pvz_id, now_utc() + timedelta(hours=12)) if req.pvz_id else (None, None)
    db.commit()
    return fetch_users_with_stats(db, [u])[0]

@router.put("/users/me/lite-mode", response_model=UserOut)
def update_lite_mode(data: UpdateLiteModeRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.lite_mode = data.lite_mode
    db.commit()
    return fetch_users_with_stats(db, [u])[0]

@router.put("/users/me/menu-preference", response_model=UserOut)
def update_menu_preference(data: UpdateMenuPreferenceRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.use_bottom_menu = data.use_bottom_menu
    db.commit()
    return fetch_users_with_stats(db, [u])[0]

@router.put("/users/me/timezone")
def update_user_timezone(data: UpdateTimezoneRequest, u: User = Depends(get_current_user), db: Session = Depends(get_db)):
    u.timezone = data.timezone
    db.commit()
    return {"status": "success", "timezone": u.timezone}

@router.get("/users", response_model=list[UserOut])
def get_unified_users(
    scope: Literal["managed", "all"] = "managed",
    u: User = Depends(get_manager_user),
    db: Session = Depends(get_db)
):
    stmt = select(User)
    if u.role not in ("owner", "admin") or scope != "all":
        stmt = stmt.where(User.is_active)
    if scope == "managed" and u.role == "manager":
        ids = db.scalars(select(PVZ.id).where(PVZ.is_active, PVZ.manager_user_id == u.id)).all()
        if not ids: return []
        stmt = stmt.where(User.assigned_pvz_ids.overlap(list(ids)))
    users = db.scalars(stmt).all()
    return fetch_users_with_stats(db, users)

def _assign_emp_logic(data: AssignEmployeeRequest, db: Session, bg_tasks: BackgroundTasks | None = None, manager_id: int | None = None):
    pvz = get_or_404(db, PVZ, data.pvz_id, "ПВЗ не найден")
    if manager_id and pvz.manager_user_id != manager_id:
        raise HTTPException(403, "Не ваш ПВЗ")
    
    clean_req_phone = re.sub(r"\D", "", data.phone)
    candidates = db.scalars(select(User).where(User.full_name == data.full_name)).all()
    emp = next((u for u in candidates if re.sub(r"\D", "", u.phone or "") == clean_req_phone), None)

    if not emp:
        emp = db.scalar(select(User).where(User.full_name == data.full_name))

    if not emp:
        raise HTTPException(404, "Сотрудник с таким ФИО и телефоном не найден")

    current_assigned = list(emp.assigned_pvz_ids or [])
    if data.pvz_id not in current_assigned: 
        emp.assigned_pvz_ids = current_assigned + [data.pvz_id]
        
    add_notification(
        db, bg_tasks, emp.id, "Новое назначение на ПВЗ",
        f"Вы были успешно прикреплены к ПВЗ «{pvz.name}».",
        "success"
    )
    db.commit()
    return {"status": "success"}

@router.put("/admin/update_role")
def admin_update_role(data: UpdateUserRoleRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)):
    u = get_or_404(db, User, data.user_id)
    u.role = data.role
    add_notification(db, bg_tasks, u.id, "Изменение должности", f"Ваша должность изменена на: {data.role}.", "info")
    db.commit()
    return {"success": True, "role": u.role}

@router.put("/admin/update_status")
def admin_update_status(data: UpdateUserStatusRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)):
    u = get_or_404(db, User, data.user_id)
    u.is_active = data.is_active
    message = (
        "Вы снова допущены к работе."
        if data.is_active
        else "Вы отстранены от работы. За подробной информацией обратитесь к вышестоящему руководству."
    )
    add_notification(db, bg_tasks, u.id, "Статус аккаунта изменён", message, "info")
    db.commit()
    return {"success": True, "is_active": u.is_active}

@router.post("/admin/assign_employee")
def admin_assign_employee(data: AssignEmployeeRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), adm: str = Depends(get_current_admin)): 
    return _assign_emp_logic(data, db, bg_tasks)

@router.post("/manager/assign_employee")
def mgr_assign_employee(data: AssignEmployeeRequest, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), u: User = Depends(get_manager_user)): 
    return _assign_emp_logic(data, db, bg_tasks, u.id if u.role == "manager" else None)

@router.delete("/manager/remove_employee_access/{u_id}/{p_id}")
def mgr_rem_emp_access(u_id: int, p_id: int, bg_tasks: BackgroundTasks, db: Session = Depends(get_db), u: User = Depends(get_manager_user)):
    emp, pvz = get_or_404(db, User, u_id), get_or_404(db, PVZ, p_id)
    if u.role == "manager" and pvz.manager_user_id != u.id: raise HTTPException(403, "Вы не руководитель")
    
    current_assigned = list(emp.assigned_pvz_ids or [])
    if p_id in current_assigned:
        emp.assigned_pvz_ids = [p for p in current_assigned if p != p_id]
        if emp.selected_pvz_id == p_id: emp.selected_pvz_id, emp.selected_pvz_expires_at = None, None
        add_notification(db, bg_tasks, emp.id, "Доступ к ПВЗ отозван", f"Доступ к ПВЗ «{pvz.name}» отозван руководителем.", "error")
        db.commit()
        return {"status": "success"}
    return {"status": "info"}