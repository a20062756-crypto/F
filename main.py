import asyncio
import logging
import os
import sqlite3
import uuid
from html import escape

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.deep_linking import create_start_link
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DB_PATH", "bot.sqlite3")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set")
    raise RuntimeError("Set BOT_TOKEN in Render Environment.")
if not WEBHOOK_BASE_URL:
    raise RuntimeError("Set WEBHOOK_BASE_URL in Render Environment, e.g. https://your-service.onrender.com")
if not WEBHOOK_SECRET:
    raise RuntimeError("Set WEBHOOK_SECRET in Render Environment.")

WEBHOOK_PATH = f"/telegram-webhook/{WEBHOOK_SECRET}"
WEBHOOK_URL = f"{WEBHOOK_BASE_URL}{WEBHOOK_PATH}"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


# -------------------- DATABASE --------------------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS polls (
            id TEXT PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            question_count INTEGER NOT NULL,
            required_correct INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            poll_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            question_text TEXT NOT NULL,
            answer1 TEXT NOT NULL,
            answer1_correct INTEGER NOT NULL,
            answer2 TEXT NOT NULL,
            answer2_correct INTEGER NOT NULL,
            FOREIGN KEY (poll_id) REFERENCES polls(id) ON DELETE CASCADE,
            UNIQUE (poll_id, position)
        );

        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            poll_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            first_name TEXT,
            score INTEGER NOT NULL,
            total INTEGER NOT NULL,
            passed INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (poll_id) REFERENCES polls(id) ON DELETE CASCADE,
            UNIQUE (poll_id, user_id)
        );
        """)
        conn.commit()


def save_poll(owner_id: int, questions: list, required: int) -> str:
    poll_id = uuid.uuid4().hex[:12]
    with db() as conn:
        conn.execute(
            "INSERT INTO polls (id, owner_id, question_count, required_correct) VALUES (?, ?, ?, ?)",
            (poll_id, owner_id, len(questions), required),
        )
        for i, q in enumerate(questions, start=1):
            conn.execute("""
                INSERT INTO questions
                (poll_id, position, question_text, answer1, answer1_correct, answer2, answer2_correct)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                poll_id, i, q["question"], q["answer1"], int(q["answer1_correct"]),
                q["answer2"], int(q["answer2_correct"])
            ))
        conn.commit()
    return poll_id


def get_poll(poll_id: str):
    with db() as conn:
        poll = conn.execute("SELECT * FROM polls WHERE id = ?", (poll_id,)).fetchone()
        if not poll:
            return None, []
        questions = conn.execute(
            "SELECT * FROM questions WHERE poll_id = ? ORDER BY position",
            (poll_id,),
        ).fetchall()
        return poll, questions


