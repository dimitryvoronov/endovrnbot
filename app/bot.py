"""MAX bot: welcome message, menu, /reset, and admin commands.
Hand-rolled dispatcher over the MAX Bot API (no framework).

`MaxBot` is driven by the web process (app/main.py) via webhook or a polling task.
`python -m app.bot` runs standalone long-polling for local dev.
"""
import asyncio
import contextlib
import json
import logging
from datetime import datetime, timedelta, timezone

from .config import ADMIN_IDS, BOT_TOKEN
from .db import (delete_user, list_entries, list_errors, list_users_summary, recent_entries,
                 resolve_user, upsert_user)
from .max_client import MaxClient, MaxError, callback_btn, inline_keyboard
from .report.aggregate import aggregate, alerts, window
from .report.pdf import build_report

log = logging.getLogger("maxbot")
ERROR_LABELS = {
    'photo_rejected': 'Фото пустое или превышает 20 МБ',
    'entry_failed': 'Ошибка сохранения записи',
    'report_failed': 'Ошибка создания отчёта',
    'report_delivery_failed': 'Не удалось отправить отчёт в MAX',
    'client_entry_network': 'Ошибка соединения при сохранении записи',
    'client_report_network': 'Ошибка соединения при создании отчёта',
    'client_history_network': 'Ошибка соединения при загрузке истории',
}

HELP_TEXT = (
    "Что я умею:\n"
    "• 📝 Дневник — записывать приёмы пищи: голод до, фото, насыщение после и заметки\n"
    "• 📊 Отчёт диетологу — PDF за 1/3/7/14 дней (внутри дневника, вкладка «История»)\n\n"
    "Команды: /reset · /menu · /help"
)


class MaxBot:
    def __init__(self, client: MaxClient | None = None):
        self.client = client or MaxClient()
        self._chat_of: dict[int, int] = {}       # user_id -> dialog chat_id
        self._poll_task: asyncio.Task | None = None
        self._marker = None
        self._error_selection: dict[int, int | None] = {}

    async def aclose(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
        await self.client.aclose()

    # ------------------------------------------------------------------ menus
    def _menu_kb(self):
        rows = [[callback_btn("❓ Помощь", "menu:help")]]
        rows.append([callback_btn("🗑 Сбросить профиль", "menu:reset")])
        return inline_keyboard(rows)

    async def _send(self, user_id: int, text: str, keyboard=None) -> None:
        chat_id = self._chat_of.get(user_id)
        target = {"chat_id": chat_id} if chat_id is not None else {"user_id": user_id}
        atts = [keyboard] if keyboard else []
        try:
            await self.client.send_message(text=text, attachments=atts, **target)
        except MaxError as e:
            if not atts:
                raise
            # A bad keyboard attachment must not eat the whole message.
            log.warning("send with attachments failed (%s); retrying text-only", e)
            await self.client.send_message(text=text, attachments=[], **target)

    # ------------------------------------------------------------------ dispatch
    async def handle(self, update: dict) -> None:
        t = update.get("update_type")
        try:
            if t == "bot_started":
                uid = update["user"]["user_id"]
                self._remember_chat(uid, update.get("chat_id"))
                await self._on_start(uid)
            elif t == "message_created":
                msg = update["message"]
                uid = msg["sender"]["user_id"]
                self._remember_chat(uid, (msg.get("recipient") or {}).get("chat_id"))
                text = (msg.get("body") or {}).get("text") or ""
                await self._on_text(uid, text.strip())
            elif t == "message_callback":
                cb = update["callback"]
                uid = cb["user"]["user_id"]
                rcpt = ((update.get("message") or {}).get("recipient") or {})
                self._remember_chat(uid, rcpt.get("chat_id"))
                await self._on_callback(uid, cb["callback_id"], cb.get("payload") or "")
        except Exception:  # noqa: BLE001 - never let one update kill the loop
            log.exception("handling update failed: %s", t)

    def _remember_chat(self, user_id: int, chat_id) -> None:
        if chat_id is not None:
            self._chat_of[user_id] = chat_id

    # ------------------------------------------------------------------ handlers
    async def _on_start(self, uid: int) -> None:
        upsert_user(uid, "")
        await self._send(uid,
                         "Здравствуйте! Я помогаю вести дневник питания и собирать отчёт "
                         "для диетолога.", self._menu_kb())

    async def _on_text(self, uid: int, text: str) -> None:
        if text.startswith("/"):
            return await self._on_command(uid, text)
        if self._is_admin(uid) and uid in self._error_selection:
            u = resolve_user(text)
            if not u:
                return await self._send(uid, 'Пользователь не найден. Введите код P-00001 или MAX ID.')
            self._error_selection[uid] = u['tg_user_id']
            kb = inline_keyboard([[callback_btn(f'{hours} ч', f'errors:{hours}') for hours in (6, 12, 24)]])
            return await self._send(uid, f"Ошибки {u['patient_code']}: выберите период.", kb)
        await self._send(uid, "Не понял. /menu — меню, /help — что я умею.")

    async def _on_command(self, uid: int, text: str) -> None:
        cmd, _, arg = text[1:].partition(" ")
        cmd, arg = cmd.lower(), arg.strip()
        if cmd == "start":
            await self._on_start(uid)
        elif cmd == "cancel":
            self._error_selection.pop(uid, None)
            await self._send(uid, "Отменено.", self._menu_kb())
        elif cmd == "menu":
            await self._send(uid, "Меню:", self._menu_kb())
        elif cmd == "help":
            await self._send(uid, HELP_TEXT, self._menu_kb())
        elif cmd == "reset":
            await self._reset_prompt(uid)
        elif cmd == "whoami":
            await self._send(uid, f"Ваш MAX ID: {uid}")
        elif cmd == "admin":
            await self._admin_console(uid)
        elif cmd == "users":
            await self._admin_users(uid)
        elif cmd == "userreport":
            await self._admin_userreport(uid, arg)
        elif cmd == "userdiary":
            await self._admin_userdiary(uid, arg)
        else:
            await self._send(uid, "Неизвестная команда. /help")

    async def _on_callback(self, uid: int, callback_id: str, payload: str) -> None:
        with contextlib.suppress(Exception):
            await self.client.answer_callback(callback_id)
        if payload == "menu:help":
            await self._send(uid, HELP_TEXT, self._menu_kb())
        elif payload == "menu:reset":
            await self._reset_prompt(uid)
        elif payload == "reset:yes":
            delete_user(uid)
            await self._send(uid, "Профиль и записи удалены. /start — заполнить заново.")
        elif payload == "reset:no":
            await self._send(uid, "Отменено.")
        elif payload == "admin:users":
            await self._admin_users(uid)
        elif payload == 'admin:errors' and self._is_admin(uid):
            self._error_selection[uid] = None
            await self._send(uid, 'Введите код пользователя (например, P-00001) или MAX ID. Отмена — /cancel.')
        elif payload in ('errors:6', 'errors:12', 'errors:24') and self._is_admin(uid):
            target = self._error_selection.get(uid)
            if target is not None:
                await self._admin_errors(uid, target, int(payload.split(':')[1]))

    async def _reset_prompt(self, uid: int) -> None:
        kb = inline_keyboard([[callback_btn("🗑 Удалить всё", "reset:yes"),
                               callback_btn("Отмена", "reset:no")]])
        await self._send(uid, "Удалить профиль и все записи дневника? Отменить нельзя.", kb)

    # ------------------------------------------------------------------ admin
    def _is_admin(self, uid: int) -> bool:
        return uid in ADMIN_IDS

    def _admin_kb(self):
        return inline_keyboard([[callback_btn("👥 Пользователи", "admin:users")],
                                [callback_btn('⚠️ Ошибки пользователей', 'admin:errors')]])

    async def _admin_errors(self, uid: int, target: int, hours: int) -> None:
        if not self._is_admin(uid) or hours not in (6, 12, 24):
            return
        rows = list_errors(target, hours)
        lines = [f'Ошибки MAX ID {target} за последние {hours} ч (MSK):']
        for row in rows:
            dt = datetime.fromisoformat(row['created_at'].replace('Z', '+00:00'))
            stamp = dt.astimezone(timezone(timedelta(hours=3))).strftime('%d.%m %H:%M')
            lines.append(f"{stamp} · {ERROR_LABELS.get(row['category'], 'Ошибка приложения')}")
        if not rows:
            lines.append('Ошибок не найдено.')
        elif len(rows) == 50:
            lines.append('Показаны последние 50 событий.')
        await self._send(uid, '\n'.join(lines))

    async def _admin_console(self, uid: int) -> None:
        if not self._is_admin(uid):
            return
        await self._send(uid, "Панель администратора", self._admin_kb())

    async def _admin_users(self, uid: int) -> None:
        if not self._is_admin(uid):
            return
        rows = list_users_summary()
        if not rows:
            return await self._send(uid, "Пользователей нет.")
        out = [f"Пользователи ({len(rows)}):"]
        for r in rows:
            last = (r["last_entry"] or "—")[:16].replace("T", " ")
            out.append(f"{r['patient_code']} · MAX ID {r['tg_user_id']} · "
                       f"записей {r['n_entries']} · посл. {last}")
        out.append("\n/userreport <код|id> [дней] · /userdiary <код|id> [N]")
        await self._send(uid, "\n".join(out))

    async def _admin_userreport(self, uid: int, arg: str) -> None:
        if not self._is_admin(uid):
            return
        parts = arg.split()
        if not parts:
            return await self._send(uid, "Использование: /userreport <P-00001|id> [дней]")
        u = resolve_user(parts[0])
        if not u:
            return await self._send(uid, "Пользователь не найден.")
        days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 7
        since, _until, now, start = window(days)
        rows = list_entries(u["tg_user_id"], since)
        agg = aggregate(rows)
        pdf = build_report(u, rows, agg, alerts(agg, u), days, now, start)
        await self.client.send_document(
            chat_id=self._chat_of.get(uid), user_id=uid, data=pdf,
            filename=f"diary_report_{days}d_{u['patient_code']}.pdf",
            caption=f"{u['patient_code']} · {u['pseudonym'] or '—'} · {days} дн.",
        )

    async def _admin_userdiary(self, uid: int, arg: str) -> None:
        if not self._is_admin(uid):
            return
        parts = arg.split()
        if not parts:
            return await self._send(uid, "Использование: /userdiary <P-00001|id> [N]")
        u = resolve_user(parts[0])
        if not u:
            return await self._send(uid, "Пользователь не найден.")
        n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 10
        rows = recent_entries(u["tg_user_id"], n)
        if not rows:
            return await self._send(uid, "Записей нет.")
        out = [f"{u['patient_code']} · {u['pseudonym'] or '—'} — последние {len(rows)}:"]
        for r in rows:
            dz = ", ".join(_loads(r["distractions"]))
            extra = "".join([f" · {dz}" if dz else "",
                             f" · {r['emotion']}" if r["emotion"] else "",
                             f" · «{r['note']}»" if r["note"] else ""])
            out.append(f"{r['ts'][:16].replace('T', ' ')} · {r['meal_type'] or '—'} · "
                       f"голод {r['hunger_before']}→насыщ {r['satiety_after']} · "
                       f"{r['company'] or '—'}{extra}")
        await self._send(uid, "\n".join(out))

    # ------------------------------------------------------------------ polling
    async def start_polling(self) -> None:
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _poll_loop(self) -> None:
        types = ["message_created", "message_callback", "bot_started"]
        while True:
            try:
                res = await self.client.get_updates(marker=self._marker, timeout=30, types=types)
                for upd in res.get("updates", []):
                    await self.handle(upd)
                self._marker = res.get("marker", self._marker)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("poll loop error")
                await asyncio.sleep(3)


def _loads(s):
    try:
        return json.loads(s or "[]")
    except Exception:
        return []

def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set")

    async def _run():
        bot = MaxBot()
        with contextlib.suppress(Exception):
            await bot.client.unsubscribe("")  # ignore; ensures polling is allowed
        await bot.start_polling()
        log.info("MAX bot polling…")
        try:
            await asyncio.Event().wait()
        finally:
            await bot.aclose()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
