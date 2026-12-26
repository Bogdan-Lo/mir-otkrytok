import asyncio
import hashlib
import html
import hmac
import io
import json
import logging
import os
import re
import shutil
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

import aiosqlite
import httpx
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ChatType, ChatMemberStatus
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("postcards")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
APP_SHORT_NAME = os.getenv("APP_SHORT_NAME", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
DB_PATH = os.getenv("DB_PATH", "postcards.sqlite3")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
OWNER_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
WEB_DIR = Path(__file__).parent / "webapp"
IMPORTED_DIR = Path(DB_PATH).resolve().parent / "imported_cards"
IMPORTED_DIR.mkdir(parents=True, exist_ok=True)

if not BOT_TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в .env")
if not BOT_USERNAME or not APP_SHORT_NAME:
    raise RuntimeError("Укажите BOT_USERNAME и APP_SHORT_NAME в .env")
if not PUBLIC_BASE_URL.startswith("https://"):
    raise RuntimeError("PUBLIC_BASE_URL должен быть публичным HTTPS-адресом")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
admin_sessions = {}
password_pending = set()
login_attempts = {}
creator_wizards = {}

SEED_CARDS = [
    {"id": 1, "title": "Цветочное настроение", "category": "Романтика", "emoji": "🌸",
     "message": "Пусть каждый день расцветает новыми радостями!", "theme": "flower"},
    {"id": 2, "title": "Праздничное сияние", "category": "Праздники", "emoji": "🎉",
     "message": "Пусть сбывается всё самое заветное!", "theme": "party"},
    {"id": 3, "title": "Звёздная мечта", "category": "Космос", "emoji": "🌌",
     "message": "Пусть мечты будут смелыми, а возможности — безграничными!", "theme": "space"},
    {"id": 4, "title": "Тёплые объятия", "category": "Милые", "emoji": "🧸",
     "message": "Отправляю немного тепла и огромную улыбку!", "theme": "cute"},
    {"id": 5, "title": "Золотой момент", "category": "Поздравления", "emoji": "✨",
     "message": "Пусть впереди будет много красивых моментов!", "theme": "gold"},
    {"id": 6, "title": "Морской бриз", "category": "Пожелания", "emoji": "🌊",
     "message": "Пусть на душе всегда будет спокойно и светло!", "theme": "sea"},
    {"id": 7, "title": "С Новым 2027 годом!", "category": "Новый год", "emoji": "🎆",
     "message": "Интерактивная открытка с анимацией и музыкой.", "theme": "gold",
     "url": "/static/cards/new-year-2027/index.html"},
]

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL, category TEXT NOT NULL, emoji TEXT NOT NULL,
                message TEXT NOT NULL, theme TEXT NOT NULL, url TEXT,
                is_hidden INTEGER NOT NULL DEFAULT 0, source_repo TEXT,
                created_by INTEGER
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY, granted_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL,
                updated_by INTEGER, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS private_links (
                token TEXT PRIMARY KEY, card_id INTEGER NOT NULL,
                recipient_id INTEGER NOT NULL, created_by INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            )
        """)
        async with db.execute("SELECT COUNT(*) FROM cards") as cur:
            count = (await cur.fetchone())[0]
        if count == 0:
            for card in SEED_CARDS:
                await db.execute("""
                    INSERT INTO cards(id,title,category,emoji,message,theme,url)
                    VALUES(?,?,?,?,?,?,?)
                """, (card["id"], card["title"], card["category"], card["emoji"],
                      card["message"], card["theme"], card.get("url")))
        await db.commit()

async def remember_user(user):
    if not user:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users(user_id,username,first_name,last_seen)
            VALUES(?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
              username=excluded.username, first_name=excluded.first_name,
              last_seen=CURRENT_TIMESTAMP
        """, (user.id, user.username, user.first_name))
        await db.commit()

def miniapp_link(card_id=None, chat_id=None, private_token=None):
    if private_token:
        payload = f"private_{private_token}"
    elif card_id is None:
        payload = "catalog"
    elif chat_id is not None:
        payload = f"chat_{chat_id}_card_{card_id}"
    else:
        payload = f"card_{card_id}"
    return f"https://t.me/{BOT_USERNAME}/{APP_SHORT_NAME}?startapp={payload}"

