import json
import time
import httpx
import os
import re
from jose import jwt, JWTError
from fastapi import UploadFile, HTTPException
from pathlib import Path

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

async def upload_avatar_to_telegram(file: UploadFile, caption: str) -> tuple[str, int]:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STORAGE_CHAT_ID:
        raise HTTPException(500, "Хранилище Telegram не настроено")
        
    await file.seek(0)
    content = await file.read()
    filename = file.filename or "avatar.webp"
    content_type = file.content_type or "image/webp"

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument"
    async with httpx.AsyncClient(timeout=30.0) as client:
        data = {'chat_id': TELEGRAM_STORAGE_CHAT_ID, 'caption': caption}
        res = await client.post(url, data=data, files={'document': (filename, content, content_type)})
        if not res.is_success:
            raise HTTPException(500, f"Telegram API error: {res.status_code} - {res.text}")
            
        result = res.json()
        if not result.get("ok"): 
            raise HTTPException(500, "Ошибка загрузки аватарки в Telegram")
        msg = result.get('result', {})
        
        file_id = None
        if isinstance(msg.get('document'), dict):
            file_id = msg['document'].get('file_id')
        elif isinstance(msg.get('photo'), list) and len(msg['photo']) > 0:
            file_id = msg['photo'][-1].get('file_id')
            
        if not file_id:
            raise HTTPException(500, "Telegram API не вернул file_id документа")

        msg_id = msg.get('message_id', 0)
            
        try:
            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r"[^a-zA-Z0-9_\-.]", "_", file_id)
            (UPLOAD_DIR / safe_name).write_bytes(content)
        except Exception as e:
            print(f"[CACHE-AVATAR-ERROR] {e}")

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
    code: str, code_verifier: str | None, device_id: str | None, redirect_uri: str, state: str | None = None
) -> tuple[str | None, str | None]:
    client_id = VK_CLIENT_ID_ANDROID or VK_CLIENT_ID or "54716282"
    client_secret = VK_CLIENT_SECRET_ANDROID or VK_CLIENT_SECRET

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "device_id": device_id or "mobile_app",
        "redirect_uri": redirect_uri,
    }
    if client_secret: payload["client_secret"] = client_secret
    if code_verifier: payload["code_verifier"] = code_verifier
    if state: payload["state"] = state

    async with httpx.AsyncClient(timeout=10.0) as client:
        token_res = await client.post("https://id.vk.ru/oauth2/auth", data=payload)
        if not token_res.is_success:
            print(f"[VK ID PKCE ERROR] Status: {token_res.status_code}, Body: {token_res.text}")
            return None, None

        token_data = token_res.json()
        target_uid = str(token_data.get("user_id") or token_data.get("userId") or "")
        target_email = token_data.get("email") or ""

        if not target_email and token_data.get("access_token"):
            info_res = await client.post("https://id.vk.ru/oauth2/user_info", data={"client_id": client_id, "access_token": token_data["access_token"], "device_id": device_id or "mobile_app"})
            if info_res.is_success:
                target_email = info_res.json().get("user", {}).get("email", "")

        return target_uid or None, target_email or None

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