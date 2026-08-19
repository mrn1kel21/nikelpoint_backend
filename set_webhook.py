import json
import urllib.request
import urllib.error

# === НАСТРОЙКА ===
# Вставьте токен вашего бота в MAX (из файла .env)
MAX_TOKEN = "f9LHodD0cOJvm09n1-yZArz9WOQ9ifORT8eDA-ufZlGas2tKq0PKnv_gI2JG51eq6IJjP155Hm9x756IlRom"

# Вставьте ваш реальный HTTPS-адрес сервиса на Render
WEBHOOK_URL = "https://nikelpoint-backend.onrender.com/auth/max-webhook"
# =================

url = "https://platform-api2.max.ru/subscriptions"

headers = {
    "Authorization": MAX_TOKEN,
    "Content-Type": "application/json"
}

payload = {
    "url": WEBHOOK_URL,
    "update_types": ["message_created", "message_callback", "bot_started"]
}

req = urllib.request.Request(
    url, 
    data=json.dumps(payload).encode("utf-8"), 
    headers=headers, 
    method="POST"
)

print(f"Отправка запроса на регистрацию вебхука: {WEBHOOK_URL}...")

try:
    with urllib.request.urlopen(req) as response:
        status_code = response.status
        response_data = response.read().decode("utf-8")
        print("\n✅ УСПЕШНО!")
        print(f"Статус-код: {status_code}")
        print(f"Ответ сервера: {response_data}")
except urllib.error.HTTPError as e:
    print("\n❌ ОШИБКА СЕРВЕРА MAX:")
    print(f"Статус-код: {e.code}")
    print(f"Ответ: {e.read().decode('utf-8')}")
except Exception as e:
    print(f"\n❌ Ошибка сети: {e}")