import logging
import urllib.parse

import httpx

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

logger = logging.getLogger(__name__)


class LeakCheckProvider(SourceProvider):
    """
    LeakCheck — базы утечек + info-stealer логи (https://docs.leakcheck.io).

    - Pro API v2 (задан LEAKCHECK_API_KEY): полные записи (пароли, телефоны, имена...),
      типы: email / username / phone / hash и др., лимит 3 rps.
    - Public API (ключ пуст): только имена утечек и категории полей (email/username),
      телефон не поддерживается, лимит 1 rps.
    """

    SUPPORTED = {QueryType.PHONE, QueryType.EMAIL, QueryType.USERNAME}

    # QueryType -> search type Pro API v2
    TYPE_MAP = {
        QueryType.PHONE: "phone",
        QueryType.EMAIL: "email",
        QueryType.USERNAME: "username",
    }

    def __init__(self, api_key: str | None = None, limit: int = 100):
        self.api_key = api_key if (api_key and api_key.strip()) else None
        self.limit = min(max(limit, 1), 1000)
        self.pro_base = "https://leakcheck.io/api/v2"
        self.public_base = "https://leakcheck.io/api/public"

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="LeakCheck",
            query_types=list(self.SUPPORTED),
            is_paid=bool(self.api_key),
            description="Утечки + stealer-логи (Pro: полные поля, Public: только источники)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if len(query_value.strip()) < 3:  # ограничение API
            return []
        if self.api_key:
            return await self._search_pro(query_type, query_value)
        return await self._search_public(query_type, query_value)

    # --- Pro API v2: GET /api/v2/query/{query} ---

    async def _search_pro(self, query_type: QueryType, query_value: str) -> list[Result]:
        url = f"{self.pro_base}/query/{urllib.parse.quote(query_value, safe='')}"
        params = {"type": self.TYPE_MAP[query_type], "limit": self.limit}
        headers = {"Accept": "application/json", "X-API-Key": self.api_key}

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, params=params, headers=headers, timeout=15.0)
                resp.raise_for_status()
                data = resp.json()
        except httpx.TimeoutException:
            logger.warning("[LeakCheck] Таймаут запроса (Pro)")
            return []
        except httpx.HTTPStatusError as exc:
            logger.error("[LeakCheck] Код ответа HTTP %s (Pro)", exc.response.status_code)
            return []
        except Exception as exc:
            logger.error("[LeakCheck] Ошибка запроса (Pro): %s", exc)
            return []

        logger.debug("[LeakCheck] Квота аккаунта: %s", data.get("quota"))
        results: list[Result] = []
        for row in data.get("result") or []:
            if not isinstance(row, dict):
                continue
            source = row.get("source") if isinstance(row.get("source"), dict) else {}
            breach = source.get("name") or row.get("name") or "unknown"
            breach_date = (
                source.get("breach_date") or row.get("breach_date")
                or row.get("collected") or ""
            )
            unverified = bool(source.get("unverified") or row.get("unverified"))

            # Служебные ключи не показываем, остальное — как «ключ: значение»
            skip = {"source", "fields", "name", "breach_date",
                    "unverified", "passwordless", "compilation"}
            payload = {k: v for k, v in row.items() if k not in skip and v not in (None, "")}
            value = " | ".join(f"{k}: {v}" for k, v in payload.items()) or f"запись из {breach}"

            results.append(Result(
                source_name="LeakCheck",
                query_type=query_type,
                query_value=query_value,
                field=f"Утечка: {breach}" + (f" ({breach_date})" if breach_date else ""),
                value=value,
                confidence=0.75 if unverified else 0.90,
                raw=row
            ))
        return results

    # --- Public API: GET /api/public?check={query} (только email/username) ---

    async def _search_public(self, query_type: QueryType, query_value: str) -> list[Result]:
        if query_type == QueryType.PHONE:
            logger.debug("[LeakCheck] Public API не ищет по телефону (нужен Pro-ключ), пропуск")
            return []

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    self.public_base,
                    params={"check": query_value},
                    headers={"Accept": "application/json"},
                    timeout=15.0
                )
                resp.raise_for_status()
                data = resp.json()
        except httpx.TimeoutException:
            logger.warning("[LeakCheck] Таймаут запроса (Public)")
            return []
        except httpx.HTTPStatusError as exc:
            logger.error("[LeakCheck] Код ответа HTTP %s (Public)", exc.response.status_code)
            return []
        except Exception as exc:
            logger.error("[LeakCheck] Ошибка запроса (Public): %s", exc)
            return []

        fields = ", ".join(data.get("fields") or []) or "нет данных"
        results: list[Result] = []
        for src in data.get("sources") or []:
            if not isinstance(src, dict):
                continue
            results.append(Result(
                source_name="LeakCheck",
                query_type=query_type,
                query_value=query_value,
                field=f"Утечка: {src.get('name', '?')}",
                value=f"Дата: {src.get('date', '?')} | Раскрытые поля: {fields}",
                confidence=0.65,
                raw=src
            ))
        return results
