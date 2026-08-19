from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form, BackgroundTasks
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import TEMPLATES_DIR
from app.core.database import get_db, save_obj, get_or_404
from app.core.security import get_current_user, get_manager_user
from app.models.common import UserApplication, StoredFile
from app.schemas.common import StoredFileOut, ResolveAppRequest
from app.services.telegram import upload_to_telegram
from app.services.push import add_notification

router = APIRouter(tags=["Files & Applications"])

@router.get("/auth/templates/{doc_type}")
def download_template(doc_type: str, u = Depends(get_current_user)):
    file_path = TEMPLATES_DIR / f"{doc_type}.pdf"
    if not file_path.exists(): raise HTTPException(404, "Шаблон не найден")
    return FileResponse(file_path, media_type="application/pdf", filename=f"{doc_type}.pdf")

@router.get("/applications")
def get_applications(u = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(UserApplication).where(UserApplication.user_id == u.id)).all()

@router.post("/applications", status_code=201)
async def create_application(bg_tasks: BackgroundTasks, type: str = Form(...), file: UploadFile = File(...), u = Depends(get_current_user), db: Session = Depends(get_db)):
    tg_id = await upload_to_telegram(file)
    app_obj = UserApplication(user_id=u.id, user_full_name=u.full_name or u.login, type=type, text=file.filename, telegram_file_id=tg_id, original_name=file.filename, is_signed=True)
    db.add(app_obj)
    db.commit()
    return {"success": True, "application_id": app_obj.id}