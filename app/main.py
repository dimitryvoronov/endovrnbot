"""Starlette backend: Mini App frontend + JSON API + PDF report, and the
MAX bot (onboarding /start) served in-process via webhook or polling.

Run:  uvicorn app.main:app --port 8000        (single worker)
"""
import contextlib
import json
import logging
from datetime import datetime, timezone

from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .auth import AuthError, user_from_request
from .bot import MaxBot
from .config import (BASE_DIR, BOT_MODE, BOT_TOKEN, MAX_WEBHOOK_SECRET,
                     MEDIA_DIR, WEBAPP_URL)
from .db import (init_db, insert_entry, list_entries, record_error, update_profile,
                 upsert_user)
from .media import MAX_UPLOAD_BYTES, save_upload
from .report.aggregate import aggregate, alerts, window
from .report.pdf import build_report

WEB_DIR = BASE_DIR / "web"
init_db()

_UPDATE_TYPES = ["message_created", "message_callback", "bot_started"]
_bot = {}  # holds the running MaxBot
log = logging.getLogger(__name__)


def _record_error(uid, category):
    try:
        record_error(uid, category)
    except Exception:
        log.exception('Could not save diagnostic event')


@contextlib.asynccontextmanager
async def lifespan(_app):
    bot = None
    if BOT_TOKEN:
        bot = MaxBot()
        _bot["app"] = bot
        hook = f"{WEBAPP_URL.rstrip('/')}/max/webhook"
        if BOT_MODE == "webhook" and WEBAPP_URL and MAX_WEBHOOK_SECRET:
            with contextlib.suppress(Exception):
                await bot.client.subscribe(hook, MAX_WEBHOOK_SECRET, types=_UPDATE_TYPES)
        else:  # polling: outbound only
            with contextlib.suppress(Exception):
                await bot.client.unsubscribe(hook)
            await bot.start_polling()
    try:
        yield
    finally:
        if bot:
            if BOT_MODE == "webhook" and WEBAPP_URL:
                with contextlib.suppress(Exception):
                    await bot.client.unsubscribe(f"{WEBAPP_URL.rstrip('/')}/max/webhook")
            await bot.aclose()
            _bot.pop("app", None)


async def max_webhook(request):
    if request.headers.get("x-max-bot-api-secret") != MAX_WEBHOOK_SECRET:
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    bot = _bot.get("app")
    if bot is None:
        return JSONResponse({"detail": "bot not running"}, status_code=503)
    await bot.handle(await request.json())
    return JSONResponse({"ok": True})


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def index(request):
    return FileResponse(WEB_DIR / "index.html")


async def me(request):
    u = user_from_request(request)
    return JSONResponse(dict(upsert_user(u.id, u.first_name)))


async def profile(request):
    u = user_from_request(request)
    upsert_user(u.id, u.first_name)
    update_profile(u.id, await request.json())
    return JSONResponse({"ok": True})


async def entries(request):
    u = user_from_request(request)
    upsert_user(u.id, u.first_name)

    if request.method == "GET":
        days = int(request.query_params.get("days", "30"))
        since, *_ = window(days)
        return JSONResponse([dict(r) for r in list_entries(u.id, since)])

    try:
        return await _save_entry(request, u)
    except Exception:
        _record_error(u.id, 'entry_failed')
        raise


async def _save_entry(request, u):
    form = await request.form()
    data = json.loads(form["payload"])

    uploads = []
    for up in form.getlist('photos')[:3]:
        raw = await up.read()
        if not raw or len(raw) > MAX_UPLOAD_BYTES:
            _record_error(u.id, 'photo_rejected')
            return JSONResponse({'detail': 'Фото пустое или превышает 20 МБ.'}, status_code=400)
        uploads.append((raw, getattr(up, 'filename', '') or ''))

    saved = []
    for raw, filename in uploads:
        name = save_upload(raw, filename)
        if name:
            saved.append(name)

    eid = insert_entry(u.id, {
        "ts": data.get("ts") or _now_iso(),
        "meal_type": data.get("meal_type"),
        "hunger_before": data.get("hunger_before"),
        "satiety_after": data.get("satiety_after"),
        "company": data.get("company"),
        "distractions": data.get("distractions") or [],
        "emotion": data.get("emotion"),
        "photo_paths": saved,
        "note": data.get("note", ""),
    })
    return JSONResponse({"ok": True, "id": eid})


async def report(request):
    u = user_from_request(request)
    try:
        return await _build_and_send_report(request, u)
    except Exception:
        _record_error(u.id, 'report_failed')
        raise


async def _build_and_send_report(request, u):
    days = int((await request.json()).get("period_days", 7))
    urow = upsert_user(u.id, u.first_name)

    since, _until, now, start = window(days)
    rows = list_entries(u.id, since)
    agg = aggregate(rows)
    pdf = build_report(urow, rows, agg, alerts(agg, urow), days, now, start)

    fname = f"diary_report_{days}d_{urow['patient_code']}.pdf"
    sent, err = await _send_pdf(u.id, pdf, fname)
    if not sent:
        _record_error(u.id, 'report_delivery_failed')
    return JSONResponse({"ok": True, "sent": sent, "error": err,
                         "entries": agg.get("count", 0)})


async def client_error(request):
    u = user_from_request(request)
    data = await request.json()
    category = data.get('category') if isinstance(data, dict) else None
    if category not in {'client_entry_network', 'client_report_network', 'client_history_network'}:
        return JSONResponse({'detail': 'invalid category'}, status_code=400)
    _record_error(u.id, category)
    return JSONResponse({'ok': True})


async def _send_pdf(user_id: int, data: bytes, filename: str):
    if not BOT_TOKEN:
        return False, "BOT_TOKEN not set"
    bot = _bot.get("app") or MaxBot()
    try:
        chat_id = bot._chat_of.get(user_id)  # set once the user has messaged the bot
        await bot.client.send_document(chat_id=chat_id, user_id=user_id, data=data,
                                       filename=filename,
                                       caption="Отчёт по дневнику питания")
        return True, None
    except Exception as e:  # noqa: BLE001 - surface, don't 500 the report
        return False, f"{type(e).__name__}: {e}"
    finally:
        if bot is not _bot.get("app"):
            await bot.aclose()


async def on_auth_error(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=401)


routes = [
    Route("/", index),
    Route("/api/me", me),
    Route("/api/profile", profile, methods=["POST"]),
    Route("/api/entries", entries, methods=["GET", "POST"]),
    Route("/api/report", report, methods=["POST"]),
    Route("/api/client-error", client_error, methods=["POST"]),
    Route("/max/webhook", max_webhook, methods=["POST"]),
    Mount("/static", app=StaticFiles(directory=str(WEB_DIR)), name="static"),
    Mount("/media", app=StaticFiles(directory=str(MEDIA_DIR)), name="media"),
]

app = Starlette(routes=routes, lifespan=lifespan,
                exception_handlers={AuthError: on_auth_error})
