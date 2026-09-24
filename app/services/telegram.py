import json
import time
import httpx
import os
import re
import base64
from jose import jwt, JWTError
from fastapi import UploadFile, HTTPException
from pathlib import Path
from app.core.config import TELEGRAM_CLIENT_SECRET

from app.core.config import (
    TELEGRAM_BOT_TOKEN, TELEGRAM_STORAGE_CHAT_ID,
    TELEGRAM_CLIENT_ID, TELEGRAM_CLIENT_ID_ANDROID,
    VK_CLIENT_ID, VK_CLIENT_ID_ANDROID, VK_CLIENT_SECRET, VK_CLIENT_SECRET_ANDROID,
    UPLOAD_DIR
)

TELEGRAM_JWKS_URL = "https://oauth.telegram.org/.well-known/jwks.json"
telegram_jwks_cache = None
telegram_jwks_expiry = 0

async def get_telegram_jwks() -> dict:
    global telegram_jwks_cache, telegram_jwks_expiry
    now = time.time()
    if not telegram_jwks_cache or now > telegram_jwks_expiry:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(TELEGRAM_JWKS_URL)
                if r.status_code == 200:
                    telegram_jwks_cache = r.json()
                    telegram_jwks_expiry = now + 3600
        except Exception as e:
            print(f"[TG-OIDC-JWKS] Ошибка загрузки JWKS: {e}")
            if telegram_jwks_cache:
                return telegram_jwks_cache
            raise HTTPException(500, "Не удалось загрузить ключи подписи Telegram")
    return telegram_jwks_cache

async def verify_telegram_id_token(id_token: str) -> dict:
    jwks = await get_telegram_jwks()
    try:
        headers = jwt.get_unverified_header(id_token)
        kid = headers.get("kid")
        if not kid:
            raise HTTPException(400, "Отсутствует kid в OIDC токене Telegram")

        key = next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)
        if not key:
            raise HTTPException(400, "Публичный ключ не найден в JWKS Telegram")

        unverified_claims = jwt.get_unverified_claims(id_token)
        aud = str(unverified_claims.get("aud", ""))

        valid_audiences = [str(TELEGRAM_CLIENT_ID), str(TELEGRAM_CLIENT_ID_ANDROID)]
        valid_audiences = [a for a in valid_audiences if a]

        if aud not in valid_audiences:
            raise HTTPException(400, f"Неверный audience (aud) в токене Telegram: {aud}")

        payload = jwt.decode(
            id_token,
            key,
            algorithms=["RS256", "ES256", "EdDSA", "ES256K"],
            audience=aud,
            issuer="https://oauth.telegram.org"
        )
        return payload
    except JWTError as e:
        raise HTTPException(400, f"Ошибка проверки ID Token Telegram: {e}")

async def upload_to_telegram(file: UploadFile, caption: str | None = None) -> str:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID: 
        raise HTTPException(500, "Хранилище Telegram не настроено")
        
    await file.seek(0)
    content = await file.read()
    filename = file.filename or "file.bin"
    content_type = file.content_type or "application/octet-stream"

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    async with httpx.AsyncClient(timeout=30.0) as client:
        data = {'chat_id': TELEGRAM_STORAGE_CHAT_ID}
        if caption:
            data['caption'] = caption
        res = await client.post(url, data=data, files={'document': (filename, content, content_type)})
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"):
            raise HTTPException(500, "Ошибка загрузки файла в Telegram")
        file_id = result['result']['document']['file_id']
        
        try:
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r"[^a-zA-Z0-9_\-.]", "_", file_id)
            (UPLOAD_DIR / safe_name).write_bytes(content)
        except Exception:
            pass
            
        return file_id

