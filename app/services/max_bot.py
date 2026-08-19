import os
import httpx

async def register_max_webhook():
    max_token = os.getenv("MAX_BOT_TOKEN", "f9LHodD0cOJvm09n1-yZArz9WOQ9ifORT8eDA-ufZlGas2tKq0PKnv_gI2JG51eq6IJjP155Hm9x756IlRom")
    backend_url = os.getenv("BACKEND_URL", "https://nikelpoint-backend.onrender.com").rstrip("/")
    webhook_url = f"{backend_url}/auth/max-webhook"

    url = "https://platform-api2.max.ru/subscriptions"
    headers = {
        "Authorization": max_token,
        "Content-Type": "application/json"
    }
    payload = {
        "url": webhook_url,
        "update_types": ["message_created", "message_callback", "bot_started"]
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(url, json=payload, headers=headers)
            if res.status_code in (200, 201):
                print(f"[MAX WEBHOOK] ✅ Вебхук успешно зарегистрирован: {webhook_url}")
            else:
                print(f"[MAX WEBHOOK ERROR] Код ошибки: {res.status_code}, Ответ: {res.text}")
    except Exception as e:
        print(f"[MAX WEBHOOK ERROR] Ошибка подключения: {e}")