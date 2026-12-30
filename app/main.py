"""Starlette backend: Mini App frontend + JSON API + PDF report, and the
MAX bot (onboarding /start) served in-process via webhook or polling.

Run:  uvicorn app.main:app --port 8000        (single worker)
"""
import contextlib
import json
import logging
import re
import time
from collections import deque
from datetime import datetime, timezone

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .auth import AuthError, user_from_request
from .bot import MaxBot
from .config import (BASE_DIR, BOT_MODE, BOT_TOKEN, MAX_WEBHOOK_SECRET,
                     MEDIA_DIR, WEBAPP_URL)
from .db import (init_db, insert_entry, list_entries, owns_photo, record_error, update_profile,
                 upsert_user)
from .media import MAX_UPLOAD_BYTES, save_upload
from .report.aggregate import aggregate, alerts, window
from .report.pdf import build_report

WEB_DIR = BASE_DIR / "web"
init_db()

_UPDATE_TYPES = ["message_created", "message_callback", "bot_started"]
_bot = {}  # holds the running MaxBot
log = logging.getLogger(__name__)
_limits = {}


def _rate_limit(uid, action, count, seconds=3600):
    now = time.monotonic()
    for key in list(_limits):
        if not _limits[key] or now - _limits[key][-1] >= 3600:
            del _limits[key]
    key = (uid, action)
    events = _limits.setdefault(key, deque())
    while events and now - events[0] >= seconds:
        events.popleft()
    if len(events) >= count:
        raise HTTPException(429, 'Слишком много запросов. Попробуйте позже.',
                            headers={'Retry-After': str(max(1, int(seconds - (now - events[0]))))})
    events.append(now)


class RequestSizeLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] not in ('POST', 'PUT', 'PATCH'):
            return await self.app(scope, receive, send)
        limit = 3 * MAX_UPLOAD_BYTES + 1024 * 1024 if scope['path'] == '/api/entries' else 1024 * 1024
        headers = dict(scope['headers'])
        try:
            length = int(headers.get(b'content-length', b'0'))
        except ValueError:
            return await JSONResponse({'detail': 'Invalid Content-Length'}, status_code=400)(scope, receive, send)
        if length < 0 or length > limit:
            return await JSONResponse({'detail': 'Request too large'}, status_code=413)(scope, receive, send)
        total = 0
        async def limited_receive():
            nonlocal total
            message = await receive()
            total += len(message.get('body', b''))
            if total > limit:
                raise HTTPException(413, 'Request too large')
            return message
        await self.app(scope, limited_receive, send)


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
    if request.method == 'POST':
        _rate_limit(u.id, 'entry', 30)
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
    photos = form.getlist('photos')
    if len(photos) > 3:
        return JSONResponse({'detail': 'Можно загрузить не более 3 фото.'}, status_code=400)
    for up in photos:
        raw = await up.read(MAX_UPLOAD_BYTES + 1)
        if not raw or len(raw) > MAX_UPLOAD_BYTES:
            _record_error(u.id, 'photo_rejected')
            return JSONResponse({'detail': 'Фото пустое или превышает 20 МБ.'}, status_code=400)
        uploads.append((raw, getattr(up, 'filename', '') or ''))

    saved = []
    for raw, filename in uploads:
        name = save_upload(raw, filename)
        if not name:
            for existing in saved:
                (MEDIA_DIR / existing).unlink(missing_ok=True)
            _record_error(u.id, 'photo_rejected')
            return JSONResponse({'detail': 'Не удалось прочитать фото. Используйте JPEG или PNG.'}, status_code=400)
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
    _rate_limit(u.id, 'report', 10)
    try:
        return await _build_and_send_report(request, u)
    except Exception:
        _record_error(u.id, 'report_failed')
        raise


async def _build_and_send_report(request, u):
    days = int((await request.json()).get("period_days", 7))
    if days not in (1, 3, 7, 14):
        return JSONResponse({'detail': 'Недопустимый период отчёта.'}, status_code=400)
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
    _rate_limit(u.id, 'diagnostic', 30)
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


async def on_http_error(request, exc):
    return JSONResponse({'detail': exc.detail}, status_code=exc.status_code, headers=exc.headers)


async def private_media(request):
    u = user_from_request(request)
    filename = request.path_params['filename']
    if not re.fullmatch(r'[0-9a-f]{32}\.[a-z0-9]{1,4}', filename) or not owns_photo(u.id, filename):
        raise HTTPException(404)
    path = MEDIA_DIR / filename
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type='application/octet-stream', filename=filename,
                        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


routes = [
    Route("/", index),
    Route("/api/me", me),
    Route("/api/profile", profile, methods=["POST"]),
    Route("/api/entries", entries, methods=["GET", "POST"]),
    Route("/api/report", report, methods=["POST"]),
    Route("/api/client-error", client_error, methods=["POST"]),
    Route("/max/webhook", max_webhook, methods=["POST"]),
    Mount("/static", app=StaticFiles(directory=str(WEB_DIR)), name="static"),
    Route('/media/{filename}', private_media),
]

app = Starlette(routes=routes, lifespan=lifespan,
                exception_handlers={AuthError: on_auth_error, HTTPException: on_http_error})
app.add_middleware(RequestSizeLimit)
