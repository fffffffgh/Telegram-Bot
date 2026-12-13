import os
import re
import html
import logging
import asyncio
from dotenv import load_dotenv

from aiogram.exceptions import TelegramBadRequest
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton
)

from core.models import QueryType
from core.registry import SourceRegistry
from core.orchestrator import SearchOrchestrator
from providers.leak_lookup import LeakLookupProvider
from providers.himera import HimeraProvider
from providers.tg_glaz_boga import TgGlazBogaProvider
from providers.leakcheck import LeakCheckProvider
from providers.intelx import IntelXProvider
from providers.tg_telethon import TgTelethonProvider
from providers.usphonebook import UsPhonebookProvider
from providers.osintkit import OsintKitProvider
from sherlock_bridge import SherlockBridge
from providers.leaker import LeakerProvider
from providers.gov_ua_parser import GovUaParserProvider


# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

# Загрузка и проверка переменных окружения
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("КРИТИЧЕСКАЯ ОШИБКА: BOT_TOKEN не найден в .env файле!")

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# Регистрация провайдеров
registry = SourceRegistry()

# 1. Leak-Lookup (активен сразу, работает и в public-режиме)
registry.register(
    LeakLookupProvider(api_key=os.getenv("LEAK_LOOKUP_KEY")),
    enabled=True
)

# 2. Himera Search (активен, если задан ключ)
himera_key = os.getenv("HIMERA_KEY")
registry.register(
    HimeraProvider(api_key=himera_key),
    enabled=bool(himera_key)
)

# 3. TG-Бот (по умолчанию выключен)
tg_bot_token = os.getenv("TG_INTERMEDIARY_BOT_TOKEN")
tg_chat_id = os.getenv("TG_TARGET_CHAT_ID")
registry.register(
    TgGlazBogaProvider(bot_token=tg_bot_token, chat_id=tg_chat_id),
    enabled=False
)

# 4. LeakCheck (без ключа — Public API: email/username; с ключом — Pro v2: полные поля + телефон)
#registry.register(
#    LeakCheckProvider(api_key=os.getenv("LEAKCHECK_API_KEY")),
#    enabled=True
#)

# 5. Intelligence X (активен, если задан ключ)
intelx_key = os.getenv("INTELX_API_KEY")
registry.register(
    IntelXProvider(
        api_key=intelx_key,
        base_url=os.getenv("INTELX_BASE_URL") or "https://2.intelx.io",
    ),
    enabled=bool(intelx_key)
)

# 6. Telethon-парсер Telegram-каналов (нужна user-сессия: python -m providers.tg_telethon)
#registry.register(
#    TgTelethonProvider(
#        api_id=os.getenv("TG_API_ID"),
#        api_hash=os.getenv("TG_API_HASH"),
#        session_name=os.getenv("TG_SESSION_NAME") or "osint_tg_session",
#        channels=[c for c in (os.getenv("TG_PARSER_CHANNELS") or "").split(",") if c.strip()],
#        # channels.searchPosts: fallback-поиск по всем публичным каналам, если по нашим пусто
#        global_search_enabled=(
#            (os.getenv("TG_GLOBAL_SEARCH") or "1").strip().lower() not in ("0", "false", "no", "off")
#        ),
#    ),
#    enabled=bool(os.getenv("TG_PARSER_CHANNELS"))
#)

# 7. USPhoneBook — обратный поиск по номеру США (Cloudflare-обход через Scrape.do)
registry.register(
    UsPhonebookProvider(scrape_token=os.getenv("SCRAPEDO_TOKEN")),
    enabled=bool(os.getenv("SCRAPEDO_TOKEN"))
)

# 8. OsintKit — универсальный OSINT API (phone/username/email; адрес — OSINTKIT_BASE_URL)
registry.register(
    OsintKitProvider(
        api_key=os.getenv("OSINTKIT_API_KEY"),
        base_url=os.getenv("OSINTKIT_BASE_URL"),
    ),
    enabled=bool(os.getenv("OSINTKIT_API_KEY"))
)

