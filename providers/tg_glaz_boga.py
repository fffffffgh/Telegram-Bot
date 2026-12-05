import logging
import httpx
from core.provider import SourceProvider
from core.models import QueryType, Result, ProviderMeta

logger = logging.getLogger(__name__)


class TgGlazBogaProvider(SourceProvider):
    """
    Инкапсуляция обращения к Telegram-ботам (через Bot API шлюз).
    Стабильность и статус легальности низкие — подключать осторожно.
    """
    SUPPORTED = {QueryType.PHONE, QueryType.USERNAME, QueryType.PHOTO}

    def __init__(self, bot_token: str | None = None, chat_id: str | None = None):
        self.bot_token = bot_token if (bot_token and bot_token.strip()) else None
        self.chat_id = chat_id if (chat_id and chat_id.strip()) else None

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="TG:GlazBoga",
            query_types=list(self.SUPPORTED),
            is_paid=False,
            description="Промежуточный парсинг Telegram-ботов (phone/user/photo)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.bot_token or not self.chat_id:
            logger.debug("[TG:GlazBoga] Токен/Chat ID не заданы, пропуск")
            return []

        commands = {
            QueryType.PHONE:    f"/phone {query_value}",
            QueryType.USERNAME: f"/user {query_value}",
            QueryType.PHOTO:    f"/photo {query_value}",
        }
        cmd = commands.get(query_type, query_value)

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": cmd}

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, json=payload, timeout=20.0)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.error("[TG:GlazBoga] Ошибка вызова бота: %s", exc)
            return []

        results: list[Result] = []
        raw_text = data.get("result", {}).get("text", "")
        if raw_text:
            for line in raw_text.splitlines():
                line = line.strip()
                if line and not line.startswith(("/", "⏳", "❌")):
                    results.append(Result(
                        source_name="TG:GlazBoga",
                        query_type=query_type,
                        query_value=query_value,
                        field="Ответ бота",
                        value=line,
                        confidence=0.45,
                        raw={"raw_response": raw_text}
                    ))
        return results