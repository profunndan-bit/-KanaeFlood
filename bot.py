import asyncio
import logging
import os
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Set the BOT_TOKEN environment variable before starting the bot.")

try:
    ADMIN_ID = int(os.environ["ADMIN_ID"])
except (KeyError, ValueError) as exc:
    raise RuntimeError("Set ADMIN_ID to the Telegram numeric ID of the administrator.") from exc

DATA_DIR = Path(os.getenv("DATA_DIR", "/data" if Path("/data").is_dir() else "."))
DATABASE_PATH = str(DATA_DIR / "applications.db")
MAX_ANSWER_LENGTH = 500
WEBSITE_URL = "https://nimble-kanae-flood-hub.base44.app"

router = Router()


class ApplicationForm(StatesGroup):
    name = State()
    reason = State()
    about = State()


async def init_database() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                display_name TEXT NOT NULL,
                applicant_name TEXT NOT NULL,
                reason TEXT NOT NULL,
                about TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                decided_at TEXT,
                decided_by INTEGER
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_applications_user_status "
            "ON applications (user_id, status)"
        )
        await db.commit()


async def has_pending_application(user_id: int) -> bool:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT 1 FROM applications WHERE user_id = ? AND status = 'pending' LIMIT 1",
            (user_id,),
        )
        return await cursor.fetchone() is not None


async def create_application(
    user_id: int,
    username: str | None,
    display_name: str,
    applicant_name: str,
    reason: str,
    about: str,
) -> int:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO applications
                (user_id, username, display_name, applicant_name, reason, about)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, username, display_name, applicant_name, reason, about),
        )
        await db.commit()
        return cursor.lastrowid


async def update_status(application_id: int, status: str, admin_id: int | None = None) -> int:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            """
            UPDATE applications
            SET status = ?, decided_at = CURRENT_TIMESTAMP, decided_by = ?
            WHERE id = ? AND status = 'pending'
            """,
            (status, admin_id, application_id),
        )
        await db.commit()
        return cursor.rowcount


async def get_latest_application(user_id: int) -> tuple[str, str] | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            """
            SELECT status, created_at FROM applications
            WHERE user_id = ? ORDER BY id DESC LIMIT 1
            """,
            (user_id,),
        )
        row = await cursor.fetchone()
        return (row[0], row[1]) if row else None


async def get_application_user(application_id: int) -> tuple[int, str] | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT user_id, status FROM applications WHERE id = ?",
            (application_id,),
        )
        row = await cursor.fetchone()
        return (row[0], row[1]) if row else None


def answer_text(message: Message) -> str | None:
    text = (message.text or "").strip()
    if not text:
        return "Пожалуйста, отправьте ответ текстом."
    if len(text) > MAX_ANSWER_LENGTH:
        return f"Ответ слишком длинный. Максимум — {MAX_ANSWER_LENGTH} символов."
    return None


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Это бот анкет KanaeFlood.\n\n"
        "/anketa — заполнить анкету\n"
        "/myanketa — узнать статус последней анкеты\n"
        "/cancel — отменить заполнение",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Перейти на сайт", url=WEBSITE_URL)]]
        ),
    )


@router.message(Command("anketa"))
async def begin_application(message: Message, state: FSMContext) -> None:
    if await has_pending_application(message.from_user.id):
        await state.clear()
        await message.answer("Ваша анкета уже отправлена и ожидает решения администратора.")
        return

    await state.clear()
    await state.set_state(ApplicationForm.name)
    await message.answer("Шаг 1 из 3. Как к вам обращаться? Напишите имя или никнейм.")


@router.message(Command("myanketa"))
async def my_application(message: Message) -> None:
    application = await get_latest_application(message.from_user.id)
    if application is None:
        await message.answer("У вас пока нет анкет. Начать заполнение: /anketa")
        return

    status, created_at = application
    status_text = {
        "pending": "ожидает решения администратора",
        "approved": "одобрена",
        "rejected": "отклонена",
        "delivery_failed": "не была доставлена администратору; отправьте новую через /anketa",
    }.get(status, "имеет неизвестный статус; свяжитесь с администратором")
    await message.answer(f"Статус последней анкеты: {status_text}.\nСоздана: {created_at} UTC.")