def open_button(card_id=None, chat_id=None, label="💌 Открыть открытки", private_token=None):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, url=miniapp_link(
            card_id=card_id, chat_id=chat_id, private_token=private_token))
    ]])

async def get_card(card_id):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM cards WHERE id=?", (card_id,)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None

async def list_cards(include_hidden=False):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        query = "SELECT * FROM cards" if include_hidden else "SELECT * FROM cards WHERE is_hidden=0"
        async with db.execute(query + " ORDER BY id") as cur:
            return [dict(row) for row in await cur.fetchall()]

def is_owner(user_id):
    return user_id in OWNER_IDS

async def is_admin(user_id):
    if is_owner(user_id):
        return True
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)) as cur:
            return await cur.fetchone() is not None

async def require_admin(message):
    uid = message.from_user.id
    if not await is_admin(uid):
        await message.answer("⛔ Эта функция доступна только администраторам.")
        return False
    if admin_sessions.get(uid, 0) < time.time():
        await message.answer("Сначала войдите в админ-панель: /admin")
        return False
    return True

def verify_telegram_init_data(init_data):
    if not init_data:
        return None
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", "")
        if not received_hash:
            return None
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        auth_date = int(values.get("auth_date", "0"))
        if time.time() - auth_date > 86400:
            return None
        return json.loads(values.get("user", "{}"))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None

