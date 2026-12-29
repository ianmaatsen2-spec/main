import asyncio
import json
import logging
import os
import re
import sqlite3
import time

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BufferedInputFile,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

from webapp import start_web

# Токен берётся из переменной окружения BOT_TOKEN, в коде его не храним
BOT_TOKEN = os.environ["BOT_TOKEN"]
# ID группы администрации (отрицательное число). Узнать: напишите /id в группе
ADMIN_CHAT_ID = -1005605159806

domain = os.getenv("WEBAPP_URL") or os.getenv("DOMAIN", "")
WEBAPP_URL = "https://" + domain.split("://")[-1].rstrip("/") if domain else ""

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ---------- База данных (SQLite) ----------
db = sqlite3.connect(os.path.join(os.getenv("DATA_DIR", "."), "users.db"))
db.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        nickname TEXT NOT NULL
    )
""")
db.execute("""
    CREATE TABLE IF NOT EXISTS group_replies (
        chat_id INTEGER NOT NULL,
        admin_msg_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        PRIMARY KEY (chat_id, admin_msg_id)
    )
""")
db.commit()


def get_nick(user_id: int) -> str | None:
    row = db.execute(
        "SELECT nickname FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row[0] if row else None


def save_nick(user_id: int, nickname: str):
    db.execute(
        "INSERT OR REPLACE INTO users (user_id, nickname) VALUES (?, ?)",
        (user_id, nickname),
    )
    db.commit()


# ---------- Состояния (FSM) для форм ----------
class Form(StatesGroup):
    auth = State()
    complaint = State()
    apply = State()
    suggest = State()


# ---------- Клавиатуры ----------
def main_menu_kb(user_id: int | None = None) -> InlineKeyboardMarkup:
    nick = get_nick(user_id) if user_id else None
    auth_text = f"👤 Ник: {nick} (сменить)" if nick else "🔐 Авторизоваться"

    def button(text, data, style=None):
        return [InlineKeyboardButton(text=text, callback_data=data, style=style)]

    return InlineKeyboardMarkup(
        inline_keyboard=[
            button("👥 Список заместителей", "deputies", "primary"),
            button("📜 Устав семьи", "rules", "primary"),
            button("⚠️ Подать жалобу", "complaint", "danger"),
            button("📝 Заявка на заместителя", "apply", "success"),
            button("💡 Предложить улучшение", "suggest", "success"),
            button(auth_text, "change_nick"),
        ] + ([[InlineKeyboardButton(text="📱 Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))]] if WEBAPP_URL else [])
    )


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_menu")]
        ]
    )


def rules_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👔 Для заместителей", callback_data="rules_deputies")],
            [InlineKeyboardButton(text="👤 Для обычных участников", callback_data="rules_members")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_menu")],
        ]
    )


def rules_back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад к уставу", callback_data="rules")]
        ]
    )


# ---------- Тексты разделов ----------
MENU_TEXT = "👋 Добро пожаловать в бот семьи!\nВыберите нужный раздел:"

DEPUTIES_TEXT = (
    "👥 <b>Действующий список заместителей:</b>\n\n"
    "1. Chapman_Gyatt — обычный заместитель\n"
    "2. Thomas_George — обычный заместитель\n"
    "3. Mause_Miki — обычный заместитель\n"
    "4. Corey_Laipsairex — тех. специалист\n"
    "5. Major_Feda — О/Г/З\n"
    "6. Maloy_Laipsairex — обычный заместитель\n"
    "7. Tommy_Timarti — обычный заместитель\n"
    "8. Smert_Vpotoke — обычный заместитель\n"
    "9. Nolik_Vgorode — обычный заместитель\n"
    "10. Bunny_Tvink — главный заместитель"
)

RULES_MENU_TEXT = "📜 <b>Устав семьи</b>\nВыберите нужный раздел:"

RULES_DEPUTIES_TEXT = (
    "👔 <b>Устав для заместителей:</b>\n\n"
    "1. Каждый заместитель обязан выполнять свою норму в день (принять 5 человек)\n"
    "2. Заместитель не имеет права игнорировать отсутствие брони/патронов на складе\n"
    "3. Заместитель обязан как можно быстрее выдать человеку ранг/доступ на складе, если он его купил\n"
    "4. Заместитель не имеет права оскорблять другого человека из семьи (или только в крайних случаях)\n"
    "5. Заместитель не имеет права выдавать ранг/доступ другому человеку просто так без разрешения главы/главного заместителя\n"
    "6. Заместитель не имеет права выдавать другому человеку из семьи доступ на деньги/материалы ни при каких обстоятельствах\n"
    "7. Заместитель обязан также посещать строи, когда их кто-нибудь начнет проводить\n"
    "8. Заместитель не имеет права игнорировать вопрос другого человека из семьи\n"
    "9. Заместитель не имеет права игнорировать просьбу добавить человека в беседу семьи (нужно отправить ЮЗ главного заместителя или О/Г/З)\n"
    "10. Заместитель обязан чинить и заправлять машины, даже если их бросил так не он (а заместитель имеет право отследить этого человека по логам и снять ему ранг)\n"
    "11. Заместитель не имеет права пользоваться своими полномочиями над обычными людьми из семьи для собственной выгоды"
)

RULES_MEMBERS_TEXT = (
    "👤 <b>Устав для обычных людей из семьи:</b>\n\n"
    "1. Состоящий не имеет права просить бесплатно ранги/доступ, если не заслужил\n"
    "2. Состоящий не имеет права просить доступы на деньги/материалы\n"
    "3. Состоящий не имеет права оскорблять других людей из семьи\n"
    "4. Состоящий не имеет права оставлять машины незаправленными/сломанными\n"
    "5. Состоящий не имеет права отлынивать от строёв\n"
    "6. Состоящий имеет полное право подать жалобу на заместителя/другого состоящего по веской причине\n"
    "7. Состоящий имеет полное право подать заявку на пост заместителя на дальнейшее рассмотрение\n"
    "8. Состоящий имеет право подать предложение по улучшению семьи\n"
    "9. Состоящий имеет право требовать премию за зафулленный склад, даже если его не просили (обязательно доказательства)"
)

COMPLAINT_PROMPT = (
    "⚠️ <b>Подача жалобы</b>\n\n"
    "Отправьте одним сообщением:\n"
    "1. Ник нарушителя (игрока/заместителя)\n"
    "2. Суть жалобы\n"
    "3. Доказательства (ссылка на скриншот/видео или само фото с подписью)"
)

APPLY_PROMPT = (
    "📝 <b>Заявка на пост заместителя</b>\n\n"
    "Отправьте одним сообщением:\n"
    "1. Ваш игровой уровень\n"
    "2. Ваш возраст и часовой пояс\n"
    "3. Почему хотите стать заместителем\n"
    "4. Средний онлайн в день"
)

SUGGEST_PROMPT = (
    "💡 <b>Предложение по улучшению семьи</b>\n\n"
    "Опишите вашу идею одним сообщением:"
)

NICK_PROMPT = "Введите ваш игровой <b>Nick_Name</b> (пример: <code>Ivan_Ivanov</code>):"


# ---------- Проверка авторизации ----------
async def open_protected_form(
    target: Message | CallbackQuery,
    state: FSMContext,
    next_state: State,
    prompt: str,
):
    nick = get_nick(target.from_user.id)

    if nick:
        await state.set_state(next_state)
        text = f"👤 Ваш ник: <b>{nick}</b>\n\n{prompt}"
    else:
        await state.set_state(Form.auth)
        await state.update_data(next_state=next_state.state, next_prompt=prompt)
        text = f"🔐 Для доступа к этому разделу сначала авторизуйтесь.\n{NICK_PROMPT}"

    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, parse_mode="HTML", reply_markup=back_kb())
        await target.answer()
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=back_kb())


# ---------- В группах бот реагирует только на /id и ответы админов ----------
@dp.message.outer_middleware()
async def group_guard(handler, message: Message, data):
    text = message.text or ""
    is_admin_reply = (
        message.chat.id == ADMIN_CHAT_ID
        and message.reply_to_message
        and not text.startswith("/")
    )
    if message.chat.type == "private" or is_admin_reply or text.startswith("/id"):
        return await handler(message, data)


@dp.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"ID этого чата: {message.chat.id}")


# ---------- Команды /start, /menu, /cancel ----------
@dp.message(CommandStart())
@dp.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(MENU_TEXT, reply_markup=main_menu_kb(message.from_user.id))


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_menu_kb(message.from_user.id))


# ---------- Ответы админа игрокам ----------
async def reply_target(message: Message):
    if message.chat.id != ADMIN_CHAT_ID or not message.reply_to_message:
        return False
    row = db.execute(
        "SELECT user_id FROM group_replies WHERE chat_id = ? AND admin_msg_id = ?",
        (message.chat.id, message.reply_to_message.message_id),
    ).fetchone()
    return {"target_id": row[0]} if row else False


@dp.message(reply_target, ~F.text.startswith("/"))
async def admin_reply(message: Message, target_id: int):
    try:
        await bot.send_message(target_id, "📩 Ответ администрации:")
        await message.copy_to(target_id)
    except Exception:
        logging.exception("Не удалось отправить ответ")
        await message.answer("❌ Не доставлено. Возможно, игрок заблокировал бота.")
        return
    await message.answer("✅ Ответ отправлен.")


# ---------- Авторизация и смена ника ----------
@dp.message(Command("nick"))
async def cmd_nick(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Form.auth)
    await message.answer(NICK_PROMPT, parse_mode="HTML", reply_markup=back_kb())


@dp.callback_query(F.data == "change_nick")
async def cb_change_nick(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(Form.auth)
    await callback.message.edit_text(NICK_PROMPT, parse_mode="HTML", reply_markup=back_kb())
    await callback.answer()


@dp.message(Form.auth, ~F.text.startswith("/"))
async def handle_auth(message: Message, state: FSMContext):
    nick = (message.text or "").strip()
    if not re.fullmatch(r"[A-Za-z]{2,20}_[A-Za-z]{2,20}", nick):
        await message.answer(
            "❌ Неверный формат. Введите ник в формате <code>Name_Surname</code> "
            "(латиницей и с нижним подчёркиванием):",
            parse_mode="HTML",
            reply_markup=back_kb(),
        )
        return

    save_nick(message.from_user.id, nick)
    data = await state.get_data()
    next_state_name = data.get("next_state")
    next_prompt = data.get("next_prompt")

    if next_state_name == Form.complaint.state:
        await state.set_state(Form.complaint)
    elif next_state_name == Form.apply.state:
        await state.set_state(Form.apply)
    else:
        await state.clear()
        await message.answer(
            f"✅ Вы авторизованы как <b>{nick}</b>!",
            parse_mode="HTML",
            reply_markup=main_menu_kb(message.from_user.id),
        )
        return

    await message.answer(
        f"✅ Вы авторизованы как <b>{nick}</b>!\n\n{next_prompt}",
        parse_mode="HTML",
        reply_markup=back_kb(),
    )


# ---------- Кнопка «Назад» ----------
@dp.callback_query(F.data == "back_to_menu")
async def cb_back(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        MENU_TEXT, reply_markup=main_menu_kb(callback.from_user.id)
    )
    await callback.answer()


# ---------- Информационные разделы ----------
async def show_section(
    callback: CallbackQuery,
    state: FSMContext,
    text: str,
    keyboard: InlineKeyboardMarkup,
):
    await state.clear()
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    await callback.answer()


@dp.message(Command("deputies"))
async def cmd_deputies(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(DEPUTIES_TEXT, parse_mode="HTML", reply_markup=back_kb())


@dp.callback_query(F.data == "deputies")
async def cb_deputies(callback: CallbackQuery, state: FSMContext):
    await show_section(callback, state, DEPUTIES_TEXT, back_kb())


@dp.message(Command("rules"))
async def cmd_rules(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(RULES_MENU_TEXT, parse_mode="HTML", reply_markup=rules_menu_kb())


@dp.callback_query(F.data == "rules")
async def cb_rules(callback: CallbackQuery, state: FSMContext):
    await show_section(callback, state, RULES_MENU_TEXT, rules_menu_kb())


@dp.callback_query(F.data == "rules_deputies")
async def cb_rules_deputies(callback: CallbackQuery, state: FSMContext):
    await show_section(callback, state, RULES_DEPUTIES_TEXT, rules_back_kb())


@dp.callback_query(F.data == "rules_members")
async def cb_rules_members(callback: CallbackQuery, state: FSMContext):
    await show_section(callback, state, RULES_MEMBERS_TEXT, rules_back_kb())


# ---------- Запуск форм (команды и кнопки) ----------
@dp.message(Command("complaint"))
async def cmd_complaint(message: Message, state: FSMContext):
    await open_protected_form(message, state, Form.complaint, COMPLAINT_PROMPT)


@dp.callback_query(F.data == "complaint")
async def cb_complaint(callback: CallbackQuery, state: FSMContext):
    await open_protected_form(callback, state, Form.complaint, COMPLAINT_PROMPT)


@dp.message(Command("apply"))
async def cmd_apply(message: Message, state: FSMContext):
    await open_protected_form(message, state, Form.apply, APPLY_PROMPT)


@dp.callback_query(F.data == "apply")
async def cb_apply(callback: CallbackQuery, state: FSMContext):
    await open_protected_form(callback, state, Form.apply, APPLY_PROMPT)


@dp.message(Command("suggest"))
async def cmd_suggest(message: Message, state: FSMContext):
    await state.set_state(Form.suggest)
    await message.answer(SUGGEST_PROMPT, parse_mode="HTML", reply_markup=back_kb())


@dp.callback_query(F.data == "suggest")
async def cb_suggest(callback: CallbackQuery, state: FSMContext):
    await state.set_state(Form.suggest)
    await callback.message.edit_text(SUGGEST_PROMPT, parse_mode="HTML", reply_markup=back_kb())
    await callback.answer()


# ---------- Приём и пересылка форм ----------
async def forward_form(message: Message, state: FSMContext, title: str):
    user = message.from_user
    username = f"@{user.username}" if user.username else "без username"
    nick = get_nick(user.id) or "не указан"
    header = (
        f"{title}\n"
        f"Игровой ник: {nick}\n"
        f"От: {user.full_name} ({username}, ID: {user.id})"
    )

    try:
        sent = await bot.send_message(ADMIN_CHAT_ID, header + "\n\n↩️ Ответьте на это сообщение")
        copied = await message.copy_to(ADMIN_CHAT_ID)  # копирует и текст, и фото/видео
        for msg_id in (sent.message_id, copied.message_id):
            db.execute(
                "INSERT OR REPLACE INTO group_replies VALUES (?, ?, ?)",
                (ADMIN_CHAT_ID, msg_id, user.id),
            )
        db.commit()
    except Exception:
        logging.exception("Не удалось переслать форму")
        await message.answer("Не получилось отправить, попробуйте позже.")
        return

    await state.clear()
    await message.answer(
        "Ваша заявка отправлена и будет скоро проверена. Ожидайте!",
        reply_markup=main_menu_kb(user.id),
    )


@dp.message(Form.complaint, ~F.text.startswith("/"))
async def handle_complaint(message: Message, state: FSMContext):
    await forward_form(message, state, "⚠️ Новая жалоба")


@dp.message(Form.apply, ~F.text.startswith("/"))
async def handle_apply(message: Message, state: FSMContext):
    await forward_form(message, state, "📝 Новая заявка на заместителя")


@dp.message(Form.suggest, ~F.text.startswith("/"))
async def handle_suggest(message: Message, state: FSMContext):
    await forward_form(message, state, "💡 Новое предложение по улучшению")


# ---------- Запуск ----------
async def main():
    await start_web(bot, db, save_nick, ADMIN_CHAT_ID)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
