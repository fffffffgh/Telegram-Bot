#!/usr/bin/env python3
"""
check_keys.py — проверка API-ключей из .env + smoke-тест бота.

Фаза 1 (ключи):
    Читает переменные окружения (.env в корне проекта) и по каждому ключу
    отправляет минимальный реальный запрос к API источника, чтобы отличить
    рабочий ключ от неверного/исчерпанной квоты/сетевой проблемы.

Фаза 2 (бот):
    Поднимает те же провайдеры, что и bot_main.py (реимпорт конфигурации),
    выполняет через SearchOrchestrator реальный тестовый поиск и сводит
    результаты по источникам. Опционально отправляет отчёт в Telegram
    (--send) и коротко крутит polling (--poll N), чтобы убедиться, что бот жив.

Запуск:
    python tools/check_keys.py                 # ключи + бот-смоук
    python tools/check_keys.py --keys-only     # только проверка ключей
    python tools/check_keys.py --bot-only      # только фаза бота
    python tools/check_keys.py --send          # + отправить отчёт админу
    python tools/check_keys.py --poll 8        # + 8 секунд живого polling'а
    python tools/check_keys.py --email you@x.com --phone "+12025551234"

Exit-коды: 0 — все заданные ключи живы; 1 — есть ошибки/неверные ключи;
           2 — ни один ключ не задан (проверять нечего).

Замечания:
  * Некоторые проверки тратят крохотную квоту (IntelX 1 кредит с немедленным
    terminate, LeakCheck limit=1, Scrape.do 1 credit). Это осознанный минимум,
    чтобы доказать «ключ реально работает», а не только «формат верный».
  * Telethon (TG_API_ID/TG_API_HASH): без .session-файла проверяется только
    формат — полноценный вход интерактивный: python -m providers.tg_telethon.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")   # основной источник
load_dotenv()                # + переменные процесса/текущий каталог (не перезаписывает)

import httpx

# --------------------------------------------------------------------------- #
# Статусы
# --------------------------------------------------------------------------- #

S_OK = "OK"
S_NOT_SET = "НЕ ЗАДАН"
S_INVALID = "НЕВЕРНЫЙ КЛЮЧ"
S_PLAN = "НЕ ТАРИФ"
S_QUOTA = "КВОТА/ЛИМИТ"
S_NET = "СЕТЬ/ТАЙМАУТ"
S_WARN = "ПРОВЕРЬТЕ"
S_FAIL = "ОШИБКА"
S_SKIP = "ПРОПУСК"

_COLORS = {
    S_OK: "\033[32m",
    S_NOT_SET: "\033[90m",
    S_INVALID: "\033[31m",
    S_PLAN: "\033[36m",
    S_QUOTA: "\033[35m",
    S_NET: "\033[33m",
    S_WARN: "\033[33m",
    S_FAIL: "\033[31m",
    S_SKIP: "\033[90m",
}
_RESET = "\033[0m"
_USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def paint(status: str, text: str | None = None) -> str:
    text = text if text is not None else status
    if not _USE_COLOR:
        return text
    return f"{_COLORS.get(status, '')}{text}{_RESET}"


# --------------------------------------------------------------------------- #
# Модель результата
# --------------------------------------------------------------------------- #

@dataclass
class CheckResult:
    source: str                 # «Himera»
    var: str = ""               # переменная окружения
    status: str = S_SKIP
    detail: str = ""

    def line(self) -> str:
        status_col = f"{self.status:<18}"
        return f"{self.source:<22} {self.var:<26} {paint(self.status, status_col)} {self.detail}"


@dataclass
class Probes:
    email: str = "test@example.com"
    username: str = "test"
    phone: str = "+12025551234"


def env(name: str) -> str:
    """Значение из окружения без пустых строк."""
    return (os.environ.get(name) or "").strip()


def http_classify(status_code: int, body: str = "") -> str:
    """
    Общая классификация HTTP-статуса для вывода о живости ключа.

    Разделяем три принципиально разных случая:
      * НЕВЕРНЫЙ КЛЮЧ  — авторизация отклонена (401/403 без пояснений);
      * НЕ ТАРИФ       — ключ валиден, но план/подписка не даёт доступа к API
                         (например, LeakCheck: "Active plan required...") —
                         это НЕ сломанный ключ, а не тот тариф;
      * КВОТА/ЛИМИТ    — доступ есть, но кредиты/дневной лимит исчерпаны.
    """
    low = body.lower()
    if status_code in (401, 403):
        if re.search(r"\b(plan|plans|subscription|billing|upgrade|tariff|package)s?\b", low):
            return S_PLAN
        if any(w in low for w in ("quota", "credit", "limit", "balance")):
            return S_QUOTA
        return S_INVALID
    if status_code == 402:
        return S_QUOTA
    if status_code == 429:
        return S_QUOTA
    if status_code >= 500:
        return S_NET
    if status_code in (400, 404, 405, 410, 422):
        return S_WARN
    if status_code == 200:
        return S_OK
    return S_WARN


def short(text: str, limit: int = 140) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def _get(client: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
    return await client.get(url, **kw)


async def _post(client: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
    return await client.post(url, **kw)


async def _guard(coro: Awaitable[Any]) -> Any:
    try:
        return await coro
    except httpx.TimeoutException:
        return _NetErr("таймаут соединения/ответа")
    except httpx.HTTPError as exc:
        return _NetErr(f"сетевая ошибка: {exc.__class__.__name__}")
    except Exception as exc:  # noqa: BLE001 — диагностический скрипт
        return _NetErr(f"{exc.__class__.__name__}: {exc}")


class _NetErr:
    """Маркер сетевой ошибки (не поднимаем исключения сквозь gather)."""

    def __init__(self, message: str):
        self.message = message


# --------------------------------------------------------------------------- #
# Фаза 1: проверки ключей
# --------------------------------------------------------------------------- #

async def check_telegram_bot_token(timeout: float) -> CheckResult:
    """BOT_TOKEN: GET getMe — бесплатный и решающий тест."""
    var = "BOT_TOKEN"
    token = env("BOT_TOKEN")
    if not token:
        return CheckResult("Telegram Bot", var, S_NOT_SET, "бот не запустится (bot_main.py)")
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await _guard(_get(client, f"https://api.telegram.org/bot{token}/getMe"))
    if isinstance(resp, _NetErr):
        return CheckResult("Telegram Bot", var, S_NET, resp.message)
    status = http_classify(resp.status_code, resp.text)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if status == S_OK and data.get("ok"):
        me = data.get("result") or {}
        return CheckResult(
            "Telegram Bot", var, S_OK,
            f"@{me.get('username', '?')} (id {me.get('id', '?')})",
        )
    desc = str(data.get("description") or resp.text[:120])
    if status == S_INVALID:
        desc = "токен отклонён Telegram: " + desc
    return CheckResult("Telegram Bot", var, status, short(desc))


async def check_intermediary_bot(timeout: float) -> CheckResult:
    """TG_INTERMEDIARY_BOT_TOKEN: токен второго бота (провайдер TG:GlazBoga)."""
    var = "TG_INTERMEDIARY_BOT_TOKEN"
    token = env(var)
    if not token:
        return CheckResult("TG:GlazBoga", var, S_NOT_SET, "провайдер выключен по умолчанию")
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _guard(_get(client, f"https://api.telegram.org/bot{token}/getMe"))
    if isinstance(resp, _NetErr):
        return CheckResult("TG:GlazBoga", var, S_NET, resp.message)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code == 200 and data.get("ok"):
        me = data.get("result") or {}
        return CheckResult("TG:GlazBoga", var, S_OK, f"@{me.get('username', '?')}")
    return CheckResult(
        "TG:GlazBoga", var, http_classify(resp.status_code, resp.text),
        short(str(data.get("description") or resp.text[:100])),
    )


async def check_leak_lookup(timeout: float, probes: Probes) -> CheckResult:
    """LEAK_LOOKUP_KEY: POST /api/search (email-проба)."""
    var = "LEAK_LOOKUP_KEY"
    key = env(var)
    if not key:
        return CheckResult("Leak-Lookup", var, S_NOT_SET, "free-режим (key=public) — работает без ключа")
    data = {"key": key, "type": "email", "query": probes.email}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _guard(_post(client, "https://leak-lookup.com/api/search", data=data))
    if isinstance(resp, _NetErr):
        return CheckResult("Leak-Lookup", var, S_NET, resp.message)
    if resp.status_code != 200:
        return CheckResult("Leak-Lookup", var, http_classify(resp.status_code, resp.text),
                           f"HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError:
        return CheckResult("Leak-Lookup", var, S_WARN, f"не-JSON ответ: {short(resp.text)}")
    if payload.get("error") == "false":
        msg = payload.get("message")
        n = len(msg) if isinstance(msg, (list, dict)) else 0
        return CheckResult("Leak-Lookup", var, S_OK, f"запрос принят, утечек в ответе: {n}")
    err = str(payload.get("message") or payload.get("error") or payload)
    if re.search(r"invalid|wrong|unauthor|key", err, re.I):
        return CheckResult("Leak-Lookup", var, S_INVALID, short(err))
    return CheckResult("Leak-Lookup", var, S_WARN, short(err))


async def check_himera(timeout: float, probes: Probes) -> CheckResult:
    """HIMERA_KEY: POST /closed-data/getPhoneByEmail (Bearer)."""
    var = "HIMERA_KEY"
    key = env(var)
    if not key:
        return CheckResult("Himera Search", var, S_NOT_SET, "провайдер выключен без ключа")
    base = env("HIMERA_BASE_URL") or "https://api.himera-search.com"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _guard(_post(
            client, f"{base.rstrip('/')}/closed-data/getPhoneByEmail",
            json={"value": probes.email},
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        ))
    if isinstance(resp, _NetErr):
        return CheckResult("Himera Search", var, S_NET, resp.message)
    status = http_classify(resp.status_code, resp.text)
    detail = f"HTTP {resp.status_code}"
    if resp.status_code == 200:
        try:
            payload = resp.json()
            n = len(payload.get("results") or payload.get("data") or [])
            detail = f"запрос принят, записей: {n}"
        except ValueError:
            detail = "200, но не-JSON"
            status = S_WARN
    else:
        detail = short(resp.text) or detail
        if status == S_INVALID:
            detail = "авторизация отклонена: " + detail
    return CheckResult("Himera Search", var, status, detail)


async def check_leakcheck(timeout: float, probes: Probes) -> CheckResult:
    """LEAKCHECK_API_KEY: Pro v2 query с limit=1 (1 credit)."""
    var = "LEAKCHECK_API_KEY"
    key = env(var)
    if not key:
        return CheckResult("LeakCheck", var, S_NOT_SET, "public-режим (только email/username)")
    import urllib.parse
    url = f"https://leakcheck.io/api/v2/query/{urllib.parse.quote(probes.email, safe='')}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _guard(_get(
            client, url, params={"type": "email", "limit": 1},
            headers={"Accept": "application/json", "X-API-Key": key},
        ))
    if isinstance(resp, _NetErr):
        return CheckResult("LeakCheck", var, S_NET, resp.message)
    status = http_classify(resp.status_code, resp.text)
    detail = f"HTTP {resp.status_code}"
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if resp.status_code == 200 and payload.get("success") is not False:
        quota = payload.get("quota")
        rows = len(payload.get("result") or [])
        detail = f"ключ принят, quota={quota if quota is not None else '?'}, записей: {rows}"
    else:
        err = str(payload.get("error") or resp.text[:120])
        detail = short(err)
        if status == S_INVALID:
            detail = "авторизация отклонена: " + detail
    return CheckResult("LeakCheck", var, status, detail)


async def check_intelx(timeout: float, probes: Probes) -> CheckResult:
    """INTELX_API_KEY: POST /intelligent/search (maxresults=1) + terminate."""
    var = "INTELX_API_KEY"
    key = env(var)
    if not key:
        return CheckResult("IntelX", var, S_NOT_SET, "провайдер выключен без ключа")
    base = env("INTELX_BASE_URL") or "https://2.intelx.io"
    base = base.rstrip("/")
    headers = {"X-Key": key, "Content-Type": "application/json"}
    payload = {
        "term": probes.email, "maxresults": 1, "timeout": 0,
        "media": 0, "sort": 4,
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _guard(_post(client, f"{base}/intelligent/search",
                                  json=payload, headers=headers))
        if isinstance(resp, _NetErr):
            return CheckResult("IntelX", var, S_NET, resp.message)
        status = http_classify(resp.status_code, resp.text)
        search_id = ""
        try:
            search_id = str(resp.json().get("id") or "")
        except ValueError:
            pass
        if resp.status_code == 200 and search_id:
            # вежливое завершение, чтобы не жечь кредиты
            await _guard(_get(client, f"{base}/intelligent/search/terminate",
                              params={"id": search_id}, headers=headers))
            return CheckResult("IntelX", var, S_OK,
                               f"ключ принят, search id={search_id[:8]}… (terminate отправлен)")
        detail = short(resp.text)
        if status == S_INVALID:
            detail = "401 — нет доступа к инстансу/функции: " + detail
        elif status == S_QUOTA:
            detail = "дневные кредиты исчерпаны: " + detail
        return CheckResult("IntelX", var, status, detail or f"HTTP {resp.status_code}")


async def check_scrapedo(timeout: float) -> CheckResult:
    """SCRAPEDO_TOKEN: минимальный запрос (1 credit) к example.com."""
    var = "SCRAPEDO_TOKEN"
    token = env(var)
    if not token:
        return CheckResult("Scrape.do", var, S_NOT_SET, "USPhoneBook выключен без токена")
    async with httpx.AsyncClient(timeout=max(timeout, 20.0)) as client:
        resp = await _guard(_get(
            client, "https://api.scrape.do/",
            params={"token": token, "url": "https://example.com", "geoCode": "us"},
        ))
    if isinstance(resp, _NetErr):
        return CheckResult("Scrape.do", var, S_NET, resp.message)
    status = http_classify(resp.status_code, resp.text)
    if resp.status_code == 200:
        return CheckResult("Scrape.do", var, S_OK, "токен принят, контент получен (1 credit)")
    detail = short(resp.text)
    if status == S_INVALID:
        detail = "токен отклонён: " + detail
    return CheckResult("Scrape.do", var, status, detail or f"HTTP {resp.status_code}")


async def check_osintkit(timeout: float, probes: Probes) -> CheckResult:
    """
    OSINTKIT_API_KEY: сначала базовый контракт провайдера (POST /search),
    а при ошибке — диагностика альтернативных путей по официальной
    документации https://api.osintkit.net/docs/v1 (Stoplight):
        GET getUserProfile, GET performSearch (search с фильтрами),
        POST countMovements, POST searchMovements.
    Серия коротких отклонённых запросов ничего не стоит и показывает,
    какой метод/путь/параметры реально принимает ваш токен.
    """
    var = "OSINTKIT_API_KEY"
    key = env(var)
    if not key:
        return CheckResult("OsintKit", var, S_NOT_SET, "провайдер выключен без ключа")
    base = env("OSINTKIT_BASE_URL")
    if not base:
        return CheckResult("OsintKit", var, S_WARN, "ключ задан, но OSINTKIT_BASE_URL пуст")
    base = base.rstrip("/")

    headers = {"Accept": "application/json", "Authorization": f"Bearer {key}",
               "X-API-Key": key}
    email = probes.email

    async with httpx.AsyncClient(timeout=timeout) as client:
        # --- базовый контракт провайдера ---
        resp = await _guard(_post(
            client, f"{base}/search",
            json={"type": "email", "query": email},
            headers={**headers, "Content-Type": "application/json"},
        ))
        if isinstance(resp, _NetErr):
            return CheckResult("OsintKit", var, S_NET, resp.message)
        if resp.status_code == 200:
            try:
                n = len(resp.json().get("results") or [])
                return CheckResult("OsintKit", var, S_OK, f"ключ принят, записей: {n}")
            except ValueError:
                return CheckResult("OsintKit", var, S_OK, "200, но ответ не-JSON")

        baseline = f"POST /search→{resp.status_code}"
        if resp.status_code in (401, 403):
            return CheckResult("OsintKit", var, http_classify(resp.status_code, resp.text),
                               f"{baseline}: {short(resp.text, 90)}")

        # --- диагностика контракта: GET-варианты из docs/v1 ---
        attempts = [
            ("GET", "/search", {"type": "email", "query": email}),
            ("GET", "/search", {"query": email}),
            ("GET", "/search", {"email": email}),
            ("GET", "/user/profile", None),
            ("GET", "/profile", None),
            ("GET", "/me", None),
        ]
        parts = [baseline]
        found_ok = None
        auth_seen = False
        for method, path, params in attempts:
            r = await _guard(_get(client, f"{base}{path}", params=params, headers=headers))
            if isinstance(r, _NetErr):
                parts.append(f"{path}→net")
                continue
            label = path if not params else (
                path + "?" + "&".join(k for k in params)  # только имена параметров
            )
            parts.append(f"{label}→{r.status_code}")
            if r.status_code == 200 and found_ok is None:
                found_ok = (method, path, params, r)
            elif r.status_code in (401, 403):
                auth_seen = True

        diag = " · ".join(parts)
        if found_ok:
            _m, path, params, r = found_ok
            try:
                body_preview = short(str(r.json()), 60)
            except ValueError:
                body_preview = short(r.text, 60)
            return CheckResult(
                "OsintKit", var, S_OK,
                f"найден рабочий контракт: {_m} {path}"
                f"{'?' + '&'.join(f'{k}={v}' for k, v in params.items()) if params else ''}"
                f" → 200 ({body_preview}); базовый POST /search → {resp.status_code}. "
                f"Обновите providers/osintkit.py | {diag}",
            )
        if auth_seen:
            return CheckResult("OsintKit", var, S_INVALID,
                               f"токен отклонён: {diag}")

        # ни один путь не заработал — отдаём таблицу попыток для разбора
        detail = short(f"{diag} | тело базового: {resp.text}", 260)
        return CheckResult("OsintKit", var, S_WARN, detail)


async def check_dehashed(timeout: float, probes: Probes) -> CheckResult:
    """DEHASHED_API_KEY + DEHASHED_EMAIL: Basic-auth запрос (1 search)."""
    var = "DEHASHED_API_KEY"
    key = env(var)
    email = env("DEHASHED_EMAIL")
    if not key:
        return CheckResult("DeHashed", var, S_NOT_SET,
                           "только main.py/sources.yaml (bot_main не регистрирует)")
    if not email:
        return CheckResult("DeHashed", var, S_WARN,
                           "ключ есть, но DEHASHED_EMAIL пуст (Basic-auth требует email)")
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await _guard(_get(
            client,
            "https://api.dehashed.com/search",
            params={"query": f"email:{probes.email}"},
            auth=(email, key),
            headers={"Accept": "application/json"},
        ))
    if isinstance(resp, _NetErr):
        return CheckResult("DeHashed", var, S_NET, resp.message)
    status = http_classify(resp.status_code, resp.text)
    if resp.status_code == 200:
        try:
            entries = resp.json().get("entries") or []
            return CheckResult("DeHashed", var, S_OK, f"ключ принят, entries: {len(entries)}")
        except ValueError:
            return CheckResult("DeHashed", var, S_OK, "200, но ответ не-JSON")
    detail = short(resp.text)
    if status == S_INVALID:
        detail = "auth отклонён (email+key): " + detail
    return CheckResult("DeHashed", var, status, detail or f"HTTP {resp.status_code}")


async def check_telethon(timeout: float) -> CheckResult:
    """TG_API_ID + TG_API_HASH: формат + попытка connect, если есть .session."""
    var = "TG_API_ID / TG_API_HASH"
    api_id_raw, api_hash = env("TG_API_ID"), env("TG_API_HASH")
    if not api_id_raw and not api_hash:
        return CheckResult("TG:Telethon", var, S_NOT_SET, "парсер каналов выключен")
    problems = []
    api_id = 0
    if not api_id_raw:
        problems.append("TG_API_ID пуст")
    else:
        try:
            api_id = int(api_id_raw)
            if api_id <= 0:
                problems.append("TG_API_ID не положительное число")
        except ValueError:
            problems.append("TG_API_ID не число")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        problems.append("TG_API_HASH не 32-hex")
    if problems:
        return CheckResult("TG:Telethon", var, S_INVALID, "; ".join(problems))

    session_name = env("TG_SESSION_NAME") or "osint_tg_session"
    session_file = ROOT / f"{session_name}.session"
    if not session_file.exists():
        return CheckResult(
            "TG:Telethon", var, S_WARN,
            f"формат ОК, но сессии нет — вход: python -m providers.tg_telethon",
        )

    # сессия есть — пробуем подключиться и спросить авторизацию
    try:
        from telethon import TelegramClient
    except ImportError:
        return CheckResult("TG:Telethon", var, S_WARN,
                           "формат ОК, telethon не установлен (pip install telethon)")
    try:
        async with TelegramClient(str(ROOT / session_name), api_id, api_hash) as client:
            authorized = await asyncio.wait_for(client.is_user_authorized(),
                                                timeout=min(timeout, 15.0))
    except asyncio.TimeoutError:
        return CheckResult("TG:Telethon", var, S_NET, "таймаут подключения к Telegram")
    except Exception as exc:  # noqa: BLE001
        return CheckResult("TG:Telethon", var, S_NET, short(f"{exc.__class__.__name__}: {exc}"))
    if authorized:
        return CheckResult("TG:Telethon", var, S_OK, f"сессия '{session_name}' авторизована")
    return CheckResult("TG:Telethon", var, S_WARN,
                       f"сессия '{session_name}' не авторизована — python -m providers.tg_telethon")


def check_leaker() -> CheckResult:
    """LEAKER_PATH: наличие бинарника (без запуска — не тратим запросы)."""
    var = "LEAKER_PATH"
    path = env(var)
    if not path:
        return CheckResult("Leaker", var, S_NOT_SET, "CLI-агрегатор выключен")
    p = Path(path).expanduser()
    if not p.exists():
        return CheckResult("Leaker", var, S_INVALID, f"файл не найден: {path}")
    if not os.access(p, os.X_OK):
        return CheckResult("Leaker", var, S_WARN, f"не исполняемый: {path}")
    return CheckResult("Leaker", var, S_OK, f"бинарник найден: {p.name}")


@dataclass
class EnvPresence:
    var: str
    source: str
    required: bool = False
    note: str = ""


def check_presence(item: EnvPresence) -> CheckResult:
    val = env(item.var)
    if val:
        extra = item.note
        if item.var == "ADMIN_ID" and not val.isdigit():
            return CheckResult(item.source, item.var, S_WARN, "не число")
        return CheckResult(item.source, item.var, S_OK,
                           extra or f"задан ({len(val)} симв.)")
    if item.required:
        return CheckResult(item.source, item.var, S_NOT_SET, item.note or "обязателен для бота")
    return CheckResult(item.source, item.var, S_NOT_SET, item.note or "опционально")


PRESENCE_ITEMS = [
    EnvPresence("ADMIN_ID", "Бот", False, "админ для toggle-кнопок и алертов"),
    EnvPresence("TG_TARGET_CHAT_ID", "TG:GlazBoga", False, "куда слать запросы промежуточному боту"),
    EnvPresence("TG_PARSER_CHANNELS", "TG:Telethon", False, "список каналов через запятую"),
    EnvPresence("TG_GLOBAL_SEARCH", "TG:Telethon", False, "fallback channels.searchPosts (1/0)"),
    EnvPresence("INTELX_BASE_URL", "IntelX", False, "инстанс (по умолчанию https://2.intelx.io)"),
    EnvPresence("OSINTKIT_BASE_URL", "OsintKit", False, "базовый URL API"),
    EnvPresence("DEHASHED_EMAIL", "DeHashed", False, "login для Basic-auth dehashed"),
    EnvPresence("TGSHERLOCK_PORT", "TGSherlock", False, "порт локальной панели (8765)"),
    EnvPresence("TGSHERLOCK_WEBHOOK_PORT", "TGSherlock", False, "включает webhook-мост в боте"),
    EnvPresence("TGSHERLOCK_WEBHOOK_HOST", "TGSherlock", False, "хост приёмника (127.0.0.1)"),
    EnvPresence("TGSHERLOCK_WEBHOOK_TOKEN", "TGSherlock", False, "секрет webhook-приёмника"),
]


async def run_key_checks(timeout: float, probes: Probes) -> list[CheckResult]:
    """Фаза 1: все сетевые проверки параллельно + presence-проверки."""
    tasks: list[Awaitable[CheckResult]] = [
        check_telegram_bot_token(timeout),
        check_intermediary_bot(timeout),
        check_leak_lookup(timeout, probes),
        check_himera(timeout, probes),
        check_leakcheck(timeout, probes),
        check_intelx(timeout, probes),
        check_scrapedo(timeout),
        check_osintkit(timeout, probes),
        check_dehashed(timeout, probes),
        check_telethon(timeout),
        asyncio.to_thread(check_leaker),
    ]
    net_results = await asyncio.gather(*tasks)
    results = list(net_results)
    results.extend(check_presence(item) for item in PRESENCE_ITEMS)
    return results


# --------------------------------------------------------------------------- #
# Фаза 2: smoke-тест через конфигурацию бота
# --------------------------------------------------------------------------- #

def _print_header(title: str) -> None:
    line = "═" * 74
    print(f"\n{line}\n  {title}\n{line}")


async def run_bot_phase(probes: Probes, send: bool, poll: int,
                        probe_value: str | None, probe_type: str | None) -> int:
    """
    Возвращает 0 — ок, 1 — проблемы.
    Импортирует bot_main (та же регистрация провайдеров, что в проде)
    и гоняет через SearchOrchestrator реальный тестовый поиск.
    """
    _print_header("ФАЗА 2: smoke-тест бота (bot_main.py)")

    if not env("BOT_TOKEN"):
        print(paint(S_NOT_SET, "BOT_TOKEN не задан — фаза бота пропущена."))
        print("  Заполните .env (см. .env.example) и повторите запуск.")
        return 1

    # подавляем спам INFO-логов провайдеров, но ошибки оставляем
    import logging
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    logging.getLogger("core.orchestrator").setLevel(logging.WARNING)

    try:
        import bot_main
    except Exception as exc:  # noqa: BLE001
        print(paint(S_FAIL, f"bot_main не импортируется: {exc.__class__.__name__}: {exc}"))
        return 1

    registry = bot_main.registry
    orchestrator = bot_main.orchestrator
    providers = registry.get_all_providers()
    active = [n for n in providers if registry.is_enabled(n)]

    print(f"  Провайдеров зарегистрировано : {len(providers)}")
    print(f"  Активных (enabled)           : {len(active)}")
    for name in providers:
        mark = paint(S_OK, "вкл") if registry.is_enabled(name) else paint(S_NOT_SET, "выкл")
        print(f"    • {name:<22} {mark}")

    # ADMIN_ID должен быть числом — иначе toggle-хендлер упадёт в проде
    admin_raw = env("ADMIN_ID")
    if admin_raw and not admin_raw.isdigit():
        print(paint(S_WARN, f"  ADMIN_ID не число: {admin_raw!r} — бот упадёт при старте"))

    exit_code = 0
    try:
        await registry.start_all()

        # --- реальный поиск через оркестратор бота ---
        value = (probe_value or "").strip()
        if not value:
            value = probes.email
        if probe_type:
            from core.models import QueryType as _QT
            qt = _QT(probe_type)
        else:
            qt = bot_main.detect_query_type(value)

        print(f"\n  Тестовый запрос: [{qt.value}] {value}")
        results = await orchestrator.search(qt, value)

        if results:
            by_source = Counter(r.source_name for r in results)
            print(paint(S_OK, f"  Найдено результатов: {len(results)}"))
            for src, n in by_source.most_common():
                print(f"    • {src:<22} {n:>4}")
        else:
            # пусто ≠ ключи сломаны: могло просто не найтись
            print(paint(S_WARN,
                        "  Результатов нет — либо данные не найдены, либо все источники "
                        "упали (см. логи выше)"))

        # --- опционально: отчёт в Telegram ---
        if send:
            target = env("ADMIN_ID") or env("TG_TARGET_CHAT_ID")
            if not target:
                print(paint(S_WARN, "  --send: нет ADMIN_ID / TG_TARGET_CHAT_ID — некуда слать"))
            else:
                lines = ["🧪 <b>check_keys.py: отчёт</b>",
                         f"Источников: {len(providers)} (активно {len(active)})",
                         f"Запрос: <code>{qt.value}:{value}</code>",
                         f"Результатов: <b>{len(results)}</b>"]
                by_source = Counter(r.source_name for r in results)
                for src, n in by_source.most_common(15):
                    lines.append(f"  • {src}: {n}")
                try:
                    await bot_main.bot.send_message(
                        int(target), "\n".join(lines), parse_mode="HTML"
                    )
                    print(paint(S_OK, f"  Отчёт отправлен в {target}"))
                except Exception as exc:  # noqa: BLE001
                    print(paint(S_FAIL, f"  Отправка не удалась: {exc}"))
                    exit_code = 1

        # --- опционально: короткий живой polling ---
        if poll > 0:
            task = asyncio.create_task(bot_main.dp.start_polling(bot_main.bot))
            deadline = asyncio.get_running_loop().time() + poll
            alive = True
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.5)
                if task.done():
                    exc = task.exception()
                    if exc is not None:
                        print(paint(S_FAIL, f"  Polling упал сразу: {exc}"))
                        alive = False
                        exit_code = 1
                    break
            if alive:
                print(paint(S_OK, f"  Polling жив и слушает обновления {poll} с"))
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    finally:
        try:
            await registry.stop_all()
        except Exception:  # noqa: BLE001
            pass
        try:
            await bot_main.bot.session.close()
        except Exception:  # noqa: BLE001
            pass

    return exit_code


# --------------------------------------------------------------------------- #
# Итоговая таблица
# --------------------------------------------------------------------------- #

def print_key_results(results: list[CheckResult]) -> tuple[int, int, int]:
    _print_header("ФАЗА 1: проверка API-ключей (.env)")

    header = f"{'ИСТОЧНИК':<22} {'ПЕРЕМЕННАЯ':<26} {'СТАТУС':<18} ДЕТАЛИ"
    print(header)
    print("─" * 100)

    ok = bad = unset = 0
    for r in results:
        print(r.line())
        if r.status == S_OK:
            ok += 1
        elif r.status in (S_NOT_SET, S_SKIP):
            unset += 1
        else:
            bad += 1
    print("─" * 100)
    print(f"  Итого: {paint(S_OK, str(ok))} OK · "
          f"{paint(S_WARN, str(bad))} требуют внимания · "
          f"{unset} не задано")
    return ok, bad, unset


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="check_keys.py",
        description="Проверка API-ключей из .env + smoke-тест бота.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--keys-only", action="store_true", help="только фаза 1 (ключи)")
    p.add_argument("--bot-only", action="store_true", help="только фаза 2 (бот)")
    p.add_argument("--timeout", type=float, default=15.0,
                   help="таймаут одного HTTP-запроса, сек (по умолчанию 15)")
    p.add_argument("--email", default="test@example.com", help="email-проба")
    p.add_argument("--username", default="test", help="username-проба")
    p.add_argument("--phone", default="+12025551234", help="телефон-проба")
    p.add_argument("--query", default=None,
                   help="значение для тестового поиска в фазе бота (по умолчанию --email)")
    p.add_argument("--type", choices=["phone", "email", "username", "ip"],
                   help="тип запроса в фазе бота (по умолчанию автоопределение)")
    p.add_argument("--send", action="store_true",
                   help="отправить итоговый отчёт в Telegram (ADMIN_ID / TG_TARGET_CHAT_ID)")
    p.add_argument("--poll", type=int, default=0, metavar="SECONDS",
                   help="N секунд живого polling'а бота (по умолчанию 0 = не крутить)")
    p.add_argument("--no-color", action="store_true", help="отключить ANSI-цвета")
    return p


async def amain(args: argparse.Namespace) -> int:
    global _USE_COLOR
    if args.no_color:
        _USE_COLOR = False

    probes = Probes(email=args.email, username=args.username, phone=args.phone)
    env_file = ROOT / ".env"
    key_pat = re.compile(r"TOKEN|KEY|API|HASH|PATH|ID$")
    n_keys = sum(1 for k in os.environ if key_pat.search(k))
    print(f"Проект      : {ROOT}")
    print(f".env        : {'найден' if env_file.exists() else 'НЕ НАЙДЕН (используется только окружение процесса)'}")
    print(f"Ключей в env: {n_keys}")

    bot_exit = 0
    if not args.bot_only:
        results = await run_key_checks(args.timeout, probes)
        ok, bad, unset = print_key_results(results)
        if ok + bad == 0:
            print(paint(S_NOT_SET,
                        "\nНи один ключ не задан — добавьте .env (см. .env.example) "
                        "и запустите снова."))
            return 2
        if bad:
            bot_exit = 1  # не блокируем фазу 2, но помечаем итог

    if not args.keys_only:
        bot_exit = await run_bot_phase(
            probes, send=args.send, poll=args.poll,
            probe_value=args.query, probe_type=args.type,
        ) or bot_exit

    _print_header("ИТОГ")
    if bot_exit == 0:
        print(paint(S_OK, "  Все проверки пройдены — ключи и бот рабочие."))
    else:
        print(paint(S_FAIL, "  Есть проблемы — см. таблицу выше."))
    return bot_exit


def main() -> int:
    args = build_parser().parse_args()
    try:
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        print("\nПрервано.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