async def upload_avatar_to_telegram(file: UploadFile, caption: str) -> tuple[str | None, int | None]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID:
        return None, None
        
    await file.seek(0)
    content = await file.read()
    filename = file.filename or "avatar.webp"
    content_type = file.content_type or "image/webp"

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    async with httpx.AsyncClient(timeout=15.0) as client:
        data = {'chat_id': TELEGRAM_STORAGE_CHAT_ID, 'caption': caption}
        res = await client.post(url, data=data, files={'document': (filename, content, content_type)})
        if not res.is_success:
            return None, None
            
        result = res.json()
        if not result.get("ok"): 
            return None, None
            
        msg = result.get('result', {})
        file_id = None
        if isinstance(msg.get('document'), dict):
            file_id = msg['document'].get('file_id')
        elif isinstance(msg.get('photo'), list) and len(msg['photo']) > 0:
            file_id = msg['photo'][-1].get('file_id')

        msg_id = msg.get('message_id', 0)
        return file_id, msg_id

async def delete_telegram_message(message_id: int):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID or not message_id:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteMessage"
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            await client.post(url, data={"chat_id": TELEGRAM_STORAGE_CHAT_ID, "message_id": message_id})
        except Exception as e:
            print(f"[TG] Не удалось удалить сообщение {message_id}: {e}")

async def upload_files_to_telegram(files: list[UploadFile], caption: str) -> list[str]:
    if len(files) == 1:
        return [await upload_to_telegram(files[0], caption)]
        
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"
    media, multipart_files = [], {}
    file_bytes_map = {}
    
    for i, f in enumerate(files):
        attach = f"file{i}"
        media.append({"type": "document", "media": f"attach://{attach}", **({"caption": caption} if i == len(files)-1 else {})})
        await f.seek(0)
        c = await f.read()
        file_bytes_map[attach] = c
        multipart_files[attach] = (f.filename, c, f.content_type)
    
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(url, data={"chat_id": TELEGRAM_STORAGE_CHAT_ID, "media": json.dumps(media)}, files=multipart_files)
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"):
            raise HTTPException(500, "Ошибка отправки файлов")
            
        file_ids = [item["document"]["file_id"] for item in result["result"]]
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        for fid, attach in zip(file_ids, file_bytes_map.keys()):
            try:
                safe_name = re.sub(r"[^a-zA-Z0-9_\-.]", "_", fid)
                (UPLOAD_DIR / safe_name).write_bytes(file_bytes_map[attach])
            except Exception:
                pass
        return file_ids

async def upload_registration_docs_to_telegram(
    user_id: int, login: str, full_name: str,
    passport: UploadFile, registration: UploadFile, inn: UploadFile, snils: UploadFile
) -> list[str]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID: 
        raise HTTPException(500, "Хранилище Telegram не настроено")
        
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"
    docs_info = [("passport", passport, "Паспорт"), ("registration", registration, "Прописка"), ("inn", inn, "ИНН"), ("snils", snils, "СНИЛС")]
    media, multipart_files = [], {}
    
    for i, (key, f, doc_type) in enumerate(docs_info):
        attach = f"file{i}"
        caption = f"👤 ID: {user_id}\n📝 Логин: {login}\n📋 ФИО: {full_name}\n📂 Тип: {doc_type}"
        media.append({"type": "document", "media": f"attach://{attach}", "caption": caption})
        await f.seek(0)
        c = await f.read()
        multipart_files[attach] = (f.filename, c, f.content_type)
        
    async with httpx.AsyncClient(timeout=60.0) as client:
        res = await client.post(url, data={"chat_id": TELEGRAM_STORAGE_CHAT_ID, "media": json.dumps(media)}, files=multipart_files)
        res.raise_for_status()
        result = res.json()
        if not result.get("ok"): 
            raise HTTPException(500, "Ошибка отправки документов при регистрации")
        return [item["document"]["file_id"] for item in result["result"]]

