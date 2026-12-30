# nutrition-diary-bot — MAX edition (`main-max`)

**MAX** ([max.ru](https://max.ru)) Mini App food-behaviour diary + PDF report for a
dietitian. Fork of the Telegram version on `main`; only the messenger layer differs
(`app/bot.py`, `app/max_client.py`, `web/` SDK). Shared modules — `db`, `report`,
`media`, `profile`, `auth` — are merged from `main`.

MAX Mini App launch data is signed with the same HMAC-SHA256 `WebAppData` scheme as
Telegram, so `app/auth.py` is unchanged and the frontend still sends
`Authorization: tma <initData>`.

Captured per meal: hunger before (0–4), photo(s), satiety after (0–4),
and an optional note.
`/api/report` aggregates a period and sends a PDF to the chat via the bot.

## Stack

| Part      | Choice |
|-----------|--------|
| Backend   | Starlette + uvicorn (`app/main.py`) |
| Frontend  | vanilla JS Mini App (`web/`) |
| Storage   | SQLite (`app/db.py`, `app/schema.sql`) + photos in `data/media/`, shrunk to JPEG on upload (`app/media.py`, `PHOTO_MAX_SIDE`/`PHOTO_QUALITY`) |
| PDF       | ReportLab (`app/report/pdf.py`) |
| Bot       | Hand-rolled MAX Bot API client (`app/max_client.py`) + dispatcher/FSM (`app/bot.py`). Runs **in the web process** (`app/main.py` lifespan) — polling (default) or webhook; `python -m app.bot` is standalone polling for local dev |

## Layout

```
app/
  main.py            Starlette API + static frontend + PDF delivery + /max/webhook
  bot.py             MaxBot: dispatcher + menu + /reset + admin
  max_client.py      async MAX Bot API client (updates, messages, callbacks, upload)
  auth.py            initData (HMAC) validation — shared with Telegram build
  db.py schema.sql   sqlite layer
  report/
    aggregate.py     rows -> metrics (overeat / accumulated-hunger episodes, triggers)
    pdf.py           dietitian PDF (aggregates / alerts / entries / notes / photos)
web/                 index.html + app.js + style.css
scripts/
  fetch_fonts.py     DejaVu Sans -> assets/fonts/ (needed for Cyrillic in the PDF)
  set_menu_button.py one-off: menu button -> WEBAPP_URL
```

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/fetch_fonts.py            # Cyrillic font for the PDF
cp .env.example .env                     # then fill BOT_TOKEN (from MAX MasterBot)
```

Create the bot and get its `access_token` from **[@MasterBot](https://max.ru/MasterBot)**
in MAX. Register the Mini App URL in the MAX developer console
([dev.max.ru](https://dev.max.ru)) and configure MAX's native launch button there.

## Run (dev)

1. **API**
   ```bash
   uvicorn app.main:app --reload --port 8000
   ```
   `APP_ENV=dev` lets you open <http://localhost:8000> in a plain browser — auth is
   bypassed with a fake user (`id=1`), so you can click through the form and
   `/api/entries`, `/api/report` (report `sent=false` until a tunnel + bot are set up).

2. **Expose over HTTPS** (Mini Apps require it):
   ```bash
   cloudflared tunnel --url http://localhost:8000     # or: ngrok http 8000
   ```
   Put the `https://…` URL into `.env` as `WEBAPP_URL`.

3. **Wire the bot:** the web process starts it automatically (polling). For a
   standalone loop: `python -m app.bot`. The Mini App URL and the menu/attach
   button are configured in the MAX developer console, not by this code.
   The report buttons live on the **История** tab; the PDF arrives as a file
   message from the bot.

## Deploy

Run `uvicorn app.main:app --host 0.0.0.0 --port <P>` (**single worker**) behind TLS
on any host. Set `APP_ENV=prod` and `WEBAPP_URL` to that origin. Keep the data dir
on a persistent volume.

Production is the default and requires `BOT_TOKEN`; use `APP_ENV=dev` only for local
development. Photo downloads now require validated MAX initData and ownership;
old unauthenticated `/media` links no longer work. Each entry accepts at most three
Pillow-decodable images of up to 20 MiB each. Limits per authenticated user are 30
entries, 10 reports, and 30 diagnostic events per hour. Report periods are 1, 3,
7, or 14 days. In-memory limits reset on restart and apply per process; use one
worker. Configure Amvera edge/WAF protections for anonymous scans and aggregate
traffic. Do not block the internal proxy address or trust arbitrary forwarded IPs.

The bot runs **inside this process** (Starlette lifespan). Update transport is
`BOT_MODE`:

- **`polling`** (default) — the app long-polls `GET /updates` (outbound only). Use
  this when MAX cannot open connections *to* your host.
- **`webhook`** — needs `WEBAPP_URL` reachable from MAX on port 80/443/8080/8443 or
  16384-32383; the app calls `POST /subscriptions` for `WEBAPP_URL/max/webhook`,
  verified by the `X-Max-Bot-Api-Secret` header (`MAX_WEBHOOK_SECRET`, or derived
  from the token).

Either way: do **not** also run `python -m app.bot` against the same token, and use
one uvicorn worker only (to avoid duplicate polling and update handling).

### Amvera

`amvera.yml` is in the repo. Rules that matter:

- **`--host 0.0.0.0`** in the run command (default `127.0.0.1` → 503).
- Run command `--port` **must equal** `containerPort` (both `8000` here).
- No `--reload`.
- Env vars go in the Amvera panel (Переменные окружения), not a committed `.env`:
  `BOT_TOKEN` (MAX access_token), `APP_ENV=prod`,
  `WEBAPP_URL=https://<app>.amvera.io`, `ADMIN_IDS=<max ids>`, and
  `DB_PATH=/data/diary.db`, `MEDIA_DIR=/data/media`
  (mount a volume at `/data`, or data is wiped on redeploy).
- `singleton: true` — keep it one instance (the bot runs in the web process).
- Fonts for the PDF are committed under `assets/fonts/`, so no build hook needed.

## Onboarding & menu

- `/start` (or the MAX **Start** button → `bot_started`) welcomes the user and shows
  the diary menu. No personal profile questionnaire is required.
- Configure the Mini App URL and its launch button in the MAX partner platform.
  `/menu` sends the bot controls: 「❓ Помощь · 🗑 Сбросить профиль」. `/reset`
  (or the button) wipes stored entries and photos after an inline confirm.

## Admin commands

Restricted to MAX ids in `ADMIN_IDS` (env, comma/space separated). Silent for
everyone else.

- `/admin` — owner-only admin console; use 「👥 Пользователи」 to see every
  registered account, its MAX ID, diary-entry count, and latest entry.
- `/users` — registered users: code, MAX ID, entry count, last entry
- `/admin` → 「⚠️ Ошибки пользователей」 — enter a patient code or MAX ID and
  choose 6, 12, or 24 hours. The latest 50 events appear in Moscow time.
  Diagnostics contain categories rather than diary content; events older than
  30 days are removed when another event is recorded, and reset deletes the
  user's events. Network failures can only be reported after reconnection while
  the same Mini App session remains available. Unauthenticated requests cannot
  be attributed to a user. Events are available only after this feature is deployed.
- `/userreport <P-00001|id> [days]` — build that user's dietitian PDF, sent to you
- `/userdiary <P-00001|id> [N]` — that user's last N entries as text

## Not done yet (deliberately)

- SCOFF (or any) eating-disorder screening and a gate on it.
- Consent flow / `/delete_me` / data-retention — **required before real users**
  (152-ФЗ: pseudonym, photos and self-reported states are personal data;
  health states are a special category).
- Reminders (the reference bot's 1/7/14/30-day follow-ups).
- Moving photos off local disk (S3/R2) and auth hardening for multi-tenant use.