@router.message(Command("cancel"))
async def cancel_application(message: Message, state: FSMContext) -> None:
    if await state.get_state() is None:
        await message.answer("Сейчас нет активного заполнения анкеты.")
        return
    await state.clear()
    await message.answer("Заполнение отменено. Чтобы начать заново, отправьте /anketa.")


@router.message(ApplicationForm.name, F.text)
async def receive_name(message: Message, state: FSMContext) -> None:
    error = answer_text(message)
    if error:
        await message.answer(error)
        return
    await state.update_data(applicant_name=message.text.strip())
    await state.set_state(ApplicationForm.reason)
    await message.answer("Шаг 2 из 3. Почему вы хотите присоединиться к KanaeFlood?")


@router.message(ApplicationForm.reason, F.text)
async def receive_reason(message: Message, state: FSMContext) -> None:
    error = answer_text(message)
    if error:
        await message.answer(error)
        return
    await state.update_data(reason=message.text.strip())
    await state.set_state(ApplicationForm.about)
    await message.answer("Шаг 3 из 3. Расскажите немного о себе.")


@router.message(ApplicationForm.about, F.text)
async def receive_about(message: Message, state: FSMContext, bot: Bot) -> None:
    error = answer_text(message)
    if error:
        await message.answer(error)
        return

    await state.update_data(about=message.text.strip())
    data = await state.get_data()
    user = message.from_user
    application_id = await create_application(
        user_id=user.id,
        username=user.username,
        display_name=user.full_name,
        applicant_name=data["applicant_name"],
        reason=data["reason"],
        about=data["about"],
    )
    await state.clear()

    username_text = f"@{user.username}" if user.username else "не указан"
    admin_text = (
        f"Новая анкета #{application_id}\n"
        f"Пользователь: {user.full_name} (ID {user.id}, {username_text})\n"
        f"Имя/ник: {data['applicant_name']}\n"
        f"Почему KanaeFlood: {data['reason']}\n"
        f"О себе: {data['about']}"
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Одобрить", callback_data=f"application:approve:{application_id}"
                ),
                InlineKeyboardButton(
                    text="Отклонить", callback_data=f"application:reject:{application_id}"
                ),
            ]
        ]
    )

    try:
        await bot.send_message(ADMIN_ID, admin_text, reply_markup=keyboard)
    except TelegramAPIError:
        await update_status(application_id, "delivery_failed")
        logger.exception("Could not deliver application %s to admin", application_id)
        await message.answer(
            "Анкета заполнена, но не удалось отправить её администратору. "
            "Попробуйте позже через /anketa."
        )
        return

    await message.answer("Готово! Анкета отправлена администратору. Узнать статус: /myanketa")


@router.callback_query(F.data.startswith("application:"))
async def decide_application(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Это действие доступно только администратору.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 3 or parts[1] not in {"approve", "reject"}:
        await callback.answer("Некорректное действие.", show_alert=True)
        return
    try:
        application_id = int(parts[2])
    except ValueError:
        await callback.answer("Некорректный номер анкеты.", show_alert=True)
        return

    application = await get_application_user(application_id)
    if application is None:
        await callback.answer("Анкета не найдена.", show_alert=True)
        return
    user_id, current_status = application
    if current_status != "pending":
        await callback.answer("По этой анкете уже принято решение.", show_alert=True)
        return

    status = "approved" if parts[1] == "approve" else "rejected"
    changed = await update_status(application_id, status, ADMIN_ID)
    if not changed:
        await callback.answer("По этой анкете уже принято решение.", show_alert=True)
        return

    decision_text = "одобрена" if status == "approved" else "отклонена"
    notification_failed = False
    try:
        await bot.send_message(user_id, f"Решение по вашей анкете KanaeFlood: она {decision_text}.")
    except TelegramAPIError:
        logger.exception("Could not notify user %s about application %s", user_id, application_id)
        notification_failed = True

    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
    if notification_failed:
        await callback.answer(
            "Решение сохранено, но уведомление пользователю не доставлено.", show_alert=True
        )
    else:
        await callback.answer(f"Анкета {decision_text}.")


async def main() -> None:
    await init_database()
    bot = Bot(token=BOT_TOKEN)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    try:
        await dispatcher.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
