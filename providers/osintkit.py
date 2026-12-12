import json
import logging

import httpx

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

logger = logging.getLogger(__name__)


class OsintKitProvider(SourceProvider):
    """
    OsintKit — универсальный REST-агрегатор OSINT (phone / username / email).

    ⚠️ ДОПУЩЕНИЕ О КОНТРАКТЕ: публичной документации хостингового API «OsintKit»
    не существует (одноимённые проекты — только локальные CLI). Ниже — стандартный
    REST-контракт; если ваш реальный API отличается, правьте блоки CONFIG в начале
    класса (URL, TYPE_MAP, заголовки авторизации, _extract_entries).

    Заложенный контракт:
        POST {OSINTKIT_BASE_URL}/search
        Authorization: Bearer {OSINTKIT_API_KEY}   (+ X-API-Key для совместимости)
        Content-Type: application/json
        {"type": "phone|username|email", "query": "<значение>"}

        200 -> {"results": [{"field": ..., "value": ...}, ...]}   # или data/items/records
        401/403 — неверный ключ, 429 — rate limit, 5xx — сбой.

    method="GET" поддерживается как альтернатива (те же type/query в query-строке).
    """

    SUPPORTED = {QueryType.PHONE, QueryType.USERNAME, QueryType.EMAIL}

    # CONFIG: QueryType -> значение поля "type" в запросе
    TYPE_MAP = {
        QueryType.PHONE: "phone",
        QueryType.USERNAME: "username",
        QueryType.EMAIL: "email",
    }

    # CONFIG: ключи ответа, которые могут содержать список записей
    LIST_KEYS = ("results", "items", "records", "matches", "data")
    # CONFIG: служебные ключи ответа, не являющиеся данными
    SERVICE_KEYS = {"status", "success", "error", "found", "count", "message", "query", "type"}

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        path: str = "/search",
        method: str = "POST",
        timeout: float = 15.0,
    ):
        self.api_key = api_key if (api_key and api_key.strip()) else None
        self.base_url = (base_url or "").rstrip("/") or None
        self.path = path
        self.method = method.strip().upper()
        if self.method not in ("GET", "POST"):
            self.method = "POST"
        self.timeout = timeout

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="OsintKit",
            query_types=list(self.SUPPORTED),
            is_paid=bool(self.api_key),
            description="Универсальный OSINT API (phone/username/email; контракт — см. providers/osintkit.py)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.api_key:
            logger.debug("[OsintKit] OSINTKIT_API_KEY не задан, поиск пропущен")
            return []
        if not self.base_url:
            logger.error(
                "[OsintKit] OSINTKIT_BASE_URL не задан — неизвестен адрес вашего API "
                "(см. допущение о контракте в providers/osintkit.py)"
            )
            return []

        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "X-API-Key": self.api_key,          # для API, ожидающих ключ в этом заголовке
        }
        payload = {"type": self.TYPE_MAP[query_type], "query": query_value.strip()}
        url = f"{self.base_url}{self.path}"

        try:
            async with httpx.AsyncClient() as client:
                if self.method == "GET":
                    resp = await client.get(url, params=payload, headers=headers, timeout=self.timeout)
                else:
                    resp = await client.post(url, json=payload, headers=headers, timeout=self.timeout)

                if resp.status_code in (401, 403):
                    logger.error("[OsintKit] HTTP %s — неверный ключ или нет доступа", resp.status_code)
                    return []
                if resp.status_code == 429:
                    logger.warning("[OsintKit] HTTP 429 — превышен rate limit")
                    return []
                resp.raise_for_status()
                data = resp.json()
        except httpx.TimeoutException:
            logger.warning("[OsintKit] Таймаут запроса")
            return []
        except httpx.HTTPStatusError as exc:
            logger.error("[OsintKit] Код ответа HTTP %s", exc.response.status_code)
            return []
        except Exception as exc:
            logger.error("[OsintKit] Ошибка запроса: %s", exc)
            return []

        return self._to_results(data, query_type, query_value)

    # --- Разбор ответа ---

    def _extract_entries(self, data) -> list[dict]:
        """Достаёт записи из ответа независимо от обёртки (results/data/... или плоский dict)."""
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if not isinstance(data, dict):
            return []
        for key in self.LIST_KEYS:
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                return [value]
        # плоский словарь данных без служебных ключей
        flat = {
            k: v for k, v in data.items()
            if k not in self.SERVICE_KEYS and not isinstance(v, (dict, list))
        }
        return [flat] if flat else []

    def _to_results(self, data, query_type: QueryType, query_value: str) -> list[Result]:
        results: list[Result] = []

        def _add(field: str, value) -> None:
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            value = str(value).strip()
            if not value:
                return
            results.append(Result(
                source_name="OsintKit",
                query_type=query_type,
                query_value=query_value,
                field=str(field),
                value=value,
                confidence=0.85,
                raw={"field": str(field), "value": value}
            ))

        for entry in self._extract_entries(data):
            # формат {"field": ..., "value": ...} — одна запись-пара
            if "field" in entry and "value" in entry and len(entry) <= 3:
                _add(entry["field"], entry["value"])
                continue
            # иначе — плоская запись: каждая пара ключ/значение отдельным Result
            for k, v in entry.items():
                if k in self.SERVICE_KEYS or v in (None, ""):
                    continue
                _add(k, v)

        return results
