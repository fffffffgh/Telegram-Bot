# core/errors.py
class ProviderError(Exception):
    """Базовая ошибка провайдера."""
    def __init__(self, source: str, message: str):
        self.source = source
        super().__init__(f"[{source}] {message}")


class AuthError(ProviderError):
    """Неверный ключ / токен / 401."""

class RateLimitError(ProviderError):
    """Превышен rate-limit."""

class TransientError(ProviderError):
    """Временный сбой (5xx, timeout) — можно ретраить."""