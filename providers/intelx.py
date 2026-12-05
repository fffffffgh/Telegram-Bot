import asyncio
import logging

import httpx

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

logger = logging.getLogger(__name__)


class IntelXProvider(SourceProvider):
    """
    Intelligence X (https://intelx.io) — утечки, пасты, dark web.

    Протокол асинхронный (документация API):
      1. POST /intelligent/search        -> {id}
      2. GET  /intelligent/search/result -> {status, records}; поллинг пока status in (0, 3)
         статусы: 0 = есть результаты (ещё могут прийти), 1 = финал, 2 = id не найден,
                  3 = результатов ещё нет, 4 = ошибка
      3. GET  /intelligent/search/terminate -> вежливое завершение (поиск тратит кредиты)

    Ключ (X-Key) — вкладка Developer в аккаунте intelx.io.
    Инстансы: 2.intelx.io (paid), free.intelx.io (free), public.intelx.io (без ключа).
    """

    SUPPORTED = {QueryType.PHONE, QueryType.EMAIL, QueryType.USERNAME, QueryType.IP}

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = "https://2.intelx.io",
        max_results: int = 40,
        poll_attempts: int = 6,
        poll_interval: float = 1.5,
    ):
        self.api_key = api_key if (api_key and api_key.strip()) else None
        self.base_url = (base_url or "https://2.intelx.io").rstrip("/")
        self.max_results = min(max(max_results, 1), 1000)
        self.poll_attempts = poll_attempts
        self.poll_interval = poll_interval

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="IntelX",
            query_types=list(self.SUPPORTED),
            is_paid=True,
            description="Intelligence X: утечки, пасты, dark web (асинхронный поиск)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.api_key:
            logger.debug("[IntelX] INTELX_API_KEY не задан, поиск пропущен")
            return []

        headers = {"X-Key": self.api_key, "Content-Type": "application/json"}
        payload = {
            "term": query_value,
            "maxresults": self.max_results,
            "timeout": 0,
            "media": 0,   # все типы медиа
            "sort": 4,    # релевантность
        }

        collected: list[dict] = []
        try:
            async with httpx.AsyncClient() as client:
                # 1. Запуск поиска
                resp = await client.post(
                    f"{self.base_url}/intelligent/search",
                    json=payload, headers=headers, timeout=15.0
                )
                if resp.status_code == 401:
                    logger.error("[IntelX] HTTP 401 — нет доступа к функции/инстансу, проверьте ключ")
                    return []
                if resp.status_code == 402:
                    logger.warning("[IntelX] HTTP 402 — дневные кредиты исчерпаны")
                    return []
                resp.raise_for_status()
                search_id = resp.json().get("id")
                if not search_id:
                    return []

                # 2. Поллинг результатов (дедупликация по systemid)
                seen: set[str] = set()
                for attempt in range(self.poll_attempts):
                    r = await client.get(
                        f"{self.base_url}/intelligent/search/result",
                        params={"id": search_id, "media": 0, "limit": self.max_results},
                        headers={"X-Key": self.api_key},
                        timeout=15.0
                    )
                    r.raise_for_status()
                    data = r.json()
                    status = data.get("status")

                    for rec in data.get("records") or []:
                        if not isinstance(rec, dict):
                            continue
                        sid = str(rec.get("systemid") or rec.get("storageid") or id(rec))
                        if sid not in seen:
                            seen.add(sid)
                            collected.append(rec)

                    # 0/3 = продолжаем; 1/2/4 = стоп
                    if status not in (0, 3):
                        break
                    if len(collected) >= self.max_results:
                        break
                    if attempt < self.poll_attempts - 1:
                        await asyncio.sleep(self.poll_interval)

                # 3. Вежливое завершение поиска (best effort)
                try:
                    await client.get(
                        f"{self.base_url}/intelligent/search/terminate",
                        params={"id": search_id},
                        headers={"X-Key": self.api_key},
                        timeout=5.0
                    )
                except Exception:
                    pass
        except httpx.TimeoutException:
            logger.warning("[IntelX] Таймаут запроса")
        except httpx.HTTPStatusError as exc:
            logger.error("[IntelX] Код ответа HTTP %s", exc.response.status_code)
        except Exception as exc:
            logger.error("[IntelX] Ошибка запроса: %s", exc)

        results: list[Result] = []
        for rec in collected:
            name = str(rec.get("name") or "без имени")
            bucket = rec.get("bucket", "?")
            date = rec.get("date") or rec.get("added") or "?"
            xscore = rec.get("xscore") or 50
            results.append(Result(
                source_name="IntelX",
                query_type=query_type,
                query_value=query_value,
                field=f"IntelX: {name[:80]}",
                value=f"bucket: {bucket} | date: {date} | size: {rec.get('size', '?')} | "
                      f"storageid: {rec.get('storageid', '')}",
                confidence=min(0.5 + xscore / 200.0, 0.9),  # xscore 0..100 -> 0.5..0.9
                raw=rec
            ))
        return results
