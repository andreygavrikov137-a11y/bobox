"""Telegram-бот: подписка на каналы, рефералы, Steam-ключи, топ месяца.

Установка:  pip install "aiogram>=3.7,<4"
Запуск:     задайте BOT_TOKEN, ADMIN_ID, ADMIN_USERNAME и выполните: python bot.py
"""
import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

# ---------- настройки ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))          # ваш числовой ID
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")    # без @
CHANNELS = ["@akkstim"]                             # бот должен быть админом в каждом
REFS_PER_KEY = 2
DB_PATH = os.getenv("DB_PATH", "bot.db")
MSK = timezone(timedelta(hours=3))

RULES = (
    "📜 <b>Правила</b>\n\n"
    "1. Запрещены накрутка, фейковые и повторные аккаунты, боты.\n"
    "2. Нельзя приглашать самого себя.\n"
    f"3. Реферал засчитывается один раз, после подписки на каналы.\n"
    f"4. 1 Steam-ключ за каждые {REFS_PER_KEY} реферала.\n"
    "5. Топ-5 месяца получает игры в подарок. Месяц считается по московскому времени.\n"
    "6. За мошенничество — блокировка без выдачи призов."
)

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    name TEXT,
    referrer_id INTEGER,
    activated_at TEXT,          -- когда впервые подтвердил подписку
    banned INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    user_id INTEGER,
    issued_at TEXT
);
""")
router = Router()
router.message.filter(F.chat.type == "private")


def now() -> str:
    return datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S")


# ---------- база ----------
def get_user(uid):
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def save_user(uid, username, name, referrer_id=None):
    """Пригласивший записывается только при самом первом входе."""
    if get_user(uid):
        db.execute("UPDATE users SET username=?, name=? WHERE id=?", (username, name, uid))
    else:
        if referrer_id == uid or (referrer_id and not get_user(referrer_id)):
            referrer_id = None
        db.execute("INSERT INTO users (id, username, name, referrer_id) VALUES (?,?,?,?)",
                   (uid, username, name, referrer_id))
    db.commit()


def activate(uid):
    """Первое подтверждение подписки. Возвращает ID пригласившего, если реферал засчитан."""
    cur = db.execute("UPDATE users SET activated_at=? WHERE id=? AND activated_at IS NULL",
                     (now(), uid))
    db.commit()
    if not cur.rowcount:
        return None
    ref = get_user(uid)["referrer_id"]
    if ref and not get_user(ref)["banned"]:
        return ref
    return None


def ref_count(uid) -> int:
    return db.execute("SELECT COUNT(*) FROM users WHERE referrer_id=? AND activated_at IS NOT NULL",
                      (uid,)).fetchone()[0]


def user_keys(uid):
    return [r["code"] for r in db.execute("SELECT code FROM keys WHERE user_id=? ORDER BY id", (uid,))]


def issue_keys(uid):
    """Выдаёт все положенные, но ещё не выданные ключи (сколько есть в наличии)."""
    user = get_user(uid)
    if not user or user["banned"]:
        return []
    due = ref_count(uid) // REFS_PER_KEY - len(user_keys(uid))
    if due <= 0:
        return []
    rows = db.execute("SELECT id, code FROM keys WHERE user_id IS NULL ORDER BY id LIMIT ?",
                      (due,)).fetchall()
    for r in rows:
        db.execute("UPDATE keys SET user_id=?, issued_at=? WHERE id=?", (uid, now(), r["id"]))
    db.commit()
    return [r["code"] for r in rows]


def add_keys(text: str) -> int:
    added = 0
    for line in text.splitlines():
        code = line.strip()
        if code:
            added += db.execute("INSERT OR IGNORE INTO keys (code) VALUES (?)", (code,)).rowcount
    db.commit()
    return added


def top(month: str, limit=5):
    """month в формате ГГГГ-ММ."""
    return db.execute("""
        SELECT u.id, u.username, u.name, COUNT(*) AS cnt
        FROM users r JOIN users u ON u.id = r.referrer_id
        WHERE substr(r.activated_at,1,7)=? AND u.banned=0
        GROUP BY u.id ORDER BY cnt DESC, MAX(r.activated_at) ASC LIMIT ?
    """, (month, limit)).fetchall()


# ---------- кнопки ----------
def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def btn(text, data=None, url=None):
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


MENU = kb([
    [btn("👥 Реферальная система", "ref")],
    [btn("🔑 Мои ключи", "keys"), btn("🏆 Топ", "top")],
    [btn("📜 Правила", "rules"), btn("🆘 Поддержка", "support")],
])
BACK = kb([[btn("⬅️ В меню", "menu")]])


def sub_kb():
    rows = [[btn(f"📢 Подписаться на {c}", url=f"https://t.me/{c.lstrip('@')}")] for c in CHANNELS]
    return kb(rows + [[btn("✅ Проверить подписку", "check")]])


# ---------- общая логика ----------
async def is_subscribed(bot: Bot, uid: int) -> bool:
    for channel in CHANNELS:
        try:
            m = await bot.get_chat_member(channel, uid)
        except TelegramAPIError as e:
            logging.error("Не могу проверить %s (бот админ канала?): %s", channel, e)
            return False
        if m.status in ("left", "kicked"):
            return False
        if m.status == "restricted" and not m.is_member:
            return False
    return True


async def safe_send(bot: Bot, uid: int, text: str) -> bool:
    try:
        await bot.send_message(uid, text)
        return True
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        return await safe_send(bot, uid, text)
    except TelegramAPIError:
        return False


async def deliver_keys(bot: Bot, uid: int):
    for code in issue_keys(uid):
        await safe_send(bot, uid, f"🎁 Ваш Steam-ключ:\n<code>{html.escape(code)}</code>")


def mention(username, name, uid):
    if username:
        return f"@{username}"
    return f'<a href="tg://user?id={uid}">{html.escape(name or "Пользователь")}</a>'


async def enter(bot: Bot, uid: int) -> bool:
    """Проверяет доступ; при первом успехе засчитывает реферала."""
    if not await is_subscribed(bot, uid):
        return False
    referrer = activate(uid)
    if referrer:
        u = get_user(uid)
        total = ref_count(referrer)
        await safe_send(bot, referrer,
                        f"✅ Засчитан реферал {mention(u['username'], u['name'], uid)}\nВсего: {total}")
        await deliver_keys(bot, referrer)
        if total // REFS_PER_KEY > len(user_keys(referrer)):
            await safe_send(bot, referrer, "⏳ Ключи временно закончились. Пришлём после пополнения.")
            await safe_send(bot, ADMIN_ID, "⚠️ Закончились ключи! Загрузите новые: /addkeys")
    return True


# ---------- пользователи ----------
@router.message(CommandStart())
async def start(message: Message, command: CommandObject, bot: Bot):
    u = message.from_user
    arg = command.args or ""
    save_user(u.id, u.username, u.full_name, int(arg) if arg.isdecimal() and len(arg) < 19 else None)
    if get_user(u.id)["banned"]:
        return await message.answer("⛔ Вы заблокированы.")
    if await enter(bot, u.id):
        await message.answer("🏠 Главное меню", reply_markup=MENU)
    else:
        await message.answer("Чтобы пользоваться ботом, подпишитесь на канал:", reply_markup=sub_kb())


@router.callback_query()
async def buttons(call: CallbackQuery, bot: Bot):
    u = call.from_user
    save_user(u.id, u.username, u.full_name)
    if get_user(u.id)["banned"]:
        return await call.answer("Вы заблокированы", show_alert=True)
    if not await enter(bot, u.id):
        return await call.answer("Сначала подпишитесь на канал", show_alert=True)

    markup = BACK
    if call.data == "ref":
        me = await bot.me()
        total = ref_count(u.id)
        text = (f"👥 <b>Реферальная система</b>\n\n"
                f"Ваша ссылка:\nhttps://t.me/{me.username}?start={u.id}\n\n"
                f"Приглашено: <b>{total}</b>\n"
                f"Получено ключей: <b>{len(user_keys(u.id))}</b>\n"
                f"До следующего ключа: <b>{REFS_PER_KEY - total % REFS_PER_KEY}</b>")
    elif call.data == "keys":
        await deliver_keys(bot, u.id)
        codes = user_keys(u.id)
        text = "🔑 <b>Ваши ключи</b>\n\n" + (
            "\n".join(f"<code>{html.escape(c)}</code>" for c in codes[-50:]) or "Пока нет.")
    elif call.data == "top":
        rows = top(now()[:7])
        lines = [f"{i}. {html.escape(r['username'] or r['name'] or 'Игрок')} — {r['cnt']}"
                 for i, r in enumerate(rows, 1)]
        lines += [f"{i}. свободно" for i in range(len(rows) + 1, 6)]
        text = ("🏆 <b>Топ-5 этого месяца</b>\n\n" + "\n".join(lines) +
                "\n\nПобедители получают крутые игры в подарок!")
    elif call.data == "rules":
        text = RULES
    elif call.data == "support":
        text = "🆘 Свяжитесь с администратором:"
        rows = [[btn("✉️ Написать админу", url=f"https://t.me/{ADMIN_USERNAME}")]]
        markup = kb(rows + BACK.inline_keyboard)
    else:
        text, markup = "🏠 Главное меню", MENU

    try:
        await call.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramAPIError:
        pass  # текст не изменился или сообщение слишком старое
    await call.answer()


# ---------- админ ----------
admin = Router()
admin.message.filter(F.chat.type == "private", F.from_user.id == ADMIN_ID)


async def after_upload(message: Message, bot: Bot, added: int):
    for row in db.execute("SELECT id FROM users").fetchall():
        await deliver_keys(bot, row["id"])
    free = db.execute("SELECT COUNT(*) FROM keys WHERE user_id IS NULL").fetchone()[0]
    await message.answer(f"Добавлено: {added}. Свободно: {free}.")


@admin.message(Command("admin"))
async def admin_help(message: Message):
    await message.answer(
        "/addkeys — ключи, каждый с новой строки (или пришлите .txt файл)\n"
        "/stats — статистика\n"
        "/winners 2026-12 — топ-5 за месяц с ID\n"
        "/send ID текст — написать пользователю (например, отдать приз)\n"
        "/broadcast текст — рассылка всем\n"
        "/ban ID, /unban ID")


@admin.message(Command("addkeys"))
async def cmd_addkeys(message: Message, command: CommandObject, bot: Bot):
    if not command.args:
        return await message.answer("Напишите /addkeys и ключи с новой строки.")
    await after_upload(message, bot, add_keys(command.args))


@admin.message(F.document)
async def keys_file(message: Message, bot: Bot):
    doc = message.document
    if not (doc.file_name or "").lower().endswith(".txt"):
        return await message.answer("Нужен .txt файл.")
    data = await bot.download(doc)
    await after_upload(message, bot, add_keys(data.read().decode("utf-8-sig", errors="ignore")))


@admin.message(Command("stats"))
async def stats(message: Message):
    q = lambda sql: db.execute(sql).fetchone()[0]
    await message.answer(
        f"Пользователей: {q('SELECT COUNT(*) FROM users')}\n"
        f"Подтвердили подписку: {q('SELECT COUNT(activated_at) FROM users')}\n"
        f"Ключей свободно: {q('SELECT COUNT(*) FROM keys WHERE user_id IS NULL')}\n"
        f"Ключей выдано: {q('SELECT COUNT(user_id) FROM keys')}")


@admin.message(Command("winners"))
async def winners(message: Message, command: CommandObject):
    month = (command.args or now()[:7]).strip()
    lines = [f"{i}. {mention(r['username'], r['name'], r['id'])} (ID <code>{r['id']}</code>) — {r['cnt']}"
             for i, r in enumerate(top(month), 1)]
    await message.answer(f"Топ за {html.escape(month)}:\n" + ("\n".join(lines) or "пусто"))


@admin.message(Command("send"))
async def send(message: Message, command: CommandObject, bot: Bot):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdecimal():
        return await message.answer("Формат: /send ID текст")
    ok = await safe_send(bot, int(parts[0]), html.escape(parts[1]))
    await message.answer("Отправлено" if ok else "Не доставлено")


@admin.message(Command("broadcast"))
async def broadcast(message: Message, command: CommandObject, bot: Bot):
    if not command.args:
        return await message.answer("Формат: /broadcast текст")
    sent = 0
    for row in db.execute("SELECT id FROM users WHERE banned=0").fetchall():
        sent += await safe_send(bot, row["id"], html.escape(command.args))
        await asyncio.sleep(0.05)
    await message.answer(f"Доставлено: {sent}")


@admin.message(Command("ban", "unban"))
async def ban(message: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg.isdecimal():
        return await message.answer("Укажите ID.")
    cur = db.execute("UPDATE users SET banned=? WHERE id=?", (int(command.command == "ban"), int(arg)))
    db.commit()
    await message.answer("Готово" if cur.rowcount else "Пользователь не найден")


async def main():
    if not (BOT_TOKEN and ADMIN_ID and ADMIN_USERNAME):
        raise SystemExit("Задайте BOT_TOKEN, ADMIN_ID и ADMIN_USERNAME")
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_routers(admin, router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
