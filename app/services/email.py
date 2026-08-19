import os
import httpx

async def send_email_via_mailersend(to_email: str, subject: str, html_content: str) -> bool:
    mailersend_key = os.getenv("MAILERSEND_API_KEY", "")
    sender_email = os.getenv("SMTP_SENDER_EMAIL", "")

    if not mailersend_key or not sender_email:
        return False

    url = "https://api.mailersend.com/v1/email"
    headers = {
        "Authorization": f"Bearer {mailersend_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "from": {"email": sender_email, "name": "NikelPoint"},
        "to": [{"email": to_email}],
        "subject": subject,
        "html": html_content,
        "text": "Инструкции по восстановлению доступа к аккаунту NikelPoint."
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(url, headers=headers, json=payload)
        return res.status_code in (200, 201, 202)
    except Exception:
        return False