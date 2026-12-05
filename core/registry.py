import logging

from core.provider import SourceProvider
from core.models import QueryType

logger = logging.getLogger(__name__)


class SourceRegistry:
    def __init__(self):
        self._providers: dict[str, SourceProvider] = {}
        self._enabled: set[str] = set()

    def register(self, provider: SourceProvider, enabled: bool = True) -> None:
        name = provider.meta().name
        self._providers[name] = provider
        if enabled:
            self._enabled.add(name)

    def is_enabled(self, name: str) -> bool:
        return name in self._enabled

    def toggle(self, name: str) -> bool:
        """Переключает статус источника (Вкл/Выкл) на лету."""
        if name in self._enabled:
            self._enabled.remove(name)
            return False
        self._enabled.add(name)
        return True

    def get_all_providers(self) -> dict[str, SourceProvider]:
        return self._providers

    def providers_for(self, query_type: QueryType) -> list[SourceProvider]:
        return [
            p for name, p in self._providers.items()
            if name in self._enabled and p.supports(query_type)
        ]

    async def start_all(self) -> None:
        """Вызывает lifecycle-хук start() у активных провайдеров. Ошибки не фатальны."""
        for name, provider in self._providers.items():
            if name not in self._enabled:
                continue
            try:
                await provider.start()
            except Exception as exc:
                logger.error("[%s] Ошибка start(): %s", name, exc, exc_info=True)

    async def stop_all(self) -> None:
        """Корректно останавливает все провайдеры (включая выключенные)."""
        for name, provider in self._providers.items():
            try:
                await provider.stop()
            except Exception as exc:
                logger.error("[%s] Ошибка stop(): %s", name, exc, exc_info=True)
