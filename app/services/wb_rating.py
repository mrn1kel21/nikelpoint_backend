import os
import asyncio
import logging
import httpx
from datetime import datetime, timezone
from sqlalchemy import select

from app.core.config import YC_WB_FUNCTION_URL, YC_WB_FUNCTION_KEY

logger = logging.getLogger("wb_rating")

WB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Content-Type": "application/json",
    "x-requested-with": "XMLHttpRequest",
    "Origin": "https://www.wildberries.ru",
    "Referer": "https://www.wildberries.ru/services/besplatnaya-dostavka?desktop=1",
}


async def get_wb_ratings_by_ids(wb_ids: list[int]) -> dict[int, float]:
    """
    Запрос рейтингов по списку WB ID.
    При наличии YC_WB_FUNCTION_URL запрос идет через Yandex Cloud Function.
    В противном случае используется прямой запрос (с WB_PROXY_URL, если задан).
    """
    if not wb_ids:
        return {}

    # === ВАРИАНТ 1: Запрос через функцию в Yandex Cloud ===
    if YC_WB_FUNCTION_URL:
        headers = {"Content-Type": "application/json"}
        if YC_WB_FUNCTION_KEY:
            headers["X-Auth-Token"] = YC_WB_FUNCTION_KEY

        payload = {"wb_ids": [int(x) for x in wb_ids]}

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(YC_WB_FUNCTION_URL, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_ratings = data.get("ratings", {})
                    # Приводим строковые ключи JSON к int
                    return {int(k): float(v) for k, v in raw_ratings.items()}
                else:
                    logger.warning(
                        f"[YC-WB-FUNCTION] Функция вернула статус {resp.status_code}: {resp.text}"
                    )
        except Exception as e:
            logger.error(f"[YC-WB-FUNCTION-ERROR] Ошибка запроса к Yandex Cloud Function: {e}")

    # === ВАРИАНТ 2: Резервный локальный / прокси запрос напрямую к WB ===
    url = "https://www.wildberries.ru/webapi/poo/byids"
    proxy = os.getenv("WB_PROXY_URL") or None
    results: dict[int, float] = {}

    headers = {
        **WB_HEADERS,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }

    int_payload = [int(x) for x in wb_ids]
    str_payload = [str(x) for x in wb_ids]

    try:
        async with httpx.AsyncClient(timeout=15.0, headers=headers, proxy=proxy, follow_redirects=True) as client:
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
                logger.warning(f"[WB-RATING] Ошибка byids: статус {resp.status_code}, ответ: {resp.text[:200]}")
    except Exception as e:
        logger.error(f"[WB-RATING-ERROR] Прямой запрос к WB не удался: {e}")

    return results


async def get_single_wb_rating(wb_id: int) -> float | None:
    """Получает рейтинг одного ПВЗ."""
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
            logger.info("[WB-RATING] Нет ПВЗ с заполненным wb_id для синхронизации.")
            return

        wb_ids = [p.wb_id for p in pvzs_with_id]
        logger.info(f"[WB-RATING] Запрос рейтингов для WB ID: {wb_ids}")

        ratings_map = await get_wb_ratings_by_ids(wb_ids)
        logger.info(f"[WB-RATING] Получены рейтинги: {ratings_map}")

        now = datetime.now(timezone.utc)
        updated_any = False

        for p in pvzs_with_id:
            rate = ratings_map.get(p.wb_id)
            if rate is not None:
                p.rating = rate
                p.rating_updated_at = now
                updated_any = True
                logger.info(f"[WB-RATING] Обновлен рейтинг {rate} для ПВЗ {p.name}")

        if updated_any:
            db.commit()
            broadcast_data_update("pvz_updated")
            logger.info("[WB-RATING] Рейтинги успешно сохранены в БД.")
    except Exception as e:
        logger.error(f"[SYNC-WB-RATINGS] Ошибка автообновления: {e}")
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