# 9. Leaker — CLI-агрегатор утечек (github.com/vflame6/leaker, JSONL через -j)
registry.register(
    LeakerProvider(tool_path=os.getenv("LEAKER_PATH")),
    enabled=bool(os.getenv("LEAKER_PATH"))
)

# 10. GOV:UA — украинские открытые источники (data.gov.ua и др.) под Cloudflare.
# Уровень 1: http-tls (impersonate="chrome"), уровень 2: pylcaptcha (скрытый браузер).
# Сайты: GOVUA_SITES=data.gov.ua,me.gov.ua (пусто = провайдер выключен).
_govua_sites = [s.strip() for s in (os.getenv("GOVUA_SITES") or "").split(",") if s.strip()]
registry.register(
    GovUaParserProvider(
        sites=_govua_sites,
        headless=(os.getenv("GOVUA_HEADLESS") or "1").strip().lower()
        not in ("0", "false", "no", "off"),
        impersonate=os.getenv("GOVUA_IMPERSONATE") or "chrome",
    ),
    enabled=bool(_govua_sites),
)


# 30 с: Telethon-поиск по каналам медленнее обычных HTTP API
orchestrator = SearchOrchestrator(registry, timeout=30.0)

# Инициализация aiogram
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# 7. Мост TGSherlock: webhook-алерты панели -> админу в Telegram.
# Включается заданием TGSHERLOCK_WEBHOOK_PORT (см. sherlock_bridge.py).
sherlock_bridge = None
_bridge_port = (os.getenv("TGSHERLOCK_WEBHOOK_PORT") or "").strip()
if _bridge_port.isdigit() and int(_bridge_port) > 0:
    sherlock_bridge = SherlockBridge(
        bot=bot,
        admin_id=ADMIN_ID,
        host=os.getenv("TGSHERLOCK_WEBHOOK_HOST") or "127.0.0.1",
        port=int(_bridge_port),
        token=os.getenv("TGSHERLOCK_WEBHOOK_TOKEN") or None,
    )


class SearchState(StatesGroup):
    waiting_for_query = State()


# --- КЛАВИАТУРЫ ---

def get_main_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔍 Начать поиск")],
            [KeyboardButton(text="⚙️ Источники данных"), KeyboardButton(text="ℹ️ Помощь")],
            [KeyboardButton(text="🕵️ TGSherlock")]
        ],
        resize_keyboard=True
    )


def get_query_type_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📱 Телефон", callback_data="type:phone"),
                InlineKeyboardButton(text="📧 Email", callback_data="type:email"),
            ],
            [
                InlineKeyboardButton(text="👤 Username", callback_data="type:username"),
                InlineKeyboardButton(text="🌐 IP адрес", callback_data="type:ip"),
            ],
            [
                InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_search")
            ]
        ]
    )


