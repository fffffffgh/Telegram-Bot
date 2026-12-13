import logging
import os
from typing import List

import httpx

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

logger = logging.getLogger(__name__)


class OsintKitProvider(SourceProvider):
    """
    Провайдер для OsintKit API (https://api.osintkit.net).
    Использует GET-запросы с фильтрами в URL.
    """

    SUPPORTED = {QueryType.PHONE, QueryType.EMAIL, QueryType.USERNAME}

    # Маппинг наших типов на фильтры OsintKit (согласно документации)
    FILTER_MAP = {
        QueryType.PHONE: "filters[phones]",
        QueryType.EMAIL: "filters[emails]",
        QueryType.USERNAME: "filters[usernames]",
        # QueryType.NAME: "filters[names]",  # Если захотите добавить поиск по ФИО
    }

    def __init__(self, api_key: str = None, base_url: str = None):
        self.api_key = api_key or os.getenv("OSINTKIT_API_KEY")
        # Убедимся, что base_url ведет на правильный путь
        self.base_url = (base_url or os.getenv("OSINTKIT_BASE_URL", "https://api.osintkit.net")).rstrip("/")

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="OsintKit",
            query_types=list(self.SUPPORTED),
            is_paid=True,
            description="Украинский OSINT-сервис (поиск по утечкам и реестрам)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> List[Result]:
        if not self.api_key:
            logger.debug("[OsintKit] OSINTKIT_API_KEY не задан, поиск пропущен")
            return []

        filter_name = self.FILTER_MAP.get(query_type)
        if not filter_name:
            return []

        # Формируем URL: /v1/search
        url = f"{self.base_url}/v1/search"
        
        # Параметры передаются в URL (как в PHP примере)
        params = {
            filter_name: query_value
        }

        headers = {
            "Accept": "application/json",
            "X-API-KEY": self.api_key
        }

        try:
            async with httpx.AsyncClient() as client:
                # ВАЖНО: Используем GET, а не POST!
                resp = await client.get(url, params=params, headers=headers, timeout=20.0)
                
                # Если сервер вернул ошибку, логируем её текст (это спасет при отладке)
                if resp.status_code != 200:
                    logger.error(f"[OsintKit] HTTP {resp.status_code}: {resp.text}")
                    return []
                
                data = resp.json()
                
                # Судя по PHP примеру, данные лежат в ключе 'data'
                records = data.get("data", [])
                if not records:
                    logger.debug(f"[OsintKit] Ничего не найдено по {filter_name}: {query_value}")
                    return []

                results = []
                for record in records:
                    # Формируем строку из всех полей записи для наглядности
                    # (структура 'record' зависит от того, что вернул OsintKit)
                    val_parts = []
                    for key, value in record.items():
                        if value:  # Пропускаем пустые поля
                            val_parts.append(f"{key}: {value}")
                    
                    value_str = " | ".join(val_parts) if val_parts else str(record)

                    results.append(Result(
                        source_name="OsintKit",
                        query_type=query_type,
                        query_value=query_value,
                        field="Запись из базы",
                        value=value_str,
                        confidence=0.85, # OsintKit обычно дает достоверные данные
                        raw=record
                    ))
                return results

        except httpx.TimeoutException:
            logger.warning("[OsintKit] Таймаут запроса")
            return []
        except Exception as e:
            logger.error(f"[OsintKit] Ошибка запроса: {e}")
            return []