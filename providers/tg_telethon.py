import asyncio
import logging

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

logger = logging.getLogger(__name__)


class TgTelethonProvider(SourceProvider):
    """
    Парсинг Telegram-каналов через Telethon (MTProto, user-сессия).

    - USERNAME: карточка профиля (id, @username, ФИО, телефон если виден, bio)
      + упоминания в каналах из TG_PARSER_CHANNELS;
    - PHONE / EMAIL: полнотекстовый поиск сообщений по каналам (серверный search Telegram).

    Требуется одноразовая авторизация сессии (создаёт файл <session>.session —
    НЕ коммитить в git!):  python -m providers.tg_telethon
    """

    SUPPORTED = {QueryType.PHONE, QueryType.EMAIL, QueryType.USERNAME}

    def __init__(
        self,
        api_id: int | str | None = None,
        api_hash: str | None = None,
        session_name: str = "osint_tg_session",
        channels: list[str] | None = None,
        max_messages: int = 50,
        channel_timeout: float = 8.0,
    ):
        self.api_id = self._parse_api_id(api_id)
        self.api_hash = api_hash if (api_hash and api_hash.strip()) else None
        self.session_name = (session_name or "osint_tg_session").strip()

        self.channels: list[str] = []
        for ch in (channels or []):
            c = ch.strip()
            if not c:
                continue
            for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
                c = c.replace(prefix, "")
            self.channels.append(c.lstrip("@"))

        self.max_messages = max_messages
        self.channel_timeout = channel_timeout

        self._client = None          # telethon.TeleTelegramClient (lazy import)
        self._lock = asyncio.Lock()

    @staticmethod
    def _parse_api_id(value) -> int | None:
        try:
            v = int(str(value).strip())
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    def meta(self) -> ProviderMeta:
        ch_list = ", ".join("@" + c for c in self.channels) or "список пуст (TG_PARSER_CHANNELS)"
        return ProviderMeta(
            name="TG:Telethon",
            query_types=list(self.SUPPORTED),
            is_paid=False,
            description=f"Парсинг Telegram-каналов через user-сессию: {ch_list}"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    # --- Жизненный цикл (хуки SourceProvider) ---

    async def start(self) -> None:
        await self._ensure_connected()

    async def stop(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception as exc:
                logger.warning("[TG:Telethon] Ошибка disconnect(): %s", exc)
            self._client = None

    async def _ensure_connected(self) -> bool:
        """Ленивое подключение: работает и при hot-toggle через SourceRegistry."""
        if self._client is not None and self._client.is_connected():
            return True
        if not self.api_id or not self.api_hash:
            logger.debug("[TG:Telethon] TG_API_ID / TG_API_HASH не заданы — источник пропущен")
            return False

        async with self._lock:
            if self._client is not None and self._client.is_connected():
                return True
            try:
                from telethon import TelegramClient
            except ImportError:
                logger.error("[TG:Telethon] Пакет telethon не установлен (pip install telethon)")
                return False
            try:
                client = TelegramClient(self.session_name, self.api_id, self.api_hash)
                await client.connect()
                if not await client.is_user_authorized():
                    logger.warning(
                        "[TG:Telethon] Сессия '%s' не авторизована. Выполните одноразовый вход: "
                        "python -m providers.tg_telethon", self.session_name
                    )
                    await client.disconnect()
                    return False
                self._client = client
                return True
            except Exception as exc:
                logger.error("[TG:Telethon] Не удалось подключиться: %s", exc)
                self._client = None
                return False

    # --- Поиск ---

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not await self._ensure_connected():
            return []

        results: list[Result] = []
        if query_type == QueryType.USERNAME:
            results.extend(await self._search_profile(query_value))
        results.extend(await self._search_channels(query_type, query_value))
        return results

    async def _search_profile(self, query_value: str) -> list[Result]:
        """Карточка профиля Telegram по @username."""
        username = query_value.lstrip("@")
        try:
            from telethon.tl.functions.users import GetFullUserRequest
            entity = await self._client.get_entity(username)
            full = await self._client(GetFullUserRequest(entity))
        except Exception as exc:
            logger.info("[TG:Telethon] Профиль @%s не найден: %s", username, exc)
            return []

        def _res(field: str, value: str, confidence: float) -> Result:
            return Result(
                source_name="TG:Telethon",
                query_type=QueryType.USERNAME,
                query_value=query_value,
                field=field,
                value=value,
                confidence=confidence,
                raw={"id": getattr(entity, "id", None)}
            )

        results: list[Result] = [_res("Telegram ID", str(entity.id), 0.90)]
        if getattr(entity, "username", None):
            results.append(_res("Username", "@" + entity.username, 0.90))
        name = " ".join(
            filter(None, [getattr(entity, "first_name", ""), getattr(entity, "last_name", "")])
        ).strip()
        if name:
            results.append(_res("Имя", name, 0.85))
        phone = getattr(entity, "phone", None)
        if phone:  # виден только при открытой настройке приватности
            results.append(_res("Телефон (из профиля)", "+" + str(phone), 0.95))
        about = getattr(full.full_user, "about", "") or ""
        if about:
            results.append(_res("Bio", about, 0.75))
        return results

    async def _search_channels(self, query_type: QueryType, query_value: str) -> list[Result]:
        """Полнотекстовый поиск упоминаний по каждому каналу (с per-channel таймаутом)."""
        if not self.channels:
            logger.debug("[TG:Telethon] TG_PARSER_CHANNELS пуст — поиск по каналам пропущен")
            return []

        results: list[Result] = []
        for channel in self.channels:
            try:
                found = await asyncio.wait_for(
                    self._scan_channel(channel, query_type, query_value),
                    timeout=self.channel_timeout
                )
                results.extend(found)
            except asyncio.TimeoutError:
                logger.warning(
                    "[TG:Telethon] Таймаут по каналу @%s (>%s с)", channel, self.channel_timeout
                )
            except Exception as exc:
                logger.warning("[TG:Telethon] Ошибка канала @%s: %s", channel, exc)
        return results

    async def _scan_channel(self, channel: str, query_type: QueryType, query_value: str) -> list[Result]:
        results: list[Result] = []
        entity = await self._client.get_entity(channel)
        async for msg in self._client.iter_messages(entity, search=query_value, limit=self.max_messages):
            text = (msg.message or "").strip()
            if not text:
                continue
            date = msg.date.strftime("%Y-%m-%d %H:%M") if msg.date else "?"
            results.append(Result(
                source_name="TG:Telethon",
                query_type=query_type,
                query_value=query_value,
                field=f"Упоминание в @{channel}",
                value=f"[{date}] {text[:300]}",
                confidence=0.60,
                raw={"channel": channel, "message_id": msg.id}
            ))
        return results


if __name__ == "__main__":
    # Одноразовый вход для создания .session-файла:  python -m providers.tg_telethon
    import os
    from dotenv import load_dotenv
    from telethon import TelegramClient

    load_dotenv()

    async def _login():
        api_id = int(os.getenv("TG_API_ID", "0"))
        api_hash = os.getenv("TG_API_HASH", "")
        session = os.getenv("TG_SESSION_NAME", "osint_tg_session")
        if not api_id or not api_hash:
            print("Заполните TG_API_ID и TG_API_HASH в .env")
            return
        async with TelegramClient(session, api_id, api_hash) as client:
            if await client.is_user_authorized():
                print(f"Сессия '{session}' уже авторизована.")
            else:
                await client.start()  # запросит телефон и код подтверждения
                print(f"Сессия '{session}' создана и авторизована. Файл не коммитить в git!")

    asyncio.run(_login())
