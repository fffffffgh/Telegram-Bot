import asyncio
import logging
from core.registry import SourceRegistry
from core.models import QueryType, Result

logger = logging.getLogger(__name__)


class SearchOrchestrator:
    def __init__(self, registry: SourceRegistry, timeout: float = 20.0):
        self.registry = registry
        self.timeout = timeout

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        providers = self.registry.providers_for(query_type)
        if not providers:
            logger.info("Нет активных провайдеров для типа: %s", query_type.value)
            return []

        async def _safe_search(provider) -> list[Result]:
            name = provider.meta().name
            try:
                return await asyncio.wait_for(
                    provider.search(query_type, query_value),
                    timeout=self.timeout
                )
            except asyncio.TimeoutError:
                logger.warning("[%s] Превышен таймаут (%s с)", name, self.timeout)
                return []
            except Exception as exc:
                logger.error("[%s] Необработанная ошибка поиска: %s", name, exc, exc_info=True)
                return []

        tasks = [_safe_search(p) for p in providers]
        responses = await asyncio.gather(*tasks)

        flat_results: list[Result] = []
        for r in responses:
            flat_results.extend(r)

        flat_results.sort(key=lambda x: x.confidence, reverse=True)
        return flat_results