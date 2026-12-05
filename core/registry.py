from core.provider import SourceProvider
from core.models import QueryType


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