async def import_github_repository(repo_url, creator_id):
    match = re.fullmatch(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?", repo_url.strip())
    if not match:
        raise ValueError("Нужна ссылка именно на репозиторий GitHub, например https://github.com/user/project")
    owner, repo = match.groups()
    if repo.endswith(".git"):
        repo = repo[:-4]
    api_url = f"https://api.github.com/repos/{owner}/{repo}/zipball"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "MirOtkrytokBot"}
    async with httpx.AsyncClient(timeout=45, follow_redirects=True, headers=headers) as client:
        response = await client.get(api_url)
    if response.status_code == 404:
        raise ValueError("Репозиторий не найден или он закрытый. Поддерживаются публичные репозитории.")
    response.raise_for_status()
    archive = response.content
    if len(archive) > 20 * 1024 * 1024:
        raise ValueError("Архив слишком большой (лимит 20 МБ).")
    card_id = (await list_cards(True))
    next_id = max([c["id"] for c in card_id], default=0) + 1
    folder_name = f"{owner}-{repo}-{next_id}"
    destination = IMPORTED_DIR / folder_name
    destination.mkdir(parents=True, exist_ok=False)
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            members = [i for i in zf.infolist() if not i.is_dir()]
            if len(members) > 100:
                raise ValueError("В репозитории слишком много файлов (лимит 100).")
            root = members[0].filename.split("/", 1)[0] + "/"
            total = 0
            safe_files = []
            for info in members:
                relative = info.filename[len(root):] if info.filename.startswith(root) else info.filename
                path = Path(relative)
                mode = (info.external_attr >> 16) & 0o170000
                if not relative or path.is_absolute() or ".." in path.parts or mode == 0o120000:
                    continue
                total += info.file_size
                if total > 40 * 1024 * 1024:
                    raise ValueError("Распакованные файлы слишком большие (лимит 40 МБ).")
                safe_files.append((info, path))
            index_item = next(((i, p) for i, p in safe_files if p.name.lower() == "index.html"), None)
            if not index_item:
                raise ValueError("В репозитории не найден index.html. Добавьте главную HTML-страницу открытки.")
            for info, relative in safe_files:
                target = (destination / relative).resolve()
                if not target.is_relative_to(destination.resolve()):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
            index_path = index_item[1].as_posix()
            html = (destination / index_item[1]).read_text("utf-8", errors="replace")
            if "<html" not in html.lower() and "<!doctype" not in html.lower():
                raise ValueError("Файл index.html не похож на HTML-страницу.")
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    title = re.sub(r"[-_]+", " ", repo).strip().title() or "Новая открытка"
    url = f"/cards-imported/{folder_name}/{index_path}"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO cards(title,category,emoji,message,theme,url,source_repo,created_by)
            VALUES(?,?,?,?,?,?,?,?)
        """, (title, "Из GitHub", "💌", "Интерактивная открытка.", "gold",
              url, f"https://github.com/{owner}/{repo}", creator_id))
        async with db.execute("SELECT last_insert_rowid()") as cur:
            new_id = (await cur.fetchone())[0]
        await db.commit()
    return new_id, title

async def is_chat_admin(message: Message) -> bool:
    if message.chat.type == ChatType.PRIVATE:
        return True
    member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)

@dp.message(CommandStart())
async def start(message: Message):
    await remember_user(message.from_user)
    await message.answer(
        "💌 Добро пожаловать в «Мир открыток»!\n\n"
        "Здесь собраны открытки разных стилей с анимацией и эффектами.\n"
        "Открой каталог или вызови открытку командой /card 1.\n\n"
        "Создать свою открытку: /create\nМои открытки: /mycards",
        reply_markup=open_button()
    )

@dp.message(Command("cards"))
async def cards_command(message: Message):
    cards = await list_cards()
    lines = ["💌 Общий каталог открыток:"]
    lines.extend(f"/card {c['id']} — {c['emoji']} {c['title']}" for c in cards)
    await message.answer("\n".join(lines), reply_markup=open_button())

@dp.message(Command("card"))
async def card_command(message: Message):
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /card 1\nСписок открыток: /cards")
        return
    card = await get_card(int(parts[1]))
    if not card or card["is_hidden"]:
        await message.answer("Такой открытки нет в общем каталоге.")
        return
    await message.answer(
        f"{card['emoji']} <b>{card['title']}</b>\n\n{card['message']}",
        reply_markup=open_button(card["id"], message.chat.id, "💌 Открыть эту открытку"),
        parse_mode="HTML"
    )

@dp.message(Command("admin"))
async def admin_login(message: Message):
    uid = message.from_user.id
    if not await is_admin(uid):
        await message.answer("⛔ У вас нет доступа к админ-панели. Попросите владельца выдать права.")
        return
    if not ADMIN_PASSWORD:
        await message.answer("Админ-пароль ещё не настроен владельцем в настройках хостинга.")
        return
    password_pending.add(uid)
    await message.answer("🔐 Введите пароль администратора одним сообщением. Сообщение с паролем будет удалено.")

@dp.message(Command("admin_help"))
async def admin_help(message: Message):
    if not await require_admin(message):
        return
    await message.answer(
        "🛠 <b>Команды админ-панели</b>\n"
        "/admin_add ссылка — добавить открытку из публичного GitHub-репозитория с index.html\n"
        "/admin_create — создать открытку через мастер\n"
        "/admin_cards — все открытки, включая скрытые\n"
        "/admin_hide ID — скрыть из общего каталога\n"
        "/admin_show ID — вернуть в общий каталог\n"
        "/admin_delete ID — удалить открытку\n"
        "/admin_users — список пользователей, которые запускали бота\n"
        "/admin_send ID USER_ID — отправить открытку выбранному пользователю\n"
        "/admin_open ID — открыть скрытую открытку самому администратору\n"
        "/admin_grant USER_ID — выдать права администратора (только владелец)\n"
        "/admin_revoke USER_ID — забрать права (только владелец)",
        parse_mode="HTML"
    )

@dp.message(Command("admin_add"))
async def admin_add(message: Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Пришлите ссылку так: /admin_add https://github.com/user/repository")
        return
    status = await message.answer("⏳ Проверяю репозиторий и загружаю файлы открытки…")
    try:
        card_id, title = await import_github_repository(parts[1], message.from_user.id)
        await status.edit_text(f"✅ Открытка «{title}» добавлена! Её номер: {card_id}. Сейчас она видна в общем каталоге.")
    except Exception as exc:
        log.exception("GitHub postcard import failed")
        await status.edit_text(f"Не удалось добавить открытку: {str(exc)[:700]}")

@dp.message(Command("admin_cards"))
async def admin_cards(message: Message):
    if not await require_admin(message):
        return
    cards = await list_cards(True)
    if not cards:
        await message.answer("Каталог пуст.")
        return
    lines = ["🗂 <b>Все открытки</b> (скрытые отмечены 🔒):"]
    for c in cards:
        mark = "🔒" if c["is_hidden"] else "🌐"
        lines.append(f"{mark} <b>#{c['id']} {c['title']}</b> — {c['category']}")
    await message.answer("\n".join(lines), parse_mode="HTML")

async def set_card_visibility(message, hidden):
    if not await require_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Укажите номер открытки, например: /admin_hide 8")
        return
    card = await get_card(int(parts[1]))
    if not card:
        await message.answer("Открытка не найдена.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE cards SET is_hidden=? WHERE id=?", (int(hidden), card["id"]))
        await db.commit()
    await message.answer(("🔒 Открытка скрыта от общего каталога." if hidden else "🌐 Открытка снова опубликована.") +
                         f"\n{card['emoji']} {card['title']}")

@dp.message(Command("admin_hide"))
async def admin_hide(message: Message):
    await set_card_visibility(message, True)

@dp.message(Command("admin_show"))
async def admin_show(message: Message):
    await set_card_visibility(message, False)

@dp.message(Command("admin_delete"))
async def admin_delete(message: Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Укажите номер открытки, например: /admin_delete 8")
        return
    card = await get_card(int(parts[1]))
    if not card:
        await message.answer("Открытка не найдена.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM cards WHERE id=?", (card["id"],))
        await db.execute("DELETE FROM private_links WHERE card_id=?", (card["id"],))
        await db.commit()
    if card.get("url", "").startswith("/cards-imported/"):
        relative = card["url"].removeprefix("/cards-imported/")
        target = (IMPORTED_DIR / relative).resolve()
        if target.is_relative_to(IMPORTED_DIR.resolve()):
            folder = target
            while folder.parent != IMPORTED_DIR.resolve() and folder.parent.is_relative_to(IMPORTED_DIR.resolve()):
                folder = folder.parent
            shutil.rmtree(folder, ignore_errors=True)
    await message.answer(f"🗑 Открытка «{card['title']}» удалена.")

@dp.message(Command("admin_users"))
async def admin_users(message: Message):
    if not await require_admin(message):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id,username,first_name FROM users ORDER BY last_seen DESC LIMIT 50") as cur:
            rows = await cur.fetchall()
    if not rows:
        await message.answer("Пока никто не запускал бота.")
        return
    lines = ["👥 <b>Пользователи бота</b> (последние 50):"]
    for uid, username, first_name in rows:
        label = f"@{username}" if username else (first_name or "Пользователь")
        lines.append(f"{label} — <code>{uid}</code>")
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(Command("admin_send"))
async def admin_send(message: Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Формат: /admin_send НОМЕР_ОТКРЫТКИ TELEGRAM_USER_ID\nСписок пользователей: /admin_users")
        return
    card_id, recipient_id = int(parts[1]), int(parts[2])
    card = await get_card(card_id)
    if not card:
        await message.answer("Открытка не найдена.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM users WHERE user_id=?", (recipient_id,)) as cur:
            known = await cur.fetchone()
    if not known:
        await message.answer("Этот пользователь ещё не запускал бота. Попросите его нажать /start, затем повторите отправку.")
        return
    token = uuid.uuid4().hex + uuid.uuid4().hex
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO private_links(token,card_id,recipient_id,created_by,expires_at) VALUES(?,?,?,?,?)",
                         (token, card_id, recipient_id, message.from_user.id, int(time.time()) + 30*86400))
        await db.commit()
    try:
        await bot.send_message(
            recipient_id,
            f"💌 Вам отправили персональную открытку: <b>{card['title']}</b>",
            reply_markup=open_button(label="✨ Открыть персональную открытку", private_token=token),
            parse_mode="HTML"
        )
        await message.answer("✅ Персональная ссылка отправлена. Она действует 30 дней и открывается только в Telegram-аккаунте получателя.")
    except Exception:
        await message.answer("Не получилось отправить сообщение. Проверьте, что получатель не заблокировал бота.")

@dp.message(Command("admin_open"))
async def admin_open(message: Message):
    if not await require_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /admin_open НОМЕР_ОТКРЫТКИ")
        return
    card = await get_card(int(parts[1]))
    if not card:
        await message.answer("Открытка не найдена.")
        return
    token = uuid.uuid4().hex + uuid.uuid4().hex
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO private_links(token,card_id,recipient_id,created_by,expires_at) VALUES(?,?,?,?,?)",
                         (token, card["id"], message.from_user.id, message.from_user.id, int(time.time()) + 30*86400))
        await db.commit()
    await message.answer(
        f"🔒 Ссылка для просмотра «{card['title']}» доступна только вашему Telegram-аккаунту в течение 30 дней.",
        reply_markup=open_button(label="👁 Открыть скрытую открытку", private_token=token)
    )

@dp.message(Command("admin_grant"))
async def admin_grant(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("Выдавать права администратора может только владелец бота.")
        return
    if not await require_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /admin_grant TELEGRAM_USER_ID")
        return
    uid = int(parts[1])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO admins(user_id,granted_by) VALUES(?,?)",
                         (uid, message.from_user.id))
        await db.commit()
    await message.answer(f"✅ Пользователю {uid} выданы права администратора. Для входа ему понадобится пароль.")

@dp.message(Command("admin_revoke"))
async def admin_revoke(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("Забирать права администратора может только владелец бота.")
        return
    if not await require_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /admin_revoke TELEGRAM_USER_ID")
        return
    uid = int(parts[1])
    if is_owner(uid):
        await message.answer("Нельзя отозвать права владельца, заданные в настройках хостинга.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM admins WHERE user_id=?", (uid,))
        await db.commit()
    admin_sessions.pop(uid, None)
    await message.answer(f"Права администратора у пользователя {uid} отозваны.")

@dp.message(Command("setcard"))
async def set_chat_card(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        await message.answer("Эта команда предназначена для групповых чатов.")
        return
    if not await is_chat_admin(message):
        await message.answer("Изменять открытку чата может только администратор.")
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /setcard 1\nПосмотреть открытки: /cards")
        return
    card_id = int(parts[1])
    card = await get_card(card_id)
    if not card or card["is_hidden"]:
        await message.answer("Такой открытки нет в общем каталоге.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL,
                updated_by INTEGER, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            INSERT INTO chat_settings(chat_id, card_id, updated_by)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET card_id=excluded.card_id,
                updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP
        """, (message.chat.id, card_id, message.from_user.id))
        await db.commit()
    await message.answer(f"Готово! Для этого чата выбрана открытка: {card['emoji']} {card['title']}.\nОткрыть её можно командой /mycard.")

