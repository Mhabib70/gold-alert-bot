#!/usr/bin/env bash
# اجرای محلی ربات: ساخت venv، نصب وابستگی‌ها، اجرای migration و شروع سرویس
set -euo pipefail
cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi

if [ ! -d ".venv" ]; then
  echo "→ ساخت محیط مجازی .venv ..."
  "$PYTHON_BIN" -m venv .venv
fi

# فعال‌سازی venv (لینوکس/مک: bin/activate ، ویندوز Git Bash: Scripts/activate)
if [ -f ".venv/bin/activate" ]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
else
  # shellcheck disable=SC1091
  source .venv/Scripts/activate
fi

echo "→ نصب وابستگی‌ها ..."
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -e ".[dev]"

if [ ! -f ".env" ]; then
  echo "⚠️  فایل .env پیدا نشد. آن را از .env.example بسازید و BALE_BOT_TOKEN و ADMIN_CHAT_IDS را پر کنید."
  exit 1
fi

echo "→ بارگذاری .env و اجرای migration ..."
set -a
# shellcheck disable=SC1091
source .env
set +a
python -m alembic upgrade head

echo "→ شروع ربات ..."
exec python -m app.main
