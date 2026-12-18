# راهنمای نصب ربات روی سرور مشتری (VPS لینوکس)

این راهنما برای نصب ربات هشدار طلا روی یک سرور مجازی لینوکس (Ubuntu 22.04/24.04) است.
ربات در حالت **polling** کار می‌کند؛ یعنی به پورت عمومی، دامنه یا SSL نیازی ندارد و
تنها باید سرور بتواند به اینترنت خروجی داشته باشد.

---

## ۱) سرور مناسب

| مورد | حداقل | پیشنهادی |
|---|---|---|
| CPU | 1 هسته | 1 هسته |
| رم | 1 GB | 2 GB |
| دیسک | 20 GB | 30 GB |
| سیستم‌عامل | Ubuntu 22.04 / 24.04 | Ubuntu 24.04 LTS |

مصرف واقعی ربات بسیار کم است (حافظه حدود 100–150 مگابایت). یک پلن 1 هسته / 1–2 گیگ کافی است.

> ⚠️ سرور باید به `tapi.bale.ai` (API بله) و `api.twelvedata.com` دسترسی خروجی داشته باشد.
> سرورهای داخل ایران معمولاً به بله دسترسی دارند؛ اگر به TwelveData دسترسی نداشتید،
> در `.env` مقدار `PRICE_SOURCE_PRIORITY` را طوری بگذارید که `okx_xaut,bybit_xaut` اول باشند.

---

## ۲) آپلود پروژه روی سرور

از روی کامپیوتر خودتان (فایل‌های `data/` و `.env` را هم منتقل کنید):

```bash
# روی کامپیوتر محلی، داخل پوشه پروژه:
scp -r . root@SERVER_IP:/opt/gold-alert-bot
```

یا اگر پروژه روی گیت‌هاب است، روی سرور:

```bash
git clone <repo-url> /opt/gold-alert-bot
```

سپس فایل `.env` را در `/opt/gold-alert-bot/.env` قرار دهید (از `.env.example` بسازید و
مقادیر واقعی را وارد کنید؛ `.env` هرگز نباید در گیت باشد).

---

## ۳) نصب با Docker (ساده‌ترین راه)

```bash
cd /opt/gold-alert-bot
docker compose up -d --build
docker compose logs -f --tail=50
```

دیتابیس در `./data/app.db` روی سرور می‌ماند (volume در `docker-compose.yml`).

## ۳-بدون Docker) نصب مستقیم با systemd

```bash
cd /opt/gold-alert-bot
sudo apt update && sudo apt install -y python3-venv python3-pip
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/python -m alembic upgrade head
```

ساخت سرویس systemd:

```bash
sudo tee /etc/systemd/system/gold-alert-bot.service > /dev/null <<'EOF'
[Unit]
Description=Gold Alert Bot (Bale)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/gold-alert-bot
EnvironmentFile=/opt/gold-alert-bot/.env
ExecStart=/opt/gold-alert-bot/.venv/bin/python -m app.main
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now gold-alert-bot
sudo systemctl status gold-alert-bot
sudo journalctl -u gold-alert-bot -f
```

---

## ۴) نکته‌های مهم

1. **فقط یک نسخه از ربات روشن باشد.** قبل از روشن کردن نسخه سرور، ربات روی کامپیوتر خودتان را خاموش کنید
   (دو نسخه با یک توکن، آپدیت‌های بله را بین خودشان گم می‌کنند).
2. **دیتابیس را منتقل کنید:** فایل `data/app.db` را از کامپیوتر محلی به سرور کپی کنید تا هشدارها،
   تنظیمات و وضعیت فعلی از دست نرود.
3. **پشتیبان‌گیری:** ربات به‌صورت پیش‌فرض هر روز از دیتابیس بکاپ می‌گیرد (`data/backups`).
4. **به‌روزرسانی:** بعد از `git pull` کافی است `docker compose up -d --build` یا
   `sudo systemctl restart gold-alert-bot` را اجرا کنید.
5. **پنل وب (اختیاری):** اگر پنل وب را می‌خواهید، در `.env` مقدار `WEB_PANEL_ENABLED=true` و
   `WEB_ADMIN_TOKEN=...` را بگذارید و پورت 8080 را فقط روی loopback نگه دارید
   (دسترسی از بیرون با SSH tunnel یا reverse proxy امن).
6. **ساعت سرور:** سرور باید ساعت دقیق داشته باشد (`timedatectl`). ربات برای تشخیص قیمت کهنه به زمان
   درست نیاز دارد.

---

## ۵) چک‌لیست تحویل

- [ ] سرور لینوکس با دسترسی SSH
- [ ] پورت خروجی به `tapi.bale.ai` و `api.twelvedata.com` باز است
- [ ] `.env` با `BALE_BOT_TOKEN`، `ADMIN_CHAT_IDS`، `TWELVEDATA_API_KEY`، `FREE_PLAN_MODE=true`، `PRICE_POLL_INTERVAL_SEC=120`
- [ ] `data/app.db` منتقل شده
- [ ] ربات محلی خاموش است
- [ ] سرویس با `Restart=always` یا `restart: unless-stopped` اجرا می‌شود
- [ ] در بله، `/start` و «وضعیت» جواب می‌دهند و قیمت به‌روز نشان داده می‌شود