@dp.message(Command("mycard"))
async def my_chat_card(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        await message.answer("Персональная открытка чата доступна в группах.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT card_id FROM chat_settings WHERE chat_id=?", (message.chat.id,)) as cur:
            row = await cur.fetchone()
    if not row:
        await message.answer("Для этого чата ещё не выбрана открытка. Администратор может задать её командой /setcard 1.")
        return
    card = await get_card(int(row[0]))
    if not card or card["is_hidden"]:
        await message.answer("Сохранённая открытка больше недоступна.")
        return
    await message.answer(f"Открытка этого чата: {card['emoji']} {card['title']}",
                         reply_markup=open_button(card["id"], message.chat.id, "💌 Открыть открытку чата"))


@dp.message(Command("create"))
async def create_postcard(message: Message):
    creator_wizards[message.from_user.id] = {"step": "title", "admin": False}
    await message.answer(
        "🎨 Давайте создадим открытку!\nНапишите её название.\n\n"
        "Важно: на бесплатном хостинге созданные открытки могут исчезнуть после перезапуска сервера. "
        "Сохраните текст поздравления отдельно.\nДля отмены: /cancel"
    )

@dp.message(Command("admin_create"))
async def admin_create_postcard(message: Message):
    if not await require_admin(message):
        return
    creator_wizards[message.from_user.id] = {"step": "title", "admin": True}
    await message.answer("🎨 Создание открытки от имени администратора.\nНапишите название.\n/cancel — отмена.")

@dp.message(Command("cancel"))
async def cancel_creation(message: Message):
    if creator_wizards.pop(message.from_user.id, None):
        await message.answer("Создание открытки отменено.")
    else:
        await message.answer("Сейчас нет активного создания открытки.")

@dp.message(Command("mycards"))
async def my_created_cards(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id,title FROM cards WHERE created_by=? ORDER BY id DESC", (message.from_user.id,)) as cur:
            rows = await cur.fetchall()
    if not rows:
        await message.answer("У вас пока нет созданных открыток. Начните с команды /create.")
        return
    lines = ["🎨 <b>Ваши открытки</b> (личные):"]
    lines.extend(f"#{row['id']} — {html.escape(row['title'])}\n/sharecard {row['id']} — получить ссылку для друга" for row in rows)
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(Command("sharecard"))
async def share_created_card(message: Message):
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /sharecard НОМЕР")
        return
    card = await get_card(int(parts[1]))
    if not card or int(card.get("created_by") or 0) != message.from_user.id:
        await message.answer("Можно делиться только своими открытками.")
        return
    token = uuid.uuid4().hex + uuid.uuid4().hex
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO private_links(token,card_id,recipient_id,created_by,expires_at) VALUES(?,?,?,?,?)",
                         (token, card["id"], 0, message.from_user.id, int(time.time()) + 30*86400))
        await db.commit()
    await message.answer(
        f"🔗 Ссылка на «{html.escape(card['title'])}» готова. Её можно отправить другу; она действует 30 дней.",
        reply_markup=open_button(label="💌 Открыть / поделиться открыткой", private_token=token),
        parse_mode="HTML"
    )


async def save_created_postcard(message: Message, wizard: dict, hidden: bool):
    uid = message.from_user.id
    title = wizard["title"]
    greeting = wizard["message"]
    theme = wizard["theme"]
    emoji = {"flower":"🌸","party":"🎉","space":"🌌","cute":"🧸","gold":"✨","sea":"🌊"}[theme]
    folder = f"created-{uid}-{uuid.uuid4().hex[:10]}"
    destination = IMPORTED_DIR / folder
    destination.mkdir(parents=True, exist_ok=True)
    safe_title, safe_message = html.escape(title), html.escape(greeting).replace("\n", "<br>")
    backgrounds = {"flower":"linear-gradient(135deg,#542d62,#d77eaa)", "party":"linear-gradient(135deg,#7b254c,#ef9a52)", "space":"linear-gradient(135deg,#101735,#4c3b86)", "cute":"linear-gradient(135deg,#754f75,#e7a9c5)", "gold":"linear-gradient(135deg,#49351a,#c99a45)", "sea":"linear-gradient(135deg,#063c56,#55b7bd)"}\n    page = f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{safe_title}</title><style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;font-family:Georgia,serif;background:{backgrounds[theme]};color:#fff}}.card{{max-width:620px;width:100%;padding:48px 28px;text-align:center;border:1px solid #ffffff66;border-radius:28px;background:#ffffff18;box-shadow:0 20px 70px #0005;backdrop-filter:blur(8px)}}.emoji{{font-size:64px}}h1{{font-size:clamp(28px,7vw,46px)}}p{{font-size:22px;line-height:1.6;white-space:normal}}.sign{{margin-top:32px;opacity:.8}}</style><body><main class="card"><div class="emoji">{emoji}</div><h1>{safe_title}</h1><p>{safe_message}</p><div class="sign">С теплом 💌</div></main></body></html>"""
    (destination / "index.html").write_text(page, encoding="utf-8")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO cards(title,category,emoji,message,theme,url,is_hidden,created_by) VALUES(?,?,?,?,?,?,?,?)",
                         (title, "Мои открытки", emoji, greeting, theme, f"/cards-imported/{folder}/index.html", int(hidden), uid))
        async with db.execute("SELECT last_insert_rowid()") as cur:
            card_id = (await cur.fetchone())[0]
        await db.commit()
    creator_wizards.pop(uid, None)
    if hidden:
        await message.answer(f"✅ Открытка «{title}» создана и сохранена как личная.\nНомер: {card_id}. Команда /sharecard {card_id} выдаст ссылку для друга.\n\nНапоминание: бесплатный сервер может очистить временные файлы при перезапуске.")
    else:
        await message.answer(f"✅ Открытка «{title}» опубликована в общем каталоге! Номер: {card_id}.\n\nНапоминание: бесплатный сервер может очистить временные файлы при перезапуске.")