def get_sources_keyboard(reg: SourceRegistry):
    buttons = []
    for name, provider in reg.get_all_providers().items():
        status = "🟢" if reg.is_enabled(name) else "🔴"
        paid_label = "Платный" if provider.meta().is_paid else "Free/Open"
        buttons.append([
            InlineKeyboardButton(
                text=f"{status} {name} [{paid_label}]",
                callback_data=f"toggle:{name}"
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# --- ВСПОМОГАТЕЛЬНЫЕ МЕТОДЫ ---

async def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """Проверяет, слушает ли локальный TCP-порт (для статуса панели TGSherlock)."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False

def detect_query_type(val: str) -> QueryType:
    """Точное распознавание типа переданных данных с помощью Regex."""
    clean_val = val.strip()

    # Email: строгая проверка доменной зоны
    if re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", clean_val):
        return QueryType.EMAIL

    # Телефон: международный формат от 8 до 15 цифр
    digits = re.sub(r"[\s\-\(\)\+]", "", clean_val)
    if digits.isdigit() and 8 <= len(digits) <= 15:
        return QueryType.PHONE

    # IP v4
    if re.match(r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$", clean_val):
        return QueryType.IP

    # По умолчанию принимается за имя пользователя
    return QueryType.USERNAME


async def execute_and_reply(message: types.Message, qt: QueryType, raw_val: str):
    # Если это username и в начале есть '@', убираем её для универсальности API
    val = raw_val.lstrip("@").strip() if qt == QueryType.USERNAME else raw_val.strip()

    safe_val = html.escape(val)
    status_msg = await message.answer(f"🔍 Поиск по <b>{qt.value.upper()}</b>: <code>{safe_val}</code>...", parse_mode="HTML")

    results = await orchestrator.search(qt, val)

    if not results:
        await status_msg.edit_text(f"❌ По запросу <code>{safe_val}</code> ничего не найдено.", parse_mode="HTML")
        return

    text = f"🎯 <b>Найдено совпадений: {len(results)}</b>\n"
    text += f"━━━━━━━━━━━━━━━━━━━━\n\n"

    for r in results:
        indicator = "🟢" if r.confidence >= 0.8 else ("🟡" if r.confidence >= 0.5 else "🔴")
        safe_src = html.escape(r.source_name)
        safe_field = html.escape(str(r.field))
        safe_data = html.escape(str(r.value))

        text += f"{indicator} <b>[{safe_src}]</b>\n"
        text += f"<b>Поле:</b> {safe_field}\n"
        text += f"<b>Данные:</b> <code>{safe_data}</code>\n"
        text += f"<b>Достоверность:</b> {int(r.confidence * 100)}%\n\n"

    # Дробление сообщений в пределах лимита Telegram (4096 символов)
    if len(text) > 4000:
        chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)]
        await status_msg.delete()
        for chunk in chunks:
            await message.answer(chunk, parse_mode="HTML")
    else:
        await status_msg.edit_text(text, parse_mode="HTML")


# --- ОБРАБОТЧИКИ (HANDLERS) ---

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 <b>OSINT Data Hub запущен.</b>\n\n"
        "Отправьте мне телефон, email, никнейм или IP напрямую.\n"
        "Или используйте кнопку «🔍 Начать поиск» для ручного выбора типа.",
        reply_markup=get_main_menu(),
        parse_mode="HTML"
    )


@dp.message(F.text == "ℹ️ Помощь")
async def cmd_help(message: types.Message):
    await message.answer(
        "ℹ️ <b>Справка:</b>\n\n"
        "• <b>Прямой ввод:</b> Бот автоматически анализирует текст через regex.\n"
        "• <b>Управление:</b> Во вкладке «⚙️ Источники данных» можно на лету выключать сбоящие или ненужные базы.\n"
        "• <b>Глобальный поиск:</b> если по вашим Telegram-каналам ничего не найдено, Telethon "
        "ищет по всем публичным каналам (channels.searchPosts; тратит бесплатную дневную квоту Telegram).\n"
        "• <b>TGSherlock:</b> локальная OSINT-панель (мониторинг, алерты) — кнопка в меню.\n"
        "• <b>Достоверность:</b>\n"
        "  🟢 Высокая (официальные/платные утечки)\n"
        "  🟡 Средняя (парсинг/публичные базы)\n"
        "  🔴 Низкая (неверифицированные Telegram-боты)",
        parse_mode="HTML"
    )


@dp.message(F.text == "🕵️ TGSherlock")
async def cmd_sherlock(message: types.Message):
    panel_port = int(os.getenv("TGSHERLOCK_PORT") or "8765")
    panel_status = "🟢 работает" if await _port_open("127.0.0.1", panel_port) else "🔴 не запущена"
    if sherlock_bridge is not None:
        hook_url = f"http://{sherlock_bridge.host}:{sherlock_bridge.port}{sherlock_bridge.path}"
        bridge_status = f"🟢 приёмник включён → <code>{html.escape(hook_url)}</code>"
    else:
        bridge_status = "🔴 выключен (задайте <code>TGSHERLOCK_WEBHOOK_PORT</code> в .env)"

    await message.answer(
        f"🕵️ <b>TGSherlock</b> — локальная OSINT-панель "
        f"(мониторинг в реальном времени, алерты, извлечение email/телефонов/IP).\n\n"
        f"• Панель: <code>http://127.0.0.1:{panel_port}</code> — {panel_status}\n"
        f"• Запуск: <code>tools/run_tgsherlock.sh</code> (установка: <code>pipx install tgsherlock</code>)\n"
        f"• Мост «алерты → бот»: {bridge_status}\n\n"
        f"В панели задайте Webhook URL (Alerts), чтобы находки приходили сюда админу. "
        f"При первом запуске панель попросит TG API ID/HASH (те же, что в .env) и QR-вход.",
        parse_mode="HTML"
    )


@dp.message(F.text == "⚙️ Источники данных")
async def cmd_sources(message: types.Message):
    await message.answer(
        "⚙️ <b>Подключённые источники:</b>\nНажмите для переключения (🟢 Вкл / 🔴 Выкл):",
        reply_markup=get_sources_keyboard(registry),
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("toggle:"))
async def toggle_source_cb(call: types.CallbackQuery):
    # Имя источника может содержать ':' (например "TG:Telethon") — режем только по первому
    source_name = call.data.split(":", 1)[1]

    if ADMIN_ID != 0 and call.from_user.id != ADMIN_ID:
        await call.answer("⛔ Доступ запрещён (только для администратора)", show_alert=True)
        return

    new_state = registry.toggle(source_name)
    status_str = "включён" if new_state else "выключен"
    await call.answer(f"{source_name} {status_str}")

    # Оборачиваем в try-except, чтобы дабл-клики не роняли бота
    try:
        await call.message.edit_reply_markup(reply_markup=get_sources_keyboard(registry))
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            pass  # Игнорируем: клавиатура уже обновлена
        else:
            raise


@dp.message(F.text == "🔍 Начать поиск")
async def start_search_flow(message: types.Message):
    await message.answer("Выберите категорию запроса:", reply_markup=get_query_type_keyboard())


@dp.callback_query(F.data.startswith("type:"))
async def set_type_cb(call: types.CallbackQuery, state: FSMContext):
    qt_val = call.data.split(":")[1]
    await state.update_data(chosen_type=qt_val)
    await state.set_state(SearchState.waiting_for_query)

    await call.message.edit_text(
        f"Выбран тип: <b>{qt_val.upper()}</b>.\n"
        f"Введите значение для поиска (или отправьте /cancel):",
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "cancel_search")
async def cancel_search_cb(call: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("Поиск отменён.")


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=get_main_menu())


@dp.message(SearchState.waiting_for_query)
async def process_fsm_query(message: types.Message, state: FSMContext):
    data = await state.get_data()
    qt = QueryType(data["chosen_type"])
    val = message.text.strip()

    await state.clear()
    await execute_and_reply(message, qt, val)


@dp.message(F.text)
async def handle_direct_text(message: types.Message):
    val = message.text.strip()
    if val.startswith("/"):
        return
    qt = detect_query_type(val)
    await execute_and_reply(message, qt, val)


async def main():
    await registry.start_all()   # подключение долгоживущих ресурсов (Telethon-сессия и т.п.)
    if sherlock_bridge is not None:
        await sherlock_bridge.start()
    logger.info("Бот успешно запущен.")
    try:
        await dp.start_polling(bot)
    finally:
        if sherlock_bridge is not None:
            await sherlock_bridge.stop()
        await registry.stop_all()   # корректное закрытие соединений


if __name__ == "__main__":
    asyncio.run(main())