import os
import asyncio
import logging
import httpx
from datetime import datetime, timezone
from sqlalchemy import select

logger = logging.getLogger("wb_rating")

# Прокси по умолчанию (из ваших данных) либо из переменной окружения WB_PROXY_URL
DEFAULT_WB_PROXY = "http://znMhsz:Tk2JXE@5.188.208.245:8000"

# Полные браузерные заголовки для обхода антибота
WB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Content-Type": "application/json;charset=UTF-8",
    "x-requested-with": "XMLHttpRequest",
    "Origin": "https://www.wildberries.ru",
    "Referer": "https://www.wildberries.ru/services/besplatnaya-dostavka?desktop=1",
    "Sec-Ch-Ua": '"Not/A)Brand";v="8", "Chromium";v="126", "Google Chrome";v="126"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


async def get_wb_ratings_by_ids(wb_ids: list[int]) -> dict[int, float]:
    """
    Запрос рейтингов по списку WB ID напрямую к Wildberries через российский прокси.
    """
    if not wb_ids:
        return {}

    url = "https://www.wildberries.ru/webapi/poo/byids"
    proxy = os.getenv("WB_PROXY_URL") or DEFAULT_WB_PROXY
    results: dict[int, float] = {}

    int_payload = [int(x) for x in wb_ids]
    str_payload = [str(x) for x in wb_ids]

    try:
        # httpx.AsyncClient автоматически сохраняет полученные Cookies между запросами
        async with httpx.AsyncClient(
            timeout=20.0,
            headers=WB_HEADERS,
            proxy=proxy,
            follow_redirects=True
        ) as client:
            # 1. Быстрый прогрев: забираем сессионные куки с карты доставки WB
            try:
                await client.get(
                    "https://www.wildberries.ru/services/besplatnaya-dostavka?desktop=1",
                    headers={
                        "User-Agent": WB_HEADERS["User-Agent"],
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "ru-RU,ru;q=0.9",
                    },
                    timeout=8.0
                )
            except Exception as warmup_err:
                logger.debug(f"[WB-RATING] Прогрев сессии: {warmup_err}")

            # 2. Основной запрос за рейтингами
            resp = await client.post(url, json=int_payload)
            if resp.status_code == 400:
                resp = await client.post(url, json=str_payload)

            if resp.status_code == 200:
                data = resp.json()
                raw_values = data.get("value", {})
                for k, item in raw_values.items():
                    try:
                        k_int = int(k)
                        rate_val = item.get("rate") or item.get("rating")
                        if rate_val is not None:
                            results[k_int] = round(float(rate_val), 2)
                    except (ValueError, TypeError):
                        continue
            else:
                logger.warning(
                    f"[WB-RATING] Ошибка byids: статус {resp.status_code}, тело: {resp.text[:150]}"
                )
    except Exception as e:
        logger.error(f"[WB-RATING-ERROR] Ошибка запроса через прокси ({proxy}): {e}")

    return results


async def get_single_wb_rating(wb_id: int) -> float | None:
    """Получает рейтинг одного конкретного ПВЗ."""
    ratings = await get_wb_ratings_by_ids([wb_id])
    return ratings.get(wb_id)


async def find_wb_id_by_address(target_address: str) -> int | None:
    return None


async def search_wb_pickups(query: str, limit: int = 10) -> list[dict]:
    return []


async def sync_all_pvz_wb_ratings():
    """Синхронизирует рейтинги для всех активных ПВЗ с заполненным wb_id."""
    from app.core.database import SessionLocal
    from app.models.pvz import PVZ
    from app.services.websocket import broadcast_data_update

    db = SessionLocal()
    try:
        pvzs_with_id = db.scalars(
            select(PVZ).where(PVZ.is_active == True, PVZ.wb_id.isnot(None))
        ).all()

        if not pvzs_with_id:
            logger.info("[WB-RATING] Нет активных ПВЗ с заполненным wb_id для синхронизации.")
            return

        wb_ids = [p.wb_id for p in pvzs_with_id]
        logger.info(f"[WB-RATING] Запрос рейтингов через прокси для WB ID: {wb_ids}")

        ratings_map = await get_wb_ratings_by_ids(wb_ids)
        logger.info(f"[WB-RATING] Ответ от WB: {ratings_map}")

        now = datetime.now(timezone.utc)
        updated_any = False

        for p in pvzs_with_id:
            rate = ratings_map.get(p.wb_id)
            if rate is not None:
                p.rating = rate
                p.rating_updated_at = now
                updated_any = True
                logger.info(f"[WB-RATING] Обновлен рейтинг {rate} для ПВЗ «{p.name}» (ID: {p.wb_id})")

        if updated_any:
            db.commit()
            broadcast_data_update("pvz_updated")
            logger.info("[WB-RATING] Рейтинги успешно обновлены в базе данных.")
    except Exception as e:
        logger.error(f"[SYNC-WB-RATINGS] Ошибка автообновления рейтингов: {e}")
        db.rollback()
    finally:
        db.close()


async def auto_sync_wb_ratings_loop(interval_hours: int = 2):
    """Фоновый цикл автообновления каждые 2 часа."""
    await asyncio.sleep(5)
    while True:
        try:
            await sync_all_pvz_wb_ratings()
            await asyncio.sleep(interval_hours * 3600)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"[WB-RATING-LOOP-ERROR] {e}")
            await asyncio.sleep(300)