@dp.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "Команды бота:\n/start — главное меню\n/cards — общий каталог\n/card 1 — открыть открытку №1\n"
        "/setcard 1 — назначить открытку чату (администратор группы)\n/mycard — открыть открытку чата\n"
        "/create — создать личную открытку\n/mycards — мои открытки\n/sharecard 1 — получить ссылку для друга\n"
        "/admin — вход в панель управления (для администраторов)\n/help — эта справка"
    )

@dp.message()
async def admin_password_handler(message: Message):
    uid = message.from_user.id if message.from_user else None
    wizard = creator_wizards.get(uid)
    if wizard and message.text and not message.text.startswith("/"):
        value = message.text.strip()
        if wizard["step"] == "title":
            if not value or len(value) > 80:
                await message.answer("Название должно быть от 1 до 80 символов. Попробуйте ещё раз.")
                return
            wizard["title"] = value
            wizard["step"] = "message"
            await message.answer("Теперь напишите текст поздравления (до 1500 символов).")
            return
        if wizard["step"] == "message":
            if not value or len(value) > 1500:
                await message.answer("Текст должен быть от 1 до 1500 символов. Попробуйте ещё раз.")
                return
            wizard["message"] = value
            wizard["step"] = "theme"
            await message.answer("Выберите фон, отправив одно слово:\nflower — цветы 🌸\nparty — праздник 🎉\nspace — космос 🌌\ncute — милый 🧸\ngold — золотой ✨\nsea — море 🌊")
            return
        if wizard["step"] == "theme":
            if value not in {"flower", "party", "space", "cute", "gold", "sea"}:
                await message.answer("Напишите один вариант: flower, party, space, cute, gold или sea.")
                return
            wizard["theme"] = value
            if wizard["admin"]:
                if not await is_admin(uid) or admin_sessions.get(uid, 0) < time.time():
                    creator_wizards.pop(uid, None)
                    await message.answer("Сессия администратора истекла. Начните заново: /admin_create")
                    return
                wizard["step"] = "visibility"
                await message.answer("Публиковать открытку в общем каталоге? Ответьте: public или private.")
                return
            await save_created_postcard(message, wizard, True)
            return
        if wizard["step"] == "visibility":
            if value not in {"public", "private"}:
                await message.answer("Ответьте public (в общий каталог) или private (скрытая).")
                return
            await save_created_postcard(message, wizard, value == "private")
            return
    if uid not in password_pending or not message.text:
        return
    password_pending.discard(uid)
    attempts, since = login_attempts.get(uid, (0, time.time()))
    if time.time() - since > 900:
        attempts, since = 0, time.time()
    if attempts >= 5:
        await message.answer("Слишком много попыток. Подождите 15 минут.")
        return
    supplied = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass
    if hmac.compare_digest(supplied, ADMIN_PASSWORD):
        login_attempts.pop(uid, None)
        admin_sessions[uid] = time.time() + 1800
        await bot.send_message(uid, "✅ Вход выполнен. Сессия действует 30 минут.\nОткройте /admin_help для списка команд.")
    else:
        login_attempts[uid] = (attempts + 1, since)
        await bot.send_message(uid, "❌ Неверный пароль. Повторите /admin для новой попытки.")

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    IMPORTED_DIR.mkdir(parents=True, exist_ok=True)
    polling_task = asyncio.create_task(dp.start_polling(bot))
    yield
    polling_task.cancel()
    try:
        await polling_task
    except asyncio.CancelledError:
        pass
    await bot.session.close()

app = FastAPI(title="Мир открыток", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
app.mount("/cards-imported", StaticFiles(directory=IMPORTED_DIR), name="imported_cards")

@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/api/cards")
async def api_cards():
    return {"cards": await list_cards()}

@app.get("/api/private-card/{token}")
async def api_private_card(token: str, x_telegram_init_data: str = Header(default="")):
    user = verify_telegram_init_data(x_telegram_init_data)
    if not user or not user.get("id"):
        raise HTTPException(status_code=403, detail="Откройте персональную открытку в Telegram.")
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT card_id,recipient_id,expires_at FROM private_links WHERE token=?", (token,)
        ) as cur:
            link = await cur.fetchone()
    if not link or (int(link[1]) != 0 and int(link[1]) != int(user["id"])) or int(link[2]) < int(time.time()):
        raise HTTPException(status_code=404, detail="Ссылка недействительна или предназначена другому получателю.")
    card = await get_card(int(link[0]))
    if not card:
        raise HTTPException(status_code=404, detail="Открытка больше не существует.")
    card.pop("source_repo", None)
    card.pop("created_by", None)
    return {"card": card}

@app.get("/health")
async def health():
    return {"status": "ok"}

if __name__ == "__main__":
    uvicorn.run("bot:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
