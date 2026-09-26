import os
import re
import time
import asyncio
import logging
import httpx
from datetime import datetime, timezone
from sqlalchemy import select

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

_cached_pickups_list: list[dict] = []
_cached_pickups_time: float = 0


async def get_wb_ratings_by_ids(wb_ids: list[int]) -> dict[int, float]:
    """
    Пакетный запрос рейтингов по списку WB ID через webapi/poo/byids.
    Возвращает словарь {wb_id: rating}.
    """
    if not wb_ids:
        return {}

    url = "https://www.wildberries.ru/webapi/poo/byids"
    proxy = os.getenv("WB_PROXY_URL") or None
    results: dict[int, float] = {}

    try:
        async with httpx.AsyncClient(timeout=12.0, headers=WB_HEADERS, proxy=proxy, follow_redirects=True) as client:
            resp = await client.post(url, json=wb_ids)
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
                logger.warning(f"[WB-RATING] Ошибка byids: статус {resp.status_code}")
    except Exception as e:
        logger.error(f"[WB-RATING-ERROR] byids запрос не удался: {e}")

    return results


async def get_single_wb_rating(wb_id: int) -> float | None:
    """Резервный запрос рейтинга конкретного ПВЗ через webapi/spa/poo/{id}/show."""
    url = f"https://www.wildberries.ru/webapi/spa/poo/{wb_id}/show"
    proxy = os.getenv("WB_PROXY_URL") or None

    try:
        async with httpx.AsyncClient(timeout=10.0, headers=WB_HEADERS, proxy=proxy, follow_redirects=True) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                data = resp.json()
                item = data.get("value") or data
                rate_val = item.get("rate") or item.get("rating")
                if rate_val is not None:
                    return round(float(rate_val), 2)
    except Exception as e:
        logger.error(f"[WB-SINGLE-RATING-ERROR] ID {wb_id}: {e}")

    return None


async def get_all_wb_pickups(force_refresh: bool = False) -> list[dict]:
    """
    Загружает справочник всех ПВЗ с адресами и ID из Wildberries.
    Кэширует результат в оперативной памяти на 6 часов.
    """
    global _cached_pickups_list, _cached_pickups_time
    now = time.time()
    if not force_refresh and _cached_pickups_list and (now - _cached_pickups_time < 21600):
        return _cached_pickups_list

    url = "https://www.wildberries.ru/webapi/spa/modules/pickups"
    proxy = os.getenv("WB_PROXY_URL") or None

    try:
        async with httpx.AsyncClient(timeout=25.0, headers=WB_HEADERS, proxy=proxy, follow_redirects=True) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                data = resp.json()
                pickups = data.get("value", {}).get("pickups", [])
                if pickups:
                    _cached_pickups_list = pickups
                    _cached_pickups_time = now
                    return pickups
    except Exception as e:
        logger.error(f"[WB-PICKUPS-LIST-ERROR] Не удалось загрузить каталог ПВЗ: {e}")

    return _cached_pickups_list


def normalize_address(addr: str) -> str:
    """Упрощает адресную строку для надежного сопоставления."""
    clean = addr.lower()
    clean = re.sub(r"\b(город|г|улица|ул|дом|д|корпус|корп|строение|стр|помещение|пом)\b", " ", clean)
    clean = re.sub(r"[^\w\d\s]", " ", clean)
    return " ".join(clean.split())


async def find_wb_id_by_address(target_address: str) -> int | None:
    """Автоматический поиск ID ПВЗ в Wildberries по совпадению адреса."""
    if not target_address:
        return None

    pickups = await get_all_wb_pickups()
    if not pickups:
        return None

    norm_target = normalize_address(target_address)
    target_words = set(norm_target.split())

    best_id = None
    best_score = 0

    for p in pickups:
        wb_addr = p.get("address", "")
        if not wb_addr:
            continue

        norm_wb = normalize_address(wb_addr)
        wb_words = set(norm_wb.split())

        intersection = target_words.intersection(wb_words)
        score = len(intersection)

        if score > best_score and score >= max(2, len(target_words) - 2):
            best_score = score
            best_id = p.get("id")

    return best_id


async def search_wb_pickups(query: str, limit: int = 10) -> list[dict]:
    """Быстрый поиск ПВЗ Wildberries по запросу (для админки)."""
    pickups = await get_all_wb_pickups()
    if not query or not pickups:
        return []

    words = [w for w in normalize_address(query).split() if len(w) > 1]
    matches = []

    for p in pickups:
        full_text = f"{p.get('name', '')} {p.get('address', '')}".lower()
        if all(w in full_text for w in words):
            matches.append({
                "wb_id": p.get("id"),
                "name": p.get("name"),
                "address": p.get("address"),
                "coordinates": p.get("coordinates")
            })
            if len(matches) >= limit:
                break

    return matches


async def sync_all_pvz_wb_ratings():
    """Синхронизирует рейтинги для всех активных ПВЗ в БД."""
    from app.core.database import SessionLocal
    from app.models.pvz import PVZ
    from app.services.websocket import broadcast_data_update

    db = SessionLocal()
    try:
        pvz_list = db.scalars(select(PVZ).where(PVZ.is_active == True)).all()
        if not pvz_list:
            return

        # 1. Если wb_id еще не заполнен — пробуем найти автоматически по адресу
        for p in pvz_list:
            if not p.wb_id and p.address:
                found_id = await find_wb_id_by_address(p.address)
                if found_id:
                    p.wb_id = found_id
                    logger.info(f"Для ПВЗ «{p.name}» автоматически найден WB ID: {found_id}")

        pvzs_with_id = [p for p in pvz_list if p.wb_id]
        if not pvzs_with_id:
            db.commit()
            return

        wb_ids = [p.wb_id for p in pvzs_with_id]
        ratings_map = await get_wb_ratings_by_ids(wb_ids)

        now = datetime.now(timezone.utc)
        updated_any = False

        for p in pvzs_with_id:
            rate = ratings_map.get(p.wb_id)
            if rate is None:
                rate = await get_single_wb_rating(p.wb_id)

            if rate is not None:
                p.rating = rate
                p.rating_updated_at = now
                updated_any = True

        if updated_any:
            db.commit()
            broadcast_data_update("pvz_updated")
            logger.info("Рейтинги ПВЗ с Wildberries успешно обновлены.")
    except Exception as e:
        logger.error(f"[SYNC-WB-RATINGS] Ошибка автообновления: {e}")
        db.rollback()
    finally:
        db.close()


async def auto_sync_wb_ratings_loop(interval_hours: int = 2):
    """Фоновый цикл автообновления рейтингов WB каждые N часов."""
    # Ждем 15 секунд после запуска сервера, чтобы не блокировать стартовую инициализацию
    await asyncio.sleep(15)
    while True:
        try:
            await sync_all_pvz_wb_ratings()
            await asyncio.sleep(interval_hours * 3600)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"[WB-RATING-LOOP-ERROR] {e}")
            await asyncio.sleep(300)