def get_user_polls(user_id: int):
    with db() as conn:
        return conn.execute(
            "SELECT * FROM polls WHERE owner_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()


def has_attempt(poll_id: str, user_id: int) -> bool:
    with db() as conn:
        return conn.execute(
            "SELECT 1 FROM attempts WHERE poll_id = ? AND user_id = ?",
            (poll_id, user_id),
        ).fetchone() is not None


def save_attempt(poll_id: str, user, score: int, total: int, passed: bool) -> bool:
    try:
        with db() as conn:
            conn.execute("""
                INSERT INTO attempts
                (poll_id, user_id, username, first_name, score, total, passed)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                poll_id, user.id, user.username, user.first_name,
                score, total, int(passed)
            ))
            conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


# -------------------- KEYBOARDS --------------------

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✨ Создать опрос", callback_data="create_poll")],
        [InlineKeyboardButton(text="📋 Мои опросы", callback_data="my_polls")],
    ])


def count_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="3", callback_data="count:3"),
        InlineKeyboardButton(text="5", callback_data="count:5"),
        InlineKeyboardButton(text="10", callback_data="count:10"),
    ]])


def yes_no_keyboard(prefix: str):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да", callback_data=f"{prefix}:1"),
        InlineKeyboardButton(text="❌ Нет", callback_data=f"{prefix}:0"),
    ]])


def threshold_keyboard(maximum: int):
    buttons = [
        InlineKeyboardButton(text=str(n), callback_data=f"threshold:{n}")
        for n in range(1, maximum + 1)
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        buttons[i:i + 5] for i in range(0, len(buttons), 5)
    ])


# -------------------- STATES --------------------

class CreatePoll(StatesGroup):
    choosing_count = State()
    question_text = State()
    answer1_text = State()
    answer1_correct = State()
    answer2_text = State()
    answer2_correct = State()
    choosing_threshold = State()


# -------------------- START / MENU --------------------

@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    payload = parts[1].strip() if len(parts) > 1 else None

    if payload and payload.startswith("poll_"):
        await begin_poll(message, payload[5:])
        return

    await message.answer(
        "✨ Привет! Бот сделан для людей, которые хотят познакомиться "
        "или найти новых друзей ✨\n\n"
        "Создай свой опрос, отправь персональную ссылку и узнай, "
        "кто хочет с тобой познакомиться!",
        reply_markup=main_menu(),
    )


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено. Чтобы открыть меню, напиши /start")


@dp.callback_query(F.data == "create_poll")
async def create_poll_start(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(CreatePoll.choosing_count)
    await callback.message.answer(
        "Сколько вопросов будет в твоём опросе?",
        reply_markup=count_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "my_polls")
async def my_polls(callback: CallbackQuery):
    rows = get_user_polls(callback.from_user.id)
    if not rows:
        await callback.message.answer("У тебя пока нет созданных опросов ✨")
        await callback.answer()
        return

    me = await bot.get_me()
    lines = ["📋 <b>Твои опросы:</b>\n"]
    for index, row in enumerate(rows, start=1):
        link = f"https://t.me/{me.username}?start=poll_{row['id']}"
        lines.append(
            f"{index}. Опрос на {row['question_count']} вопросов\n"
            f"Нужно правильных ответов: {row['required_correct']}\n"
            f"🔗 <code>{escape(link)}</code>\n"
        )
    await callback.message.answer("\n".join(lines), disable_web_page_preview=True)
    await callback.answer()


# -------------------- CREATE POLL --------------------

@dp.callback_query(CreatePoll.choosing_count, F.data.startswith("count:"))
async def choose_count(callback: CallbackQuery, state: FSMContext):
    count = int(callback.data.split(":")[1])
    if count not in (3, 5, 10):
        await callback.answer("Неверное количество", show_alert=True)
        return
    await state.update_data(question_count=count, current=0, questions=[])
    await state.set_state(CreatePoll.question_text)
    await callback.message.answer("Хорошо! Напиши свой первый вопрос ✨")
    await callback.answer()


@dp.message(CreatePoll.question_text)
async def receive_question(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text:
        await message.answer("Отправь вопрос обычным текстовым сообщением.")
        return
    if len(text) > 500:
        await message.answer("Вопрос слишком длинный. Максимум 500 символов.")
        return
    await state.update_data(current_question={"question": text})
    await state.set_state(CreatePoll.answer1_text)
    await message.answer("✨ Отлично! Напиши первый вариант ответа.")


@dp.message(CreatePoll.answer1_text)
async def receive_answer1(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text:
        await message.answer("Отправь вариант ответа обычным текстом.")
        return
    if len(text) > 300:
        await message.answer("Ответ слишком длинный. Максимум 300 символов.")
        return
    await state.update_data(answer1=text)
    await state.set_state(CreatePoll.answer1_correct)
    await message.answer("Этот вариант правильный?", reply_markup=yes_no_keyboard("a1correct"))


@dp.callback_query(CreatePoll.answer1_correct, F.data.startswith("a1correct:"))
async def choose_answer1_correct(callback: CallbackQuery, state: FSMContext):
    await state.update_data(answer1_correct=bool(int(callback.data.split(":")[1])))
    await state.set_state(CreatePoll.answer2_text)
    await callback.message.answer("Теперь напиши второй вариант ответа.")
    await callback.answer()


@dp.message(CreatePoll.answer2_text)
async def receive_answer2(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text:
        await message.answer("Отправь вариант ответа обычным текстом.")
        return
    if len(text) > 300:
        await message.answer("Ответ слишком длинный. Максимум 300 символов.")
        return
    await state.update_data(answer2=text)
    await state.set_state(CreatePoll.answer2_correct)
    await message.answer("Этот вариант правильный?", reply_markup=yes_no_keyboard("a2correct"))


@dp.callback_query(CreatePoll.answer2_correct, F.data.startswith("a2correct:"))
async def choose_answer2_correct(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    current_question = data["current_question"]
    current_question.update({
        "answer1": data["answer1"],
        "answer1_correct": data["answer1_correct"],
        "answer2": data["answer2"],
        "answer2_correct": bool(int(callback.data.split(":")[1])),
    })

    questions = data["questions"]
    questions.append(current_question)
    current = data["current"] + 1
    count = data["question_count"]
    await state.update_data(questions=questions, current=current)

    if current < count:
        await state.set_state(CreatePoll.question_text)
        await callback.message.answer(
            f"✨ Вопрос {current} готов!\n\nНапиши следующий вопрос ({current + 1}/{count})."
        )
    else:
        await state.set_state(CreatePoll.choosing_threshold)
        await callback.message.answer(
            "✨ Сколько правильных ответов нужно набрать, чтобы тебе пришла заявка?",
            reply_markup=threshold_keyboard(count),
        )
    await callback.answer()


@dp.callback_query(CreatePoll.choosing_threshold, F.data.startswith("threshold:"))
async def choose_threshold(callback: CallbackQuery, state: FSMContext):
    required = int(callback.data.split(":")[1])
    data = await state.get_data()
    count = data["question_count"]
    if not 1 <= required <= count:
        await callback.answer("Неверное число", show_alert=True)
        return

    poll_id = save_poll(callback.from_user.id, data["questions"], required)
    await state.clear()
    link = await create_start_link(bot, f"poll_{poll_id}")
    await callback.message.answer(
        "🎉 <b>Твой опрос готов!</b>\n\n"
        f"Нужно правильных ответов: <b>{required}/{count}</b>\n\n"
        "Твоя персональная ссылка:\n"
        f"<code>{escape(link)}</code>\n\n"
        "Отправляй её людям, с которыми хочешь познакомиться ✨",
        disable_web_page_preview=True,
        reply_markup=main_menu(),
    )
    await callback.answer()


# -------------------- TAKE POLL --------------------

async def begin_poll(message: Message, poll_id: str):
    poll, questions = get_poll(poll_id)
    if not poll:
        await message.answer("К сожалению, этот опрос не найден или ссылка неверная.")
        return
    if message.from_user.id == poll["owner_id"]:
        await message.answer("Это твой собственный опрос ✨")
        return
    if has_attempt(poll_id, message.from_user.id):
        await message.answer("Ты уже проходил(а) этот опрос. Повторно отвечать нельзя ✨")
        return
    await send_question(message, poll_id, 0)


def answer_keyboard(poll_id: str, index: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="1️⃣", callback_data=f"answer:{poll_id}:{index}:1"),
        InlineKeyboardButton(text="2️⃣", callback_data=f"answer:{poll_id}:{index}:2"),
    ]])


async def send_question(message: Message, poll_id: str, index: int):
    poll, questions = get_poll(poll_id)
    if not poll or index >= len(questions):
        await message.answer("Опрос недоступен.")
        return
    q = questions[index]
    await message.answer(
        f"✨ <b>Вопрос {index + 1}/{len(questions)}</b>\n\n"
        f"{escape(q['question_text'])}\n\n"
        f"1. {escape(q['answer1'])}\n"
        f"2. {escape(q['answer2'])}",
        reply_markup=answer_keyboard(poll_id, index),
    )


@dp.callback_query(F.data.startswith("answer:"))
async def process_answer(callback: CallbackQuery, state: FSMContext):
    try:
        _, poll_id, index_text, choice_text = callback.data.split(":")
        index, choice = int(index_text), int(choice_text)
    except (ValueError, TypeError):
        await callback.answer("Не удалось обработать ответ.", show_alert=True)
        return

    poll, questions = get_poll(poll_id)
    if not poll or index >= len(questions) or choice not in (1, 2):
        await callback.answer("Этот вопрос больше недоступен.", show_alert=True)
        return
    if callback.from_user.id == poll["owner_id"]:
        await callback.answer("Это твой собственный опрос.", show_alert=True)
        return
    if has_attempt(poll_id, callback.from_user.id):
        await callback.answer("Ты уже проходил(а) этот опрос.", show_alert=True)
        return

    key = f"attempt_{poll_id}"
    data = await state.get_data()
    attempt = data.get(key)

    if attempt is None:
        if index != 0:
            await callback.answer("Начни опрос по его персональной ссылке.", show_alert=True)
            return
        attempt = {"next_index": 0, "score": 0}

    if index != attempt["next_index"]:
        await callback.answer("Сначала ответь на предыдущий вопрос.", show_alert=True)
        return

    q = questions[index]
    correct = bool(q["answer1_correct"] if choice == 1 else q["answer2_correct"])
    if correct:
        attempt["score"] += 1
    attempt["next_index"] += 1
    await state.update_data(**{key: attempt})

    await callback.answer("Ответ принят ✨")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    if index + 1 < len(questions):
        await send_question(callback.message, poll_id, index + 1)
        return

    score = attempt["score"]
    total = len(questions)
    passed = score >= poll["required_correct"]
    inserted = save_attempt(poll_id, callback.from_user, score, total, passed)
    await state.update_data(**{key: None})

    if not inserted:
        await callback.message.answer("Ты уже проходил(а) этот опрос ✨")
        return

    if passed:
        await callback.message.answer(
            f"✨ Ты прошёл(ла) опрос!\nПравильных ответов: <b>{score}/{total}</b>\n\n"
            "Твоя заявка отправлена создателю ✨"
        )
        await notify_owner(poll, callback.from_user, score, total)
    else:
        await callback.message.answer(
            f"Опрос завершён ✨\nТвой результат: <b>{score}/{total}</b>\n"
            f"Для заявки нужно было набрать {poll['required_correct']} правильных ответов."
        )


async def notify_owner(poll, user, score: int, total: int):
    if user.username:
        person = f"@{escape(user.username)}"
    else:
        person = f'<a href="tg://user?id={user.id}">{escape(user.full_name or "Пользователь")}</a>'
    text = (
        f"✨ С тобой хочет дружить {person}!\n\n"
        f"Он(а) ответил(а) на <b>{score}/{total}</b> вопросов правильно ✨"
    )
    try:
        await bot.send_message(poll["owner_id"], text)
    except Exception:
        logger.exception("Could not notify poll owner")


@dp.message()
async def fallback(message: Message, state: FSMContext):
    if await state.get_state():
        await message.answer("Пожалуйста, продолжай по шагам или напиши /cancel для отмены.")
    else:
        await message.answer("Напиши /start, чтобы открыть меню.", reply_markup=main_menu())


# -------------------- RENDER WEB SERVICE --------------------

async def health(request: web.Request):
    return web.json_response({"status": "ok", "service": "telegram-friend-poll-bot"})


async def on_startup(app: web.Application):
    init_db()
    await bot.set_webhook(
        url=WEBHOOK_URL,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    logger.info("Webhook set: %s", WEBHOOK_URL)


async def on_shutdown(app: web.Application):
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.session.close()


def create_app():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    )
    webhook_handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
