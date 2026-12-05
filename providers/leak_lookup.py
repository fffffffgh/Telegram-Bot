import logging
import httpx
from core.provider import SourceProvider
from core.models import QueryType, Result, ProviderMeta

logger = logging.getLogger(__name__)


class LeakLookupProvider(SourceProvider):
    SUPPORTED = {QueryType.EMAIL, QueryType.PHONE, QueryType.USERNAME}

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key if (api_key and api_key.strip()) else None
        self.base_url = "https://leak-lookup.com/api/search"

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="Leak-Lookup",
            query_types=list(self.SUPPORTED),
            is_paid=bool(self.api_key),
            description="Базы утечек (Free: имена баз, Paid: полные поля)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        data = {
            "key": self.api_key or "public",
            "type": query_type.value,
            "query": query_value
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(self.base_url, data=data, timeout=12.0)
                resp.raise_for_status()
                res_json = resp.json()
        except httpx.TimeoutException:
            logger.warning("[Leak-Lookup] Таймаут соединения")
            return []
        except httpx.HTTPStatusError as exc:
            logger.error("[Leak-Lookup] Код ответа HTTP %s", exc.response.status_code)
            return []
        except Exception as exc:
            logger.error("[Leak-Lookup] Ошибка запроса: %s", exc)
            return []

        results: list[Result] = []
        if res_json.get("error") == "false" and "message" in res_json:
            raw_msg = res_json["message"]
            if isinstance(raw_msg, list):
                for leak_name in raw_msg:
                    results.append(Result(
                        source_name="Leak-Lookup",
                        query_type=query_type,
                        query_value=query_value,
                        field="Утечка в базе",
                        value=str(leak_name),
                        confidence=0.65 if not self.api_key else 0.85,
                        raw={"leak": leak_name}
                    ))
            elif isinstance(raw_msg, dict):
                for leak_name, records in raw_msg.items():
                    results.append(Result(
                        source_name="Leak-Lookup",
                        query_type=query_type,
                        query_value=query_value,
                        field=f"База: {leak_name}",
                        value=str(records),
                        confidence=0.90,
                        raw={"leak": leak_name, "records": records}
                    ))
        return results