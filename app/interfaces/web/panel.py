"""Optional FastAPI web panel + webhook endpoint.

* Disabled by default: when the live ``web_panel_enabled`` setting is false and
  update mode is ``polling`` the panel server is not running and no port is open.
* When enabled, binds to ``WEB_PANEL_HOST`` (default 127.0.0.1). Put it behind a
  reverse proxy with HTTPS for external access.
* Auth: ``WEB_ADMIN_TOKEN`` from ENV is exchanged for an HttpOnly SameSite=Lax
  cookie holding a signed, expiring session nonce. Every POST form is protected
  by a CSRF token bound to that nonce; login attempts are rate-limited.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import secrets
import threading
import time
from urllib.parse import urlencode

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from app.application.errors import UserError
from app.container import Container
from app.domain.enums import AlertStatus
from app.domain.pricing import format_distance, format_price
from app.domain.timeutils import ensure_utc, to_local
from app.infrastructure.db import repositories as repo
from app.interfaces.bot import templates

SETTING_FORM_KEYS = (
    "free_plan_mode",
    "price_poll_interval_sec",
    "default_proximity_pips",
    "pip_size_xauusd",
    "price_field",
    "price_source_priority",
    "timezone",
    "web_panel_enabled",
    "default_main_title",
    "default_sub_title",
    "disclaimer_text",
    "price_stale_after_sec",
    "spike_threshold_pct",
    "spike_reference_max_age_sec",
    "admin_alert_cooldown_sec",
    "log_retention_days",
    "max_alerts_per_user",
    "user_rate_limit_per_min",
    "outbox_max_attempts",
)

LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SEC = 300

_STYLE = """
body{font-family:Tahoma,Verdana,sans-serif;background:#f5f6f8;color:#1f2937;margin:0;padding:24px;direction:rtl}
.card{background:#fff;border-radius:10px;padding:16px 20px;margin-bottom:16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 12px}h2{font-size:16px;margin:0 0 10px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right}
th{background:#f9fafb}input,select,textarea{padding:6px 8px;border:1px solid #d1d5db;border-radius:6px;font-family:inherit;width:100%;box-sizing:border-box}
button{padding:6px 12px;border:0;border-radius:6px;background:#2563eb;color:#fff;cursor:pointer;font-family:inherit}
button.danger{background:#dc2626}button.secondary{background:#6b7280}button.link{background:none;color:#2563eb;padding:0}
.msg{padding:8px 12px;border-radius:6px;margin-bottom:12px}.ok{background:#dcfce7}.err{background:#fee2e2}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:10px}
label{font-size:12px;color:#4b5563;display:block;margin-bottom:4px}
.muted{color:#6b7280;font-size:12px}.badge{padding:2px 8px;border-radius:999px;background:#e5e7eb;font-size:12px}
"""


def _esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""))


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'><title>{_esc(title)}</title>"
        f"<style>{_STYLE}</style></head><body>{body}</body></html>"
    )


class LoginRateLimiter:
    """Small in-memory per-IP limiter for failed login attempts."""

    def __init__(self, max_attempts: int = LOGIN_MAX_ATTEMPTS, window_sec: int = LOGIN_WINDOW_SEC) -> None:
        self._max = max_attempts
        self._window = window_sec
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            attempts = [t for t in self._failures.get(key, []) if now - t < self._window]
            self._failures[key] = attempts
            return len(attempts) >= self._max

    def record_failure(self, key: str) -> None:
        with self._lock:
            self._failures.setdefault(key, []).append(time.monotonic())

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def create_app(container: Container, *, webhook_enabled: bool = False, panel_controller=None) -> FastAPI:
    env = container.env
    secret = env.web_admin_token
    secret_bytes = secret.encode("utf-8")
    session_ttl = int(env.web_session_ttl_sec)
    login_limiter = LoginRateLimiter()

    def panel_enabled() -> bool:
        return bool(container.settings.get("web_panel_enabled"))

    def _sign(purpose: str, payload: str) -> str:
        return hmac.new(secret_bytes, f"{purpose}:{payload}".encode("utf-8"), hashlib.sha256).hexdigest()

    def _csrf_for(nonce: str) -> str:
        return _sign("csrf", nonce)[:32]

    def _is_https(request: Request) -> bool:
        forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return request.url.scheme == "https" or forwarded == "https"

    def _csrf_nonce(request: Request) -> str | None:
        raw = request.cookies.get("panel_csrf", "")
        parts = raw.split(".")
        if len(parts) != 2:
            return None
        nonce, sig = parts
        if not nonce or not hmac.compare_digest(sig, _sign("csrf_cookie", nonce)):
            return None
        return nonce

    def _session_nonce(request: Request) -> str | None:
        if not secret:
            return None
        raw = request.cookies.get("panel_session", "")
        parts = raw.split(".")
        if len(parts) != 3:
            return None
        nonce, ts_text, sig = parts
        try:
            issued = int(ts_text)
        except ValueError:
            return None
        if abs(time.time() - issued) > session_ttl:
            return None
        if not hmac.compare_digest(sig, _sign("session", f"{nonce}:{ts_text}")):
            return None
        return nonce

    def is_authed(request: Request) -> bool:
        return _session_nonce(request) is not None

    def csrf_token_for(request: Request) -> str:
        nonce = _session_nonce(request) or _csrf_nonce(request)
        return _csrf_for(nonce) if nonce else ""

    def csrf_ok(form, request: Request) -> bool:  # noqa: ANN001
        expected = csrf_token_for(request)
        return bool(expected) and hmac.compare_digest(str(form.get("csrf", "")), expected)

    def _require_enabled() -> None:
        if not panel_enabled():
            raise HTTPException(status_code=404, detail="Not Found")

    app = FastAPI(title="Gold Alert Bot", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health() -> dict:
        info: dict = {
            "status": "ok",
            "panel": panel_enabled(),
            "webhook": webhook_enabled,
            "price": None,
            "source": None,
            "outbox": {},
        }
        try:
            status_info = container.prices.status()
            price = status_info.get("price")
            quote = status_info.get("quote")
            info["price"] = str(price) if price is not None else None
            info["source"] = status_info.get("source")
            if quote is not None:
                age = (container.now() - ensure_utc(quote.timestamp)).total_seconds()
                info["price_age_sec"] = int(age)
            with container.session_factory() as session:
                info["outbox"] = repo.count_outbox_by_status(session)
        except Exception:  # noqa: BLE001 - health must always answer
            info["status"] = "degraded"
        return info

    # ------------------------------------------------------------------ webhook
    if webhook_enabled:

        @app.post("/webhook")
        @app.post("/webhook/{secret_path}")
        async def webhook(request: Request, secret_path: str | None = None) -> dict:
            expected = env.bale_webhook_secret
            if expected:
                header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                header_ok = hmac.compare_digest(header, expected)
                path_ok = bool(secret_path) and hmac.compare_digest(secret_path or "", expected)
                if not (header_ok or path_ok):
                    raise HTTPException(status_code=403, detail="forbidden")
            try:
                update = await request.json()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail="invalid json") from exc
            # Handling does blocking DB/HTTP work: keep the event loop free.
            await run_in_threadpool(container.router.handle_update, update)
            return {"ok": True}

    # ------------------------------------------------------------------ auth pages
    def login_page(nonce: str, error: str | None = None) -> HTMLResponse:
        error_html = f"<div class='msg err'>{_esc(error)}</div>" if error else ""
        csrf = _csrf_for(nonce)
        body = (
            "<div class='card' style='max-width:420px;margin:60px auto'>"
            "<h1>🔐 ورود به پنل مدیریت ربات طلا</h1>"
            f"{error_html}"
            "<form method='post' action='/login'>"
            f"<input type='hidden' name='csrf' value='{csrf}'>"
            "<label>توکن مدیر (WEB_ADMIN_TOKEN)</label>"
            "<input type='password' name='token' autocomplete='off' required>"
            "<div style='margin-top:12px'><button type='submit'>ورود</button></div>"
            "</form></div>"
        )
        return _page("ورود", body)

    def _with_csrf_cookie(response: HTMLResponse, request: Request, nonce: str) -> HTMLResponse:
        if _csrf_nonce(request) != nonce:
            response.set_cookie(
                "panel_csrf",
                f"{nonce}.{_sign('csrf_cookie', nonce)}",
                max_age=86400,
                httponly=True,
                samesite="lax",
                secure=_is_https(request),
            )
        return response

    @app.get("/login")
    def login_get(request: Request):
        _require_enabled()
        if is_authed(request):
            return RedirectResponse("/", status_code=303)
        if not secret:
            return _page(
                "ورود",
                "<div class='card'><h1>پنل وب</h1><div class='msg err'>"
                "متغیر محیطی WEB_ADMIN_TOKEN تنظیم نشده است؛ ورود به پنل ممکن نیست.</div></div>",
            )
        nonce = _csrf_nonce(request) or secrets.token_urlsafe(16)
        return _with_csrf_cookie(login_page(nonce), request, nonce)

    @app.post("/login")
    async def login_post(request: Request):
        _require_enabled()
        client_key = request.client.host if request.client else "unknown"
        if login_limiter.is_blocked(client_key):
            nonce = _csrf_nonce(request) or secrets.token_urlsafe(16)
            response = _with_csrf_cookie(
                login_page(nonce, "تلاش‌های ناموفق زیاد بود؛ چند دقیقه صبر کنید."), request, nonce
            )
            response.status_code = 429
            return response
        form = await request.form()
        nonce = _csrf_nonce(request)
        if nonce is None or not csrf_ok(form, request):
            nonce = nonce or secrets.token_urlsafe(16)
            return _with_csrf_cookie(login_page(nonce, "درخواست نامعتبر است (CSRF)."), request, nonce)
        token = str(form.get("token", ""))
        if secret and hmac.compare_digest(token, secret):
            login_limiter.reset(client_key)
            issued = int(time.time())
            sig = _sign("session", f"{nonce}:{issued}")
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(
                "panel_session",
                f"{nonce}.{issued}.{sig}",
                max_age=session_ttl,
                httponly=True,
                samesite="lax",
                secure=_is_https(request),
            )
            return response
        login_limiter.record_failure(client_key)
        return _with_csrf_cookie(login_page(nonce, "توکن نامعتبر است."), request, nonce)

    @app.post("/logout")
    async def logout(request: Request):
        _require_enabled()
        form = await request.form()
        response = RedirectResponse("/login", status_code=303)
        if csrf_ok(form, request):
            response.delete_cookie("panel_session")
            response.delete_cookie("panel_csrf")
        return response

    # ------------------------------------------------------------------ panel pages
    def nav_html(csrf: str) -> str:
        return (
            "<div class='card' style='display:flex;justify-content:space-between;align-items:center'>"
            "<strong>🥇 پنل مدیریت ربات هشدار طلا</strong><span>"
            "<a href='/'>داشبورد</a> | <a href='/logs'>لاگ‌ها</a> | "
            f"<form method='post' action='/logout' style='display:inline'>"
            f"<input type='hidden' name='csrf' value='{csrf}'>"
            "<button class='secondary' type='submit'>خروج</button></form></span></div>"
        )

    @app.get("/")
    def dashboard(
        request: Request,
        status: str | None = None,
        msg: str | None = None,
        err: str | None = None,
        page: int = 0,
    ):
        _require_enabled()
        if not is_authed(request):
            return RedirectResponse("/login", status_code=303)
        csrf = csrf_token_for(request)
        tz_name = str(container.settings.get("timezone"))
        status_info = container.prices.status()
        quote = status_info.get("quote")
        price = status_info.get("price")
        if quote is not None and price is not None:
            price_html = (
                f"<div style='font-size:26px;font-weight:bold'>{_esc(format_price(price))}</div>"
                f"<div class='muted'>منبع: {_esc(status_info.get('source'))} • زمان: "
                f"{_esc(to_local(status_info.get('received_at'), tz_name))}</div>"
            )
        else:
            price_html = "<div class='muted'>قیمت معتبری هنوز دریافت نشده است.</div>"

        health_rows = []
        for name, item in (status_info.get("health") or {}).items():
            label = templates.SOURCE_STATUS_LABELS.get(item.status.value, str(item.status))
            error = f" — {_esc(item.last_error)}" if item.last_error else ""
            health_rows.append(f"<tr><td>{_esc(name)}</td><td>{_esc(label)}{error}</td></tr>")

        filter_status = status if status in {s.value for s in AlertStatus} else None
        page_size = 50
        page_obj = container.alerts.list_all_alerts(page=page, status=filter_status, page_size=page_size)
        alert_rows = []
        for alert in page_obj.items:
            toggle_label = "غیرفعال کردن" if alert.enabled else "فعال کردن"
            alert_rows.append(
                "<tr>"
                f"<td>#{alert.id}</td><td>{_esc(alert.owner_chat_id)}</td>"
                f"<td>{_esc(templates.direction_label(alert.direction))}</td>"
                f"<td>{_esc(format_price(alert.target_price))}</td>"
                f"<td>{_esc(format_distance(alert.proximity_pips))} پیپ</td>"
                f"<td>{_esc(templates.status_label(alert.status))}</td>"
                f"<td>{_esc(alert.main_title or '—')}</td>"
                "<td>"
                f"<form method='post' action='/alerts/{alert.id}/toggle' style='display:inline'>"
                f"<input type='hidden' name='csrf' value='{csrf}'>"
                f"<button type='submit'>{toggle_label}</button></form> "
                f"<form method='post' action='/alerts/{alert.id}/delete' style='display:inline' "
                "onsubmit=\"return confirm('حذف این هشدار؟')\">"
                f"<input type='hidden' name='csrf' value='{csrf}'>"
                "<button type='submit' class='danger'>حذف</button></form>"
                "</td></tr>"
            )
        alerts_table = (
            "<table><tr><th>شناسه</th><th>کاربر</th><th>جهت</th><th>هدف</th><th>فاصله</th>"
            "<th>وضعیت</th><th>عنوان اصلی</th><th>عملیات</th></tr>"
            + ("".join(alert_rows) or "<tr><td colspan='8' class='muted'>هشداری ثبت نشده است.</td></tr>")
            + "</table>"
        )
        pager_parts = []
        base_params: dict[str, str] = {}
        if filter_status:
            base_params["status"] = filter_status
        if page_obj.has_prev:
            pager_parts.append(
                f"<a href='/?{urlencode({**base_params, 'page': page_obj.page - 1})}'>« قبلی</a>"
            )
        pager_parts.append(f"<span class='muted'>صفحهٔ {page_obj.page + 1} از {page_obj.pages}</span>")
        if page_obj.has_next:
            pager_parts.append(
                f"<a href='/?{urlencode({**base_params, 'page': page_obj.page + 1})}'>بعدی »</a>"
            )
        pager_html = "<div style='margin-top:8px;display:flex;gap:12px;align-items:center'>" + " ".join(pager_parts) + "</div>"

        filter_form = (
            "<form method='get' action='/' style='margin-bottom:10px;display:flex;gap:8px;align-items:center'>"
            "<select name='status' style='width:auto'>"
            "<option value=''>همهٔ وضعیت‌ها</option>"
            + "".join(
                f"<option value='{s.value}' {'selected' if filter_status == s.value else ''}>"
                f"{_esc(templates.STATUS_LABELS[s.value])}</option>"
                for s in AlertStatus
            )
            + "</select><button type='submit'>فیلتر</button></form>"
        )

        with container.session_factory() as session:
            outbox_counts = repo.count_outbox_by_status(session)
        failed_count = outbox_counts.get("failed", 0)
        queued_count = outbox_counts.get("queued", 0) + outbox_counts.get("sending", 0)
        outbox_html = (
            f"<div class='card'><h2>📤 صف ارسال پیام‌ها</h2>"
            f"<div class='muted'>در صف: {queued_count} • ناموفق: {failed_count}</div>"
            + (
                f"<form method='post' action='/outbox/retry' style='margin-top:8px'>"
                f"<input type='hidden' name='csrf' value='{csrf}'>"
                "<button type='submit'>🔁 ارسال دوبارهٔ پیام‌های ناموفق</button></form>"
                if failed_count
                else ""
            )
            + "</div>"
        )

        values = container.settings.get_all()
        fields_html = []
        for key in SETTING_FORM_KEYS:
            spec = container.settings.spec(key)
            value = values.get(key)
            if spec.kind == "choice":
                options = "".join(
                    f"<option value='{c}' {'selected' if str(value) == c else ''}>{c}</option>"
                    for c in spec.choices
                )
                input_html = f"<select name='{key}'>{options}</select>"
            elif spec.kind == "bool":
                options = "".join(
                    f"<option value='{v}' {'selected' if bool(value) == (v == '1') else ''}>{label}</option>"
                    for v, label in (("1", "فعال"), ("0", "غیرفعال"))
                )
                input_html = f"<select name='{key}'>{options}</select>"
            elif key in ("disclaimer_text", "default_main_title", "default_sub_title"):
                input_html = f"<textarea name='{key}' rows='2'>{_esc(container.settings.display(key, value))}</textarea>"
            else:
                input_html = f"<input name='{key}' value='{_esc(container.settings.display(key, value))}'>"
            fields_html.append(f"<div><label>{_esc(spec.label)}</label>{input_html}</div>")

        messages = ""
        if msg:
            messages += f"<div class='msg ok'>{_esc(msg)}</div>"
        if err:
            messages += f"<div class='msg err'>{_esc(err)}</div>"

        body = (
            nav_html(csrf)
            + messages
            + f"<div class='card'><h2>💰 وضعیت قیمت XAUUSD</h2>{price_html}"
            + "<table style='margin-top:10px'><tr><th>منبع</th><th>وضعیت</th></tr>"
            + ("".join(health_rows) or "<tr><td colspan='2' class='muted'>منبعی نیست</td></tr>")
            + "</table></div>"
            + outbox_html
            + f"<div class='card'><h2>📋 هشدارها ({page_obj.total})</h2>{filter_form}{alerts_table}{pager_html}</div>"
            + "<div class='card'><h2>⚙️ تنظیمات</h2><form method='post' action='/settings'>"
            + f"<input type='hidden' name='csrf' value='{csrf}'>"
            + "<div class='grid'>"
            + "".join(fields_html)
            + "</div><div style='margin-top:12px'><button type='submit'>ذخیرهٔ تنظیمات</button></div>"
            + "</form></div>"
        )
        return _page("داشبورد", body)

    @app.post("/alerts/{alert_id}/toggle")
    async def alert_toggle(alert_id: int, request: Request):
        _require_enabled()
        if not is_authed(request):
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        if not csrf_ok(form, request):
            return _page("خطا", "<div class='card'><div class='msg err'>CSRF error</div></div>")
        alert = container.alerts.get_alert(alert_id)
        if alert is not None:
            try:
                container.alerts.toggle_alert(
                    alert_id, actor_chat_id=alert.owner_chat_id, enabled=not alert.enabled, is_admin=True
                )
            except UserError as exc:
                return RedirectResponse("/?" + urlencode({"err": exc.message}), status_code=303)
        return RedirectResponse("/?" + urlencode({"msg": f"وضعیت هشدار #{alert_id} تغییر کرد."}), status_code=303)

    @app.post("/alerts/{alert_id}/delete")
    async def alert_delete(alert_id: int, request: Request):
        _require_enabled()
        if not is_authed(request):
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        if not csrf_ok(form, request):
            return _page("خطا", "<div class='card'><div class='msg err'>CSRF error</div></div>")
        alert = container.alerts.get_alert(alert_id)
        if alert is not None:
            container.alerts.delete_alert(alert_id, actor_chat_id=alert.owner_chat_id, is_admin=True)
        return RedirectResponse("/?" + urlencode({"msg": f"هشدار #{alert_id} حذف شد."}), status_code=303)

    @app.post("/outbox/retry")
    async def outbox_retry(request: Request):
        _require_enabled()
        if not is_authed(request):
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        if not csrf_ok(form, request):
            return _page("خطا", "<div class='card'><div class='msg err'>CSRF error</div></div>")
        count = container.notifier.retry_failed()
        return RedirectResponse(
            "/?" + urlencode({"msg": f"{count} پیام ناموفق دوباره در صف ارسال قرار گرفت."}), status_code=303
        )

    @app.post("/settings")
    async def settings_save(request: Request, background_tasks: BackgroundTasks):
        _require_enabled()
        if not is_authed(request):
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        if not csrf_ok(form, request):
            return _page("خطا", "<div class='card'><div class='msg err'>CSRF error</div></div>")
        errors: list[str] = []
        saved = 0
        panel_toggled = False
        for key in SETTING_FORM_KEYS:
            if key not in form:
                continue
            raw = str(form.get(key, ""))
            if key == "free_plan_mode":
                # Applied last so it wins over a simultaneously posted interval.
                continue
            try:
                old, new = container.settings.set(key, raw, actor="web_panel")
                saved += 1
                if key == "web_panel_enabled" and old != new:
                    panel_toggled = True
            except UserError as exc:
                errors.append(f"{key}: {exc.message}")
        if "free_plan_mode" in form:
            free_raw = str(form.get("free_plan_mode", "")).strip().lower()
            container.settings.set_free_plan(
                free_raw in ("1", "true", "on", "yes", "فعال"), actor="web_panel"
            )
            saved += 1
        if panel_toggled and panel_controller is not None:
            background_tasks.add_task(panel_controller.sync)
        params: dict[str, str] = {"msg": f"{saved} تنظیم ذخیره شد."}
        if errors:
            params["err"] = " | ".join(errors)
        return RedirectResponse("/?" + urlencode(params), status_code=303)

    @app.get("/logs")
    def logs_page(request: Request):
        _require_enabled()
        if not is_authed(request):
            return RedirectResponse("/login", status_code=303)
        csrf = csrf_token_for(request)
        tz_name = str(container.settings.get("timezone"))
        events = container.events.recent(100)
        rows = "".join(
            "<tr>"
            f"<td>{_esc(to_local(event.created_at, tz_name))}</td>"
            f"<td>{_esc(event.level)}</td>"
            f"<td>{_esc(event.event_type)}</td>"
            f"<td>{_esc(event.actor)}</td>"
            f"<td>{_esc(event.message)}</td>"
            "</tr>"
            for event in events
        )
        body = (
            nav_html(csrf)
            + "<div class='card'><h2>📜 آخرین رویدادها</h2><table>"
            "<tr><th>زمان</th><th>سطح</th><th>نوع</th><th>عامل</th><th>پیام</th></tr>"
            + (rows or "<tr><td colspan='5' class='muted'>رویدادی نیست</td></tr>")
            + "</table></div>"
        )
        return _page("لاگ‌ها", body)

    return app