async def exchange_vk_code_for_user_info(
    code: str,
    code_verifier: str | None,
    device_id: str | None,
    redirect_uri: str,
    state: str | None = None,
    is_mobile: bool = False
) -> tuple[str | None, str | None]:
    # ⚡ Для веба используем именно VK_CLIENT_ID (54671392)
    client_id = (VK_CLIENT_ID_ANDROID if is_mobile else VK_CLIENT_ID) or "54671392"
    client_secret = (VK_CLIENT_SECRET_ANDROID if is_mobile else VK_CLIENT_SECRET) or "N17pcpF6X4dOHdv5X6Vu"

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri.rstrip("/"),
    }
    if client_secret:
        payload["client_secret"] = client_secret
    if code_verifier:
        payload["code_verifier"] = code_verifier
    if device_id:
        payload["device_id"] = device_id
    if state:
        payload["state"] = state

    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. Обмен кода на Access Token VK ID
        token_res = await client.post("https://id.vk.com/oauth2/auth", data=payload)
        if not token_res.is_success:
            # Fallback на альтернативный хост VK ID
            token_res = await client.post("https://id.vk.ru/oauth2/auth", data=payload)

        if not token_res.is_success:
            print(f"[VK ID ERROR] Status: {token_res.status_code}, Body: {token_res.text}")
            return None, None

        token_data = token_res.json()
        target_uid = str(token_data.get("user_id") or token_data.get("userId") or "")
        target_email = token_data.get("email") or ""

        # 2. Если email не пришел в основном ответе, запрашиваем user_info
        access_token = token_data.get("access_token")
        if access_token and not target_email:
            info_payload = {"client_id": client_id, "access_token": access_token}
            if device_id:
                info_payload["device_id"] = device_id

            info_res = await client.post("https://id.vk.com/oauth2/user_info", data=info_payload)
            if not info_res.is_success:
                info_res = await client.post("https://id.vk.ru/oauth2/user_info", data=info_payload)

            if info_res.is_success:
                user_obj = info_res.json().get("user", {})
                target_email = user_obj.get("email", "")

        return target_uid or None, target_email or None

async def exchange_telegram_code_for_user_info(
    code: str,
    code_verifier: str | None,
    redirect_uri: str
) -> tuple[str | None, str | None, str | None]:
    """
    Обменивает authorization_code на id_token в Telegram OIDC и возвращает:
    (telegram_id, full_name, phone_number)
    """
    client_id = str(TELEGRAM_CLIENT_ID or "8520713500")
    client_secret = TELEGRAM_CLIENT_SECRET or os.getenv("TELEGRAM_CLIENT_SECRET", "")

    credentials = f"{client_id}:{client_secret}"
    basic_auth = base64.b64encode(credentials.encode()).decode()

    # Формируем список кандидатов redirect_uri (в BotFather прописан со слэшем: https://mrnikel.ru/)
    redirect_candidates = []
    if redirect_uri:
        redirect_candidates.append(redirect_uri if redirect_uri.endswith("/") else f"{redirect_uri}/")
        redirect_candidates.append(redirect_uri.rstrip("/"))
    redirect_candidates.extend(["https://mrnikel.ru/", "https://mrnikel.ru"])

    seen = set()
    unique_redirects = [r for r in redirect_candidates if not (r in seen or seen.add(r))]

    id_token = None
    headers = {
        "Authorization": f"Basic {basic_auth}",
        "Content-Type": "application/x-www-form-urlencoded"
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        for r_uri in unique_redirects:
            payload = {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": r_uri,
            }
            if code_verifier:
                payload["code_verifier"] = code_verifier

            res = await client.post("https://oauth.telegram.org/token", data=payload, headers=headers)
            if res.is_success:
                token_data = res.json()
                id_token = token_data.get("id_token")
                if id_token:
                    break
            else:
                print(f"[TG OIDC ERROR] Exchange failed with '{r_uri}': {res.status_code} - {res.text}")

    if not id_token:
        return None, None, None

    # Валидация ID Token через публичные JWKS ключи Telegram
    payload = await verify_telegram_id_token(id_token)
    target_uid = str(payload.get("id") or payload.get("sub") or "")
    full_name = payload.get("name") or payload.get("preferred_username") or ""
    phone = payload.get("phone_number") or ""

    return target_uid or None, full_name or None, phone or None

def file_url(p: str | None) -> str | None:
    """Формирует абсолютный URL для скачивания файла с API бэкенда."""
    if not p:
        return None
    if p.startswith("http://") or p.startswith("https://"):
        return p
    if p.startswith("/files/"):
        backend_url = os.getenv("BACKEND_URL", "https://api.mrnikel.ru").rstrip("/")
        return f"{backend_url}{p}"
    backend_url = os.getenv("BACKEND_URL", "https://api.mrnikel.ru").rstrip("/")
    return f"{backend_url}/files/{p}"