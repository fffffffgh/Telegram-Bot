#!/usr/bin/env bash
# Запуск панели TGSherlock (https://github.com/emrekybs/tgsherlock) рядом с ботом.
# Установка:  pipx install tgsherlock   (при необходимости: pipx ensurepath)
# Панель:     http://127.0.0.1:${TGSHERLOCK_PORT:-8765}
set -euo pipefail

PORT="${TGSHERLOCK_PORT:-8765}"
HOOK_PORT="${TGSHERLOCK_WEBHOOK_PORT:-8787}"

if ! command -v tgsherlock >/dev/null 2>&1; then
    echo "❌ tgsherlock не найден. Установите:"
    echo "   pipx install tgsherlock"
    exit 1
fi

echo "🕵️  TGSherlock:  http://127.0.0.1:${PORT}"
echo "   Webhook для бота (задайте в Alerts панели):"
echo "   http://127.0.0.1:${HOOK_PORT}/sherlock/webhook"
exec tgsherlock --port "$PORT" "$@"
