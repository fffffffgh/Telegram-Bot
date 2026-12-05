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

    # --- Необязательный жизненный цикл (additive: default no-op) ---
    # Долгоживущие источники (Telethon-сессии и т.п.) переопределяют эти хуки.
    # Существующие HTTP-провайдеры работают без единой правки.

    async def start(self) -> None:
        """Инициализация долгоживущих ресурсов (соединение, сессия). По умолчанию — no-op."""
        pass

    async def stop(self) -> None:
        """Освобождение ресурсов при остановке. По умолчанию — no-op."""
        pass