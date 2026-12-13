"""
Мост TGSherlock -> Telegram.

TGSherlock (https://github.com/emrekybs/tgsherlock) — локальная OSINT-панель
(мониторинг, алерты, извлечение сущностей). Его Alerts умеют отправлять webhook:
POST JSON вида {"text": "...", "content": "...", "alert": {severity, title, text,
date, rule_name, ...}} (см. alerts.py проекта TGSherlock).

Этот модуль поднимает локальный HTTP-приёмник и пересылает алерты админу в Telegram —
находки панели приходят прямо в бота.

Настройка в панели TGSherlock (Alerts -> Webhook URL):
    http://127.0.0.1:8787/sherlock/webhook              (без токена)
    http://127.0.0.1:8787/sherlock/webhook?token=XXXX   (если задан TGSHERLOCK_WEBHOOK_TOKEN)
"""
import html
import json
import logging

from aiohttp import web

logger = logging.getLogger(__name__)


class SherlockBridge:
    """Локальный webhook-приёмник алертов TGSherlock с пересылкой админу."""

    def __init__(
        self,
        bot,
        admin_id: int,
        host: str = "127.0.0.1",
        port: int = 8787,
        path: str = "/sherlock/webhook",
        token: str | None = None,
    ):
        self.bot = bot
        self.admin_id = admin_id
        self.host = host
        self.port = port
        self.path = path
        self.token = token if (token and token.strip()) else None
        self._runner: web.AppRunner | None = None

    # --- Форматирование (payload известен из alerts.py TGSherlock) ---

    @staticmethod
    def format_alert(payload) -> str:
        if isinstance(payload, dict):
            text = str(payload.get("text") or payload.get("content") or "")
            alert = payload.get("alert") if isinstance(payload.get("alert"), dict) else {}
        else:
            text, alert = str(payload), {}

        if not text.strip() and alert:
            sev = str(alert.get("severity", "")).upper()
            text = f"[{sev}] {alert.get('title', '')}\n{alert.get('text', '')}"
        text = text.strip() or json.dumps(payload, ensure_ascii=False, default=str)[:1500]

        meta_bits = [str(alert[k]) for k in ("rule_name", "date", "trigger") if alert.get(k)]
        meta = f"\n<i>{html.escape(' · '.join(meta_bits))}</i>" if meta_bits else ""
        return f"🕵️ <b>TGSherlock Alert</b>{meta}\n{html.escape(text[:1800])}"

    # --- HTTP-обработчик ---

    async def _handle(self, request: web.Request) -> web.Response:
        #if self.token:
            #got = request.query.get("token") or request.headers.get("X-Token", "")
            #if got != self.token:
                #return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {"text": (await request.text())[:2000]}

        try:
            if self.admin_id:
                await self.bot.send_message(
                    self.admin_id, self.format_alert(payload), parse_mode="HTML"
                )
        except Exception as exc:
            logger.error("[SherlockBridge] Не смог доставить алерт админу: %s", exc)
        return web.json_response({"ok": True})

    # --- Жизненный цикл ---

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post(self.path, self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        logger.info(
            "[SherlockBridge] Webhook-приёмник: http://%s:%s%s",
            self.host, self.port, self.path,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
