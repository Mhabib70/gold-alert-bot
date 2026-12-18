@echo off
REM اجرای محلی ربات در ویندوز (cmd)
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv" (
  echo Creating virtual environment...
  python -m venv .venv
)
call .venv\Scripts\activate.bat

echo Installing dependencies...
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -e ".[dev]"

if not exist ".env" (
  echo .env file not found. Copy .env.example to .env and fill BALE_BOT_TOKEN and ADMIN_CHAT_IDS.
  exit /b 1
)

echo Running migrations...
python -m alembic upgrade head
if errorlevel 1 exit /b 1

echo Starting bot...
python -m app.main
