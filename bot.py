import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ChatType, ChatMemberStatus
from dotenv import load_dotenv
from fastapi import FastAPI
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
WEB_DIR = Path(__file__).parent / "webapp"

if not BOT_TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в .env")
if not BOT_USERNAME or not APP_SHORT_NAME:
    raise RuntimeError("Укажите BOT_USERNAME и APP_SHORT_NAME в .env")
if not PUBLIC_BASE_URL.startswith("https://"):
    raise RuntimeError("PUBLIC_BASE_URL должен быть публичным HTTPS-адресом")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

CARDS = [
    {"id": 1, "title": "Цветочное настроение", "category": "Романтика",
     "emoji": "🌸", "message": "Пусть каждый день расцветает новыми радостями!",
     "theme": "flower"},
    {"id": 2, "title": "Праздничное сияние", "category": "Праздники",
     "emoji": "🎉", "message": "Пусть сбывается всё самое заветное!",
     "theme": "party"},
    {"id": 3, "title": "Звёздная мечта", "category": "Космос",
     "emoji": "🌌", "message": "Пусть мечты будут смелыми, а возможности — безграничными!",
     "theme": "space"},
    {"id": 4, "title": "Тёплые объятия", "category": "Милые",
     "emoji": "🧸", "message": "Отправляю немного тепла и огромную улыбку!",
     "theme": "cute"},
    {"id": 5, "title": "Золотой момент", "category": "Поздравления",
     "emoji": "✨", "message": "Пусть впереди будет много красивых моментов!",
     "theme": "gold"},
    {"id": 6, "title": "Морской бриз", "category": "Пожелания",
     "emoji": "🌊", "message": "Пусть на душе всегда будет спокойно и светло!",
     "theme": "sea"},
    {"id": 7, "title": "С Новым 2027 годом!", "category": "Новый год",
     "emoji": "🎆", "message": "Интерактивная открытка с анимацией и музыкой.",
     "theme": "gold", "url": "/static/cards/new-year-2027/index.html"},
]

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER PRIMARY KEY,
                card_id INTEGER NOT NULL,
                updated_by INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.commit()

def miniapp_link(card_id=None, chat_id=None):
    if card_id is None:
        payload = "catalog"
    elif chat_id is not None:
        payload = f"chat_{chat_id}_card_{card_id}"
    else:
        payload = f"card_{card_id}"
    return f"https://t.me/{BOT_USERNAME}/{APP_SHORT_NAME}?startapp={payload}"

def open_button(card_id=None, chat_id=None, label="💌 Открыть открытки"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=label,
            url=miniapp_link(card_id=card_id, chat_id=chat_id)
        )
    ]])

def find_card(card_id):
    return next((c for c in CARDS if c["id"] == card_id), None)

async def is_chat_admin(message: Message) -> bool:
    if message.chat.type == ChatType.PRIVATE:
        return True
    member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)

@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "💌 Добро пожаловать в «Мир открыток»!\n\n"
        "Здесь собраны открытки разных стилей с анимацией и эффектами.\n"
        "Открой каталог или вызови конкретную открытку командой /card 1.",
        reply_markup=open_button()
    )

@dp.message(Command("cards"))
async def cards_command(message: Message):
    lines = ["💌 Каталог открыток:"]
    for card in CARDS:
        lines.append(f"/card {card['id']} — {card['emoji']} {card['title']}")
    await message.answer("\n".join(lines), reply_markup=open_button())

@dp.message(Command("card"))
async def card_command(message: Message):
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /card 1\nСписок открыток: /cards")
        return
    card_id = int(parts[1])
    card = find_card(card_id)
    if not card:
        await message.answer("Не нашёл такую открытку. Посмотрите список: /cards")
        return
    await message.answer(
        f"{card['emoji']} <b>{card['title']}</b>\n\n{card['message']}",
        reply_markup=open_button(card_id, message.chat.id,
                                 "💌 Открыть эту открытку"),
        parse_mode="HTML"
    )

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
    card = find_card(card_id)
    if not card:
        await message.answer("Такой открытки нет. Посмотрите каталог: /cards")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO chat_settings(chat_id, card_id, updated_by)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                card_id=excluded.card_id,
                updated_by=excluded.updated_by,
                updated_at=CURRENT_TIMESTAMP
        """, (message.chat.id, card_id, message.from_user.id))
        await db.commit()
    await message.answer(
        f"Готово! Для этого чата выбрана открытка: "
        f"{card['emoji']} {card['title']}.\n"
        "Открыть её можно командой /mycard."
    )

@dp.message(Command("mycard"))
async def my_chat_card(message: Message):
    if message.chat.type == ChatType.PRIVATE:
        await message.answer("Персональная открытка чата доступна в группах.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT card_id FROM chat_settings WHERE chat_id=?",
            (message.chat.id,)
        ) as cursor:
            row = await cursor.fetchone()
    if not row:
        await message.answer("Для этого чата ещё не выбрана открытка. Администратор может задать её командой /setcard 1.")
        return
    card = find_card(int(row[0]))
    if not card:
        await message.answer("Сохранённая открытка больше недоступна.")
        return
    await message.answer(
        f"Открытка этого чата: {card['emoji']} {card['title']}",
        reply_markup=open_button(card["id"], message.chat.id,
                                 "💌 Открыть открытку чата")
    )

@dp.message(Command("help"))
async def help_command(message: Message):
    await message.answer(
        "Команды бота:\n"
        "/start — главное меню\n"
        "/cards — каталог\n"
        "/card 1 — открыть открытку №1\n"
        "/setcard 1 — назначить открытку чату (администратор)\n"
        "/mycard — открыть открытку, назначенную чату\n"
        "/help — эта справка"
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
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

@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")

@app.get("/api/cards")
async def api_cards():
    return {"cards": CARDS}

@app.get("/health")
async def health():
    return {"status": "ok"}

if __name__ == "__main__":
    uvicorn.run("bot:app", host="0.0.0.0",
                port=int(os.getenv("PORT", "8000")), reload=False)
