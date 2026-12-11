import json
import logging
import re

import httpx

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

# BeautifulSoup — мягкая зависимость: без неё бот работает, просто без этого источника
try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None

logger = logging.getLogger(__name__)


class UsPhonebookProvider(SourceProvider):
    """
    USPhoneBook (usphonebook.com) — обратный поиск по номеру телефона (США).

    Прямые запросы блокируются Cloudflare (403), поэтому идём через scraping-прокси
    Scrape.do (https://scrape.do): ключ — ENV SCRAPEDO_TOKEN.
    Запрос: GET https://api.scrape.do/?token=...&url=<usphonebook URL>&geoCode=us

    Данные агрегатора могут быть устаревшими — confidence 0.7.
    Используйте только для легитимных расследований (ToS сайта и законы вашей юрисдикции).
    """

    SUPPORTED = {QueryType.PHONE}

    # Ключи, которые ищем в блоках .extra-info-item (Carrier, Line Type, City, State и т.д.)
    INFO_KEYS = ("Carrier", "Line Type", "City", "State", "ZIP", "County", "Time Zone", "Address")

    def __init__(
        self,
        scrape_token: str | None = None,
        api_url: str = "https://api.scrape.do/",
        base_url: str = "https://www.usphonebook.com",
        geo_code: str = "us",
    ):
        self.scrape_token = scrape_token if (scrape_token and scrape_token.strip()) else None
        self.api_url = api_url
        self.base_url = base_url.rstrip("/")
        self.geo_code = geo_code

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="USPhoneBook",
            query_types=list(self.SUPPORTED),
            is_paid=bool(self.scrape_token),   # сам сайт бесплатный, но Scrape.do — по кредитам
            description="Обратный поиск по номеру США (Cloudflare-обход через Scrape.do)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    # --- Форматирование номера ---

    @staticmethod
    def _format_number(query_value: str) -> str | None:
        """'+1 (202) 555-1234' -> '202-555-1234'. Только США: ровно 10 цифр (без +1)."""
        digits = re.sub(r"\D", "", query_value)
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]          # междугородный '1' США
        if len(digits) != 10:
            return None
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"

    # --- Поиск ---

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.scrape_token:
            logger.debug("[USPhoneBook] SCRAPEDO_TOKEN не задан, поиск пропущен")
            return []
        if BeautifulSoup is None:
            logger.error("[USPhoneBook] beautifulsoup4 не установлен (pip install beautifulsoup4)")
            return []

        slug = self._format_number(query_value)
        if not slug:
            logger.debug("[USPhoneBook] Номер не в формате США (10 цифр): %s", query_value)
            return []

        target_url = f"{self.base_url}/{slug}"   # https://www.usphonebook.com/{area}-{prefix}-{line}
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    self.api_url,
                    params={
                        "token": self.scrape_token,
                        "url": target_url,
                        "geoCode": self.geo_code,
                    },
                    timeout=25.0
                )
                resp.raise_for_status()
                html = resp.text
        except httpx.TimeoutException:
            logger.warning("[USPhoneBook] Таймаут запроса")
            return []
        except httpx.HTTPStatusError as exc:
            logger.error("[USPhoneBook] Код ответа HTTP %s", exc.response.status_code)
            return []
        except Exception as exc:
            logger.error("[USPhoneBook] Ошибка запроса: %s", exc)
            return []

        return self._parse(html, query_value)

    # --- Парсинг HTML ---

    def _parse(self, html: str, query_value: str) -> list[Result]:
        soup = BeautifulSoup(html, "html.parser")
        results: list[Result] = []

        def _add(field: str, value: str) -> None:
            value = value.strip()
            if not value:
                return
            results.append(Result(
                source_name="USPhoneBook",
                query_type=QueryType.PHONE,
                query_value=query_value,
                field=field,
                value=value,
                confidence=0.7,   # данные агрегатора могут быть устаревшими
                raw={"field": field, "value": value}
            ))

        # 1) Имя владельца из JSON-LD (<script type="application/ld+json">)
        for name in self._person_names(soup):
            _add("Владелец (JSON-LD)", name)

        # 2) Carrier / Line Type / City / State из блоков .extra-info-item
        keys_alt = "|".join(map(re.escape, self.INFO_KEYS))
        # один блок = одна пара «Ключ: значение», но на всякий случай ищем все пары в тексте
        pair_re = re.compile(
            rf"({keys_alt})\s*:?\s*(.+?)(?=\s+(?:{keys_alt})\b|$)", re.IGNORECASE
        )
        for item in soup.select(".extra-info-item"):
            text = " ".join(item.stripped_strings)
            if not text:
                continue
            found = False
            for m in pair_re.finditer(text):
                _add(m.group(1), m.group(2))
                found = True
            # незнакомый ключ (например «Full Name») — вытащим как «Ключ: значение»
            if not found and ":" in text:
                key, _, val = text.partition(":")
                if key.strip() and val.strip():
                    _add(key.strip(), val.strip())

        return results

    # --- JSON-LD ---

    @classmethod
    def _person_names(cls, soup) -> list[str]:
        """Имена владельцев из JSON-LD-разметки."""
        names: list[str] = []
        for script in soup.select('script[type="application/ld+json"]'):
            raw = (script.string or script.get_text() or "").strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (ValueError, TypeError):
                continue
            for node in cls._walk(data):
                ntype = node.get("@type")
                ntype = " ".join(ntype) if isinstance(ntype, list) else str(ntype or "")
                if ntype.lower() == "person":
                    name = str(node.get("name") or "").strip()
                    if name and name not in names:
                        names.append(name)
        return names

    @staticmethod
    def _walk(node):
        """Рекурсивный обход JSON-LD (структура бывает вложенной, @graph и т.п.)."""
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from UsPhonebookProvider._walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from UsPhonebookProvider._walk(value)
