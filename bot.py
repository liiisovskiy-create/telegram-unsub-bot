import os
import re
import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlparse

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ----------------------------
# Настройки
# ----------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN")  # обязательна
DB_PATH = os.getenv("DB_PATH", "bot.db")

TG_DOMAINS = {"t.me", "telegram.me"}

# Память: режим "сбора ссылок" на уровне чата (личка или группа)
# {chat_id: True/False}
COLLECT_MODE: dict[int, bool] = {}

# Временный буфер ссылок на время "сбора", отдельно для каждого чата
# {chat_id: set(urls)}
COLLECT_BUFFER: dict[int, set[str]] = {}


# ----------------------------
# База данных
# ----------------------------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS links (
            url TEXT PRIMARY KEY,
            added_by INTEGER,
            added_at TEXT
        )
    """)
    con.commit()
    return con


def add_links(urls: set[str], added_by: int) -> int:
    if not urls:
        return 0
    con = db()
    now = datetime.now(timezone.utc).isoformat()
    added = 0
    for u in sorted(urls):
        try:
            con.execute("INSERT OR IGNORE INTO links(url, added_by, added_at) VALUES(?,?,?)", (u, added_by, now))
            if con.total_changes:
                added += 1
        except Exception:
            # пропускаем кривые
            pass
    con.commit()
    con.close()
    return added


def get_all_links() -> list[str]:
    con = db()
    rows = con.execute("SELECT url FROM links ORDER BY added_at ASC").fetchall()
    con.close()
    return [r[0] for r in rows]


def clear_links():
    con = db()
    con.execute("DELETE FROM links")
    con.commit()
    con.close()


# ----------------------------
# Извлечение ссылок
# ----------------------------
def normalize_tg_link(raw: str) -> str | None:
    raw = (raw or "").strip()

    # @username -> https://t.me/username
    if raw.startswith("@") and len(raw) > 1:
        u = raw[1:]
        if re.fullmatch(r"[A-Za-z0-9_]{4,}", u):
            return f"https://t.me/{u}"
        return None

    # t.me/... without scheme
    if raw.startswith("t.me/") or raw.startswith("telegram.me/"):
        return "https://" + raw

    # full URL
    if raw.startswith("http://") or raw.startswith("https://"):
        try:
            p = urlparse(raw)
            host = (p.netloc or "").lower()
            host = host[4:] if host.startswith("www.") else host
            if host in TG_DOMAINS:
                path = p.path or ""
                query = f"?{p.query}" if p.query else ""
                return f"https://{host}{path}{query}"
        except Exception:
            return None

    return None


def extract_links_from_text(text: str) -> set[str]:
    if not text:
        return set()

    found: set[str] = set()

    # https://t.me/... or bare t.me/...
    url_like = re.findall(
        r"(https?://t\.me/[^\s]+|https?://telegram\.me/[^\s]+|\bt\.me/[^\s]+|\btelegram\.me/[^\s]+)",
        text
    )
    for s in url_like:
        n = normalize_tg_link(s)
        if n:
            found.add(n)

    # @username (avoid emails)
    at_like = re.findall(r"(?<![\w.])@([A-Za-z0-9_]{4,})(?![\w.])", text)
    for u in at_like:
        n = normalize_tg_link("@" + u)
        if n:
            found.add(n)

    return found


def extract_links_from_entities(msg) -> set[str]:
    """
    Собираем "скрытые" ссылки из выделенного текста:
    - type == 'text_link'  -> entity.url
    Также полезно брать url из caption_entities.
    """
    found: set[str] = set()

    entities = []
    if getattr(msg, "entities", None):
        entities += list(msg.entities)
    if getattr(msg, "caption_entities", None):
        entities += list(msg.caption_entities)

    for e in entities:
        if getattr(e, "type", None) == "text_link":
            n = normalize_tg_link(getattr(e, "url", "") or "")
            if n:
                found.add(n)

    return found


def extract_all_tg_links(msg) -> set[str]:
    found: set[str] = set()
    # text
    if getattr(msg, "text", None):
        found |= extract_links_from_text(msg.text)
    # caption
    if getattr(msg, "caption", None):
        found |= extract_links_from_text(msg.caption)

    # hidden links
    found |= extract_links_from_entities(msg)

    return found


# ----------------------------
# Кнопки / меню
# ----------------------------
BTN_SEND = "send_links"
BTN_DONE = "done_collect"
BTN_UNSUB = "unsubscribe"
BTN_ADD_MORE = "add_more"
BTN_RESET = "reset"

def main_menu() -> InlineKeyboardMarkup:
    links = get_all_links()
    has_links = len(links) > 0
    keyboard = []
    keyboard.append([InlineKeyboardButton("➕ Отправить ссылки", callback_data=BTN_SEND)])
    if has_links:
        keyboard.append([InlineKeyboardButton("🚪 Отписаться от групп", callback_data=BTN_UNSUB)])
        keyboard.append([InlineKeyboardButton("➕ Добавить ещё ссылки", callback_data=BTN_ADD_MORE)])
        keyboard.append([InlineKeyboardButton("🗑 Обнулить список ссылок", callback_data=BTN_RESET)])
    return InlineKeyboardMarkup(keyboard)


def collect_menu() -> InlineKeyboardMarkup:
    keyboard = [
        [InlineKeyboardButton("✅ Отправить", callback_data=BTN_DONE)],
        [InlineKeyboardButton("↩️ Назад", callback_data="back")]
    ]
    return InlineKeyboardMarkup(keyboard)


async def show_links(update: Update, context: ContextTypes.DEFAULT_TYPE, header: str):
    links = get_all_links()
    if not links:
        await update.effective_message.reply_text(
            "Список ссылок пока пуст. Нажмите «Отправить ссылки».",
            reply_markup=main_menu()
        )
        return

    text = header + "\n\n" + "\n".join([f"{i+1}) {u}" for i, u in enumerate(links)])
    await update.effective_message.reply_text(text, reply_markup=main_menu(), disable_web_page_preview=True)


# ----------------------------
# Хэндлеры
# ----------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Обнуляем режим сбора при старте
    chat_id = update.effective_chat.id
    COLLECT_MODE[chat_id] = False
    COLLECT_BUFFER.pop(chat_id, None)

    await update.effective_message.reply_text(
        "Привет! Я помогу собрать ссылки на группы в Telegram, чтобы вы могли быстро открыть их и покинуть.\n\n"
        "Как пользоваться:\n"
        "1) Нажмите «Отправить ссылки»\n"
        "2) Пришлите сюда любые ссылки на группы и/или пересланные посты\n"
        "3) Нажмите «Отправить» — я соберу ссылки\n"
        "4) Нажмите «Отписаться от групп» — дам кнопки «Открыть» + подсказку как покинуть.\n\n"
        "Важно: я НЕ могу покинуть группы вместо вас автоматически — это ограничение Telegram. "
        "Но я сделаю процесс максимально быстрым.",
        reply_markup=main_menu()
    )


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    data = query.data

    if data == "back":
        COLLECT_MODE[chat_id] = False
        COLLECT_BUFFER.pop(chat_id, None)
        await query.edit_message_text("Главное меню:", reply_markup=main_menu())
        return

    if data in (BTN_SEND, BTN_ADD_MORE):
        # режим сбора
        COLLECT_MODE[chat_id] = True
        if data == BTN_SEND:
            # "Отправить ссылки" — начинаем с чистого буфера (но глобальный список не трогаем)
            COLLECT_BUFFER[chat_id] = set()
        else:
            # "Добавить ещё" — тоже буфер новый, потом добавим к общему списку
            COLLECT_BUFFER[chat_id] = set()

        await query.edit_message_text(
            "Ок! Теперь пришлите сюда любые ссылки на группы и/или пересланные посты.\n"
            "Когда закончите — нажмите «Отправить».",
            reply_markup=collect_menu()
        )
        return

    if data == BTN_DONE:
        # завершаем сбор: добавляем в общий список
        urls = COLLECT_BUFFER.get(chat_id, set())
        added = add_links(urls, added_by=update.effective_user.id if update.effective_user else 0)
        COLLECT_MODE[chat_id] = False
        COLLECT_BUFFER.pop(chat_id, None)

        links = get_all_links()
        if not links:
            await query.edit_message_text(
                "Я не нашёл ссылок. Попробуйте ещё раз: «Отправить ссылки».",
                reply_markup=main_menu()
            )
            return

        await query.edit_message_text(
            f"Готово. Новых ссылок добавлено: {added}\n\n"
            f"Ссылки собраны:\n" + "\n".join([f"{i+1}) {u}" for i, u in enumerate(links)]),
            reply_markup=main_menu(),
            disable_web_page_preview=True
        )
        return

    if data == BTN_RESET:
        clear_links()
        COLLECT_MODE[chat_id] = False
        COLLECT_BUFFER.pop(chat_id, None)
        await query.edit_message_text("Список ссылок очищен. Можно собрать новый.", reply_markup=main_menu())
        return

    if data == BTN_UNSUB:
        links = get_all_links()
        if not links:
            await query.edit_message_text("Список пуст. Нажмите «Отправить ссылки».", reply_markup=main_menu())
            return

        # Отправляем отдельным сообщением список кнопок "Открыть"
        # (Чтобы Telegram не ограничил длину одного сообщения, делаем пачками)
        await query.edit_message_text(
            "Открывайте группы по кнопкам ниже и выходите из них:\n"
            "1) Нажмите кнопку «Открыть группу»\n"
            "2) В группе нажмите ⋯ (или название) → «Покинуть группу»\n\n"
            "Я не могу сделать выход автоматически — это ограничение Telegram.",
            reply_markup=main_menu()
        )

        chunk = 10
        for start_i in range(0, len(links), chunk):
            part = links[start_i:start_i+chunk]
            kb = [[InlineKeyboardButton(f"Открыть группу {start_i+i+1}", url=u)] for i, u in enumerate(part)]
            await query.message.reply_text(
                "Кнопки для открытия:",
                reply_markup=InlineKeyboardMarkup(kb),
                disable_web_page_preview=True
            )
        return


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Принимаем сообщения только если включён режим сбора
    chat_id = update.effective_chat.id
    if not COLLECT_MODE.get(chat_id):
        return

    msg = update.effective_message
    urls = extract_all_tg_links(msg)

    # Дополнительно: если это пересланное сообщение, иногда можно поймать источник
    # Но Telegram может скрывать его. Мы не гарантируем.
    # Ничего страшного: ссылки из текста всё равно соберём.

    if urls:
        buf = COLLECT_BUFFER.setdefault(chat_id, set())
        before = len(buf)
        buf |= urls
        after = len(buf)
        await msg.reply_text(
            f"Собрал ссылок из этого сообщения: {len(urls)} (всего в буфере: {after}).",
            quote=True
        )
    else:
        await msg.reply_text("В этом сообщении не нашёл ссылок на Telegram-группы. Пришлите другое.", quote=True)


def main():
    if not BOT_TOKEN:
        raise SystemExit("Не найден BOT_TOKEN. Смотрите README — нужно добавить токен бота в переменную окружения.")

    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(on_button))
    application.add_handler(MessageHandler(filters.ALL, on_message))

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()