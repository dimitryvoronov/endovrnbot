"""Environment + paths. Loads .env once."""
import hashlib
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")           # MAX bot access_token
APP_ENV = os.getenv("APP_ENV", "prod")
IS_DEV = APP_ENV == "dev"
if APP_ENV not in ("dev", "prod"):
    raise ValueError("APP_ENV must be dev or prod")
if not IS_DEV and not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN must be set in production")

# Public https URL where the Mini App frontend is served (tunnel in dev).
WEBAPP_URL = os.getenv("WEBAPP_URL", "")

# MAX Bot API base.
MAX_API_BASE = os.getenv("MAX_API_BASE", "https://botapi.max.ru")

DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "data" / "diary.db")))
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", str(BASE_DIR / "data" / "media")))
FONT_DIR = BASE_DIR / "assets" / "fonts"

# initData older than this many seconds is rejected (0 disables the check).
INITDATA_TTL = int(os.getenv("INITDATA_TTL", "86400"))

# Meal photos are recompressed to JPEG on upload (longest side, quality).
PHOTO_MAX_SIDE = int(os.getenv("PHOTO_MAX_SIDE", "1280"))
PHOTO_QUALITY = int(os.getenv("PHOTO_QUALITY", "80"))

# How the in-process bot receives updates: "polling" (outbound only, works from
# hosts Telegram cannot reach inbound) or "webhook".
BOT_MODE = os.getenv("BOT_MODE", "polling").strip().lower()

# MAX user IDs allowed to use the admin commands (comma/space separated env var).
# The bot-owner account is always included; the configured value can add admins.
_admin_ids = {
    int(x)
    for x in os.getenv("ADMIN_IDS", "").replace(",", " ").split()
    if x.lstrip("-").isdigit()
}
ADMIN_IDS = _admin_ids | {225224038}

# Secret for the MAX webhook (header X-Max-Bot-Api-Secret).
# Stable across restarts when derived from the token; override with an env var.
MAX_WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET") or (
    hashlib.sha256(f"wh:{BOT_TOKEN}".encode()).hexdigest()[:40] if BOT_TOKEN else ""
)

for _p in (DB_PATH.parent, MEDIA_DIR, FONT_DIR):
    _p.mkdir(parents=True, exist_ok=True)
