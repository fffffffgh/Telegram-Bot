import asyncio
import json
import logging

from core.models import QueryType, ProviderMeta, Result
from core.provider import SourceProvider

logger = logging.getLogger(__name__)


class LeakerProvider(SourceProvider):
    """
    Обёртка над CLI «leaker» (github.com/vflame6/leaker) — агрегатор утечек
    по email / username / телефону (17 источников, дедупликация внутри утилиты).

    Запуск (по документации утилиты):
        <LEAKER_PATH> <type> <value> -j        # например: leaker email user@example.com -j
    -j (--json) = JSONL: одна строка stdout = один JSON-объект записи.
    Стандартные поля записи: email, username, password, ip, phone, name,
    database, url; доп. поля источников — во вложенном ключе "extra".

    Путь к бинарнику — ENV LEAKER_PATH (например C:\\Users\\...\\go\\bin\\leaker.exe).
    Код выхода 2 = ошибка конфигурации (provider-config.yaml / API-ключи источников).

    Windows: create_subprocess_exec работает с дефолтным ProactorEventLoop (Python 3.8+),
    дополнительная настройка не нужна.
    """

    SUPPORTED = {QueryType.PHONE, QueryType.EMAIL, QueryType.USERNAME}

    # CONFIG: QueryType -> подкоманда leaker
    TYPE_MAP = {
        QueryType.PHONE: "phone",
        QueryType.EMAIL: "email",
        QueryType.USERNAME: "username",
    }

    def __init__(self, tool_path: str | None = None, timeout: float = 25.0):
        self.tool_path = tool_path if (tool_path and tool_path.strip()) else None
        self.timeout = timeout   # должен быть меньше таймаута SearchOrchestrator (30 с)

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="Leaker",
            query_types=list(self.SUPPORTED),
            is_paid=False,
            description="CLI-агрегатор утечек leaker (email/username/phone, JSONL через -j)"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.tool_path:
            logger.debug("[Leaker] LEAKER_PATH не задан, поиск пропущен")
            return []

        cmd = [self.tool_path, self.TYPE_MAP[query_type], query_value.strip(), "-j"]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            logger.error("[Leaker] Файл не найден: %s (проверьте LEAKER_PATH)", self.tool_path)
            return []
        except Exception as exc:
            logger.error("[Leaker] Не удалось запустить процесс: %s", exc)
            return []

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except asyncio.TimeoutError:
            logger.warning("[Leaker] Таймаут (%s с) — процесс убивается", self.timeout)
            try:
                proc.kill()
                await proc.communicate()   # дождаться завершения и не оставить зомби
            except Exception:
                pass
            return []
        except Exception as exc:
            logger.error("[Leaker] Ошибка чтения вывода: %s", exc)
            return []

        if proc.returncode == 2:
            logger.error(
                "[Leaker] Код выхода 2 — ошибка конфигурации "
                "(provider-config.yaml / API-ключи источников)"
            )
            return []
        if proc.returncode != 0:
            err = (stderr or b"").decode("utf-8", errors="replace").strip()[:300]
            logger.error("[Leaker] Код выхода %s: %s", proc.returncode, err)
            return []

        return self._parse(stdout or b"", query_type, query_value)

    # --- Парсинг JSONL ---

    def _parse(self, stdout: bytes, query_type: QueryType, query_value: str) -> list[Result]:
        results: list[Result] = []
        seen: set[tuple[str, str]] = set()
        skipped = 0

        for line in stdout.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                skipped += 1      # не-JSON строки (логи и пр.) — игнорируем
                continue

            raw = record if isinstance(record, dict) else {"raw": record}
            for field, value in self._fields(record):
                key = (field, value)
                if key in seen:   # одна и та же почта в пяти утечках — одно совпадение
                    continue
                seen.add(key)
                results.append(Result(
                    source_name="Leaker",
                    query_type=query_type,
                    query_value=query_value,
                    field=field,
                    value=value,
                    confidence=0.8,
                    raw=raw
                ))

        if skipped:
            logger.debug("[Leaker] Пропущено не-JSON строк: %s", skipped)
        return results

    def _fields(self, record) -> list[tuple[str, str]]:
        """Плоские пары «поле: значение» из записи; вложенный 'extra' разворачивается."""
        if isinstance(record, list):
            out: list[tuple[str, str]] = []
            for item in record:
                out.extend(self._fields(item))
            return out
        if not isinstance(record, dict):
            return []

        out = []
        for key, value in record.items():
            if value in (None, ""):
                continue
            if key == "extra" and isinstance(value, dict):
                # доп. поля источников (date, stealer_family, ip_geo, ...)
                for extra_key, extra_val in value.items():
                    text = self._scalar(extra_val)
                    if text:
                        out.append((str(extra_key), text))
                continue
            text = self._scalar(value)
            if text:
                out.append((str(key), text))
        return out

    @staticmethod
    def _scalar(value) -> str:
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value).strip()
