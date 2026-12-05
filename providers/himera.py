import logging
import httpx
from core.provider import SourceProvider
from core.models import QueryType, Result, ProviderMeta

logger = logging.getLogger(__name__)


class HimeraProvider(SourceProvider):
    SUPPORTED = {QueryType.PHONE, QueryType.EMAIL, QueryType.USERNAME, QueryType.ADDRESS}

    ENDPOINTS = {
        QueryType.PHONE:    "/closed-data/getFioDobsByPhone",
        QueryType.EMAIL:    "/closed-data/getPhoneByEmail",
        QueryType.USERNAME: "/closed-data/getDataByUsername",
        QueryType.ADDRESS:  "/closed-data/getFioByAddress",
    }

    def __init__(self, api_key: str | None = None, base_url: str = "https://api.himera-search.com"):
        self.api_key = api_key if (api_key and api_key.strip()) else None
        self.base_url = base_url.rstrip("/")

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="Himera Search",
            query_types=list(self.SUPPORTED),
            is_paid=True,
            description="Поиск данных по РФ/СНГ (ФИО, телефоны, адреса)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.api_key:
            logger.debug("[Himera] Ключ отсутствует, поиск пропущен")
            return []

        path = self.ENDPOINTS.get(query_type)
        if not path:
            return []

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        payload = {"value": query_value}

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"{self.base_url}{path}",
                    json=payload,
                    headers=headers,
                    timeout=15.0
                )
                resp.raise_for_status()
                data = resp.json()
        except httpx.TimeoutException:
            logger.warning("[Himera] Таймаут запроса")
            return []
        except httpx.HTTPStatusError as exc:
            logger.error("[Himera] Код ответа HTTP %s: %s", exc.response.status_code, exc.response.text)
            return []
        except Exception as exc:
            logger.error("[Himera] Ошибка запроса: %s", exc)
            return []

        results: list[Result] = []
        raw_results = data.get("results") or data.get("data") or []
        for item in raw_results:
            if isinstance(item, dict):
                for k, v in item.items():
                    results.append(Result(
                        source_name="Himera Search",
                        query_type=query_type,
                        query_value=query_value,
                        field=str(k),
                        value=str(v),
                        confidence=0.80,
                        raw=item
                    ))
            else:
                results.append(Result(
                    source_name="Himera Search",
                    query_type=query_type,
                    query_value=query_value,
                    field="Запись",
                    value=str(item),
                    confidence=0.75,
                    raw={"raw": item}
                ))
        return results