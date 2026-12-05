from abc import ABC, abstractmethod
from core.models import QueryType, Result, ProviderMeta


class SourceProvider(ABC):
    """Единый асинхронный интерфейс для любого источника данных."""

    @abstractmethod
    def meta(self) -> ProviderMeta:
        pass

    @abstractmethod
    def supports(self, query_type: QueryType) -> bool:
        pass

    @abstractmethod
    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        pass