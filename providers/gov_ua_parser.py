"""
providers/gov_ua_parser.py — GOV:UA: парсинг украинских открытых источников.

Цель: data.gov.ua, me.gov.ua, ehealth.gov.ua и другие *.gov.ua, защищённые
Cloudflare/reCAPTCHA, где прямые запросы через обычный httpx блокируются.

Двухуровневая логика получения страницы (как в ТЗ):

  Уровень 1 (быстрый): http-tls — drop-in замена requests/httpx.
      GET c impersonate="chrome" (байтовый TLS/JA3-JA4 фингерпринт Chrome,
      HTTP/2 pseudo-headers). Принимаем страницу, если:
          статус == 200
          и в HTML нет признаков капчи ("turnstile", "recaptcha", "challenge")
          и resp.challenge is None (встроенный детектор антибот-интерстишлов
          http-tls: cloudflare/ddos-guard/datadome/...).

  Уровень 2 (если уровень 1 заблокирован — 403/капча): pylcaptcha.
      Класс BrowserHTTP поднимает скрытый браузер (Patchright), проходит
      проверку (browser=True => решение капчи при загрузке) и возвращает HTML.

Парсинг отделён от транспорта: базовый класс SiteParser задаёт контракт
    build_url(query_type, query_value) -> str
    parse_html(html, query_type, query_value) -> list[Result]
каждый домен реализует свой наследник (у сайтов разная структура).

Ошибка: если оба уровня не сработали — логируем ошибку и возвращаем [].

Зависимости:
    pip install http-tls        # уровень 1 (базовый, лёгкий)
    pip install pylcaptcha      # уровень 2 (тяжёлые deps: patchright, torch,
                                #   ultralytics, camoufox — ставится по желанию)
    Без pylcaptcha провайдер живёт на уровне 1, а при блоке честно пишет в лог.

Окружение (.env):
    GOVUA_SITES=data.gov.ua,me.gov.ua   # какие домены включить (пусто = выкл)
    GOVUA_HEADLESS=1                    # скрытый браузер без окна (1/0)
    GOVUA_IMPERSONATE=chrome            # пресет http-tls
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
from abc import ABC, abstractmethod
from typing import Optional
from urllib.parse import quote_plus, urljoin

from bs4 import BeautifulSoup

from core.models import QueryType, Result, ProviderMeta
from core.provider import SourceProvider

logger = logging.getLogger(__name__)

# Признаки капчи / антибот-страницы в HTML (Cloudflare Turnstile, Google
# reCAPTCHA, JS-challenge «Just a moment...» / challenge-platform).
CAPTCHA_MARKERS: tuple[str, ...] = ("turnstile", "recaptcha", "challenge")


def _has_captcha(html: str) -> bool:
    """Есть ли в HTML признаки капчи (первые 300К символов достаточно)."""
    low = html[:300_000].lower()
    return any(marker in low for marker in CAPTCHA_MARKERS)


def _response_status(resp) -> Optional[int]:
    """HTTP-статус из http-tls (.status_code) или playwright (.status)."""
    for attr in ("status_code", "status"):
        value = getattr(resp, attr, None)
        if isinstance(value, int):
            return value
    return None


async def _response_text(resp) -> str:
    """
    Универсальное чтение тела ответа:
      * http-tls / curl_cffi Response  -> свойство .text (str);
      * playwright Response (browser=True) -> async-метод .text().
    """
    text = getattr(resp, "text", None)
    try:
        if callable(text):
            text = await text()
        elif inspect.isawaitable(text):
            text = await text
    except Exception as exc:  # noqa: BLE001 — тело может быть закрыто/не отдано
        logger.debug("[GOV:UA] не удалось прочитать тело ответа: %s", exc)
        return ""
    return text or ""


# --------------------------------------------------------------------------- #
# Базовый класс парсера одного домена
# --------------------------------------------------------------------------- #

class SiteParser(ABC):
    """
    Контракт парсера одного сайта: сборка URL поиска + разбор HTML в Result.

    Наследник определяет:
      domain   — домен (ключ реестра),
      SUPPORTED — какие QueryType умеет,
      build_url() — куда отправлять запрос,
      parse_html() — как извлечь совпадения из HTML.
    """

    domain: str = ""
    title: str = ""
    SUPPORTED: set[QueryType] = set()

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    @abstractmethod
    def build_url(self, query_type: QueryType, query_value: str) -> str:
        """Страница поиска сайта для значения запроса."""

    @abstractmethod
    def parse_html(self, html: str, query_type: QueryType, query_value: str) -> list[Result]:
        """Разбор HTML -> список Result (пусто = совпадений нет)."""


# --------------------------------------------------------------------------- #
# Пример №1: data.gov.ua (CKAN-портал открытых данных)
# --------------------------------------------------------------------------- #

class DataGovUaParser(SiteParser):
    """
    data.gov.ua — единый государственный веб-портал открытых данных (CKAN).

    Поиск:  https://data.gov.ua/dataset/?q=<запрос>   (&page=N — пагинация)
    Выдача: карточки наборов данных — заголовок в <h2><a href="/dataset/...">
    и описание-абзац рядом; ссылки форматов (XLSX/PDF/...) ведут на тот же
    URL набора, поэтому дедуплицируем по href (первая ссылка = заголовок).
    """

    domain = "data.gov.ua"
    title = "data.gov.ua — портал відкритих даних"
    SUPPORTED = {QueryType.EMAIL, QueryType.PHONE, QueryType.USERNAME, QueryType.IP}
    BASE = "https://data.gov.ua"
    MAX_RESULTS = 10

    def build_url(self, query_type: QueryType, query_value: str) -> str:
        return f"{self.BASE}/dataset/?q={quote_plus(query_value.strip())}"

    def parse_html(self, html: str, query_type: QueryType, query_value: str) -> list[Result]:
        soup = BeautifulSoup(html, "html.parser")
        needle = query_value.strip().lstrip("@").lower()
        results: list[Result] = []
        seen: set[str] = set()

        # --- 1. Карточки наборов данных ---
        for anchor in soup.select('a[href*="/dataset/"]'):
            href = (anchor.get("href") or "").strip()
            # страница поиска (/dataset/?q=...) и пустой /dataset/ — не наборы
            if "/dataset/?" in href or href.rstrip("/").endswith("/dataset"):
                continue
            url = urljoin(self.BASE, href)
            if url in seen:
                continue        # ссылки форматов дублируют URL набора
            title_text = anchor.get_text(" ", strip=True)
            if not title_text:
                continue

            snippet = self._snippet(anchor)
            seen.add(url)

            # совпадение запроса в заголовке/описании = сильный сигнал
            hit = bool(needle) and needle in f"{title_text} {snippet}".lower()
            value = f"{snippet} | {url}" if snippet else url
            results.append(Result(
                source_name="GOV:UA:data.gov.ua",
                query_type=query_type,
                query_value=query_value,
                field=f"Набір даних: {title_text}",
                value=value,
                confidence=0.75 if hit else 0.6,
                raw={"url": url, "title": title_text, "snippet": snippet},
            ))
            if len(results) >= self.MAX_RESULTS:
                break

        # --- 2. Запасной вариант: прямое вхождение запроса в текст страницы ---
        # (сработает, если разметка карточек изменится). get_text() не берёт
        # атрибуты, поэтому отражённый запрос из <input value=...> не считается;
        # эхо-строка «... знайдено за запитом \"X\"» отсекается по слову «запит».
        if not results and needle:
            text = soup.get_text(" ", strip=True)
            idx = self._find_outside_echo(text, needle)
            if idx >= 0:
                results.append(Result(
                    source_name="GOV:UA:data.gov.ua",
                    query_type=query_type,
                    query_value=query_value,
                    field="Збіг у тексті сторінки",
                    value=text[max(0, idx - 100): idx + 160],
                    confidence=0.5,
                    raw={"url": self.build_url(query_type, query_value)},
                ))
        return results

    # --- вспомогательные ---

    @staticmethod
    def _snippet(anchor) -> str:
        """Описание набора: первый <p> в ближайшем блоке-родителе (не заголовок)."""
        node = anchor
        for _ in range(6):
            node = node.parent
            if node is None or not getattr(node, "name", None):
                return ""
            if node.name not in ("article", "li", "div", "section", "main"):
                continue
            for p in node.find_all("p", limit=5):
                # описание не должно быть самим заголовком-ссылкой
                if any(a is anchor for a in p.find_all("a")):
                    continue
                text = p.get_text(" ", strip=True)
                if text:
                    return text
        return ""

    @staticmethod
    def _find_outside_echo(text: str, needle: str) -> int:
        """Индекс вхождения запроса вне строк-эхо («... за запитом \"X\"»)."""
        start = 0
        while True:
            idx = text.lower().find(needle, start)
            if idx < 0:
                return -1
            window = text[max(0, idx - 80): idx + len(needle) + 80].lower()
            if not any(w in window for w in ("запит", "query", "пошук")):
                return idx
            start = idx + len(needle)


# --------------------------------------------------------------------------- #
# Реестр доменов: сюда добавляйте новые сайты
# --------------------------------------------------------------------------- #

PARSER_REGISTRY: dict[str, type[SiteParser]] = {
    DataGovUaParser.domain: DataGovUaParser,
    # Пример добавления нового домена (нужен свой наследник SiteParser):
    #   "me.gov.ua": MeGovUaParser,
    #   "ehealth.gov.ua": EhealthGovUaParser,
}


# --------------------------------------------------------------------------- #
# Провайдер (интерфейс SourceProvider)
# --------------------------------------------------------------------------- #

class GovUaParserProvider(SourceProvider):
    """
    GOV:UA — украинские открытые источники под Cloudflare/reCAPTCHA.

    search() для каждого подключённого домена:
        Уровень 1: http-tls GET impersonate="chrome"  (поток, не блокирует loop)
        Уровень 2: pylcaptcha.BrowserHTTP             (скрытый браузер)
        парсинг HTML через SiteParser.parse_html()
    Оба уровня не сработали -> ошибка в лог, по сайту [].
    """

    def __init__(
        self,
        sites: Optional[list[str]] = None,
        timeout: float = 15.0,            # уровень 1, сек
        browser_timeout: float = 25.0,    # уровень 2, сек — держите меньше
                                          # таймаута SearchOrchestrator (30 с)
        headless: bool = True,            # скрытый браузер без окна
        impersonate: str = "chrome",      # пресет http-tls
    ):
        self.timeout = timeout
        self.browser_timeout = browser_timeout
        self.headless = headless
        self.impersonate = impersonate

        if sites is None:
            self.parsers: list[SiteParser] = [cls() for cls in PARSER_REGISTRY.values()]
        else:
            self.parsers = []
            for raw in sites:
                key = (raw or "").strip().lower()
                if not key:
                    continue
                cls = PARSER_REGISTRY.get(key)
                if cls is None:
                    logger.warning(
                        "[GOV:UA] нет парсера для домена %r (зарегистрированы: %s)",
                        key, ", ".join(PARSER_REGISTRY) or "-",
                    )
                else:
                    self.parsers.append(cls())

    # --- метаданные ---

    def meta(self) -> ProviderMeta:
        domains = ", ".join(p.domain for p in self.parsers) or "нет сайтов"
        types = sorted({t.value for p in self.parsers for t in p.SUPPORTED})
        return ProviderMeta(
            name="GOV:UA",
            query_types=[QueryType(t) for t in types],
            is_paid=False,
            description=f"Українські відкриті джерела ({domains}); "
                        f"Cloudflare: http-tls + pylcaptcha",
        )

    def supports(self, query_type: QueryType) -> bool:
        return any(p.supports(query_type) for p in self.parsers)

    # --- поиск ---

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        value = (query_value or "").strip()
        if not value:
            return []

        results: list[Result] = []
        for parser in self.parsers:
            if not parser.supports(query_type):
                continue

            url = parser.build_url(query_type, value)
            html = await self._fetch(url, parser.domain)
            if html is None:
                # оба уровня не сработали — ошибка уже залогирована, идём дальше
                continue

            try:
                found = parser.parse_html(html, query_type, value)
            except Exception as exc:  # noqa: BLE001 — битый HTML не должен ронять бота
                logger.error(
                    "[GOV:UA:%s] ошибка парсинга: %s: %s",
                    parser.domain, type(exc).__name__, exc, exc_info=True,
                )
                continue

            logger.info(
                "[GOV:UA:%s] запрос %r -> %d совпадений",
                parser.domain, value, len(found),
            )
            results.extend(found)

        return results

    # --- два уровня получения страницы ---

    async def _fetch(self, url: str, domain: str) -> Optional[str]:
        """
        Уровень 1 (http-tls) -> при блоке уровень 2 (pylcaptcha).
        Возвращает HTML или None, если оба уровня не сработали.
        """
        # ---------- Уровень 1: быстрый GET с имперсонацией Chrome ----------
        try:
            resp = await asyncio.to_thread(self._level1_get, url)
            status = _response_status(resp)
            html = str(getattr(resp, "text", "") or "")
            challenge = getattr(resp, "challenge", None)   # "cloudflare" | ... | None

            if status == 200 and not _has_captcha(html) and not challenge:
                return html

            logger.info(
                "[GOV:UA:%s] уровень 1 заблокирован: HTTP %s, challenge=%s, капча=%s "
                "-> уровень 2",
                domain, status, challenge, _has_captcha(html),
            )
        except ImportError as exc:
            logger.warning(
                "[GOV:UA] http-tls не установлен (pip install http-tls): %s "
                "-> сразу уровень 2", exc,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[GOV:UA:%s] уровень 1: %s: %s -> уровень 2",
                domain, type(exc).__name__, exc,
            )

        # ---------- Уровень 2: скрытый браузер через pylcaptcha ----------
        try:
            html = await asyncio.wait_for(
                self._level2_get(url), timeout=self.browser_timeout,
            )
            if html and not _has_captcha(html):
                logger.info(
                    "[GOV:UA:%s] уровень 2: страница получена через скрытый браузер",
                    domain,
                )
                return html
            logger.error(
                "[GOV:UA:%s] уровень 2 не сработал: %s",
                domain, "пустой ответ" if not html else "в HTML остались признаки капчи",
            )
        except asyncio.TimeoutError:
            logger.error(
                "[GOV:UA:%s] уровень 2: таймаут %s с", domain, self.browser_timeout,
            )
        except ImportError as exc:
            logger.error(
                "[GOV:UA:%s] уровень 2 недоступен: pylcaptcha не установлен "
                "или неполный (pip install pylcaptcha): %s", domain, exc,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "[GOV:UA:%s] уровень 2: %s: %s", domain, type(exc).__name__, exc,
            )

        return None

    def _level1_get(self, url: str):
        """Синхронный GET через http-tls (drop-in requests) — выполняется в потоке."""
        import http_tls as requests

        return requests.get(url, impersonate=self.impersonate, timeout=self.timeout)

    async def _level2_get(self, url: str) -> str:
        """
        Уровень 2: pylcaptcha.BrowserHTTP — поднимает скрытый браузер,
        проходит проверку (browser=True => решение капчи при загрузке)
        и возвращает HTML.
        """
        from pylcaptcha import BrowserHTTP
        from pylcaptcha.http import Options

        async with BrowserHTTP(options=Options(browser_headless_mode=self.headless)) as client:
            resp = await client.get(url, browser=True)
            return await _response_text(resp)
