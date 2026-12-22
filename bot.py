import asyncio
import csv
import html
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)


ADMIN_ID = 8890211539
BOT_TOKEN = os.getenv("BOT_TOKEN", "9150193921:AAENqRK9tYIeKWJhgCysPJh0zj3TD7A3xrQ").strip()
CSV_PATH = Path(__file__).resolve().parent / "BD.csv"
CSV_DELIMITER = "|"

CSV_FIELDS = [
    "id",
    "user_id",
    "telegram_username",
    "phone",
    "nickname",
    "profile",
    "country",
    "timezone",
    "age",
    "status",
    "admin_message_id",
    "created_at",
]

_csv_lock = Lock()

if not BOT_TOKEN:
    raise RuntimeError(
        "Не задан BOT_TOKEN. Укажи токен в переменной окружения BOT_TOKEN."
    )


class ApplicationForm(StatesGroup):
    waiting_contact = State()
    waiting_form = State()


class AdminReply(StatesGroup):
    waiting_text = State()


router = Router()


def _ensure_csv() -> None:
    """Создаёт BD.csv с заголовками, если файла ещё нет."""
    if CSV_PATH.exists():
        return

    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=CSV_FIELDS,
            delimiter=CSV_DELIMITER,
            lineterminator="\n",
        )
        writer.writeheader()


def _read_applications() -> list[dict[str, str]]:
    _ensure_csv()
    with CSV_PATH.open("r", newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file, delimiter=CSV_DELIMITER)
        return list(reader)


def _write_applications(rows: list[dict[str, str]]) -> None:
    """Перезаписывает CSV атомарно, чтобы не оставить файл частично записанным."""
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline="",
            encoding="utf-8-sig",
            dir=CSV_PATH.parent,
            prefix=".BD_",
            suffix=".tmp",
            delete=False,
        ) as file:
            temp_path = Path(file.name)
            writer = csv.DictWriter(
                file,
                fieldnames=CSV_FIELDS,
                delimiter=CSV_DELIMITER,
                lineterminator="\n",
                extrasaction="ignore",
            )
            writer.writeheader()
            writer.writerows(rows)

        temp_path.replace(CSV_PATH)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)


def add_application(user_id: int, username: str | None, data: dict) -> int:
    with _csv_lock:
        rows = _read_applications()
        application_id = max((int(row.get("id") or 0) for row in rows), default=0) + 1

        row = {
            "id": str(application_id),
            "user_id": str(user_id),
            "telegram_username": username or "",
            "phone": data["phone"],
            "nickname": data["nickname"],
            "profile": data["profile"],
            "country": data["country"],
            "timezone": data["timezone"],
            "age": data["age"],
            "status": "pending",
            "admin_message_id": "",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        rows.append(row)
        _write_applications(rows)
        return application_id


def get_application(application_id: int) -> dict[str, str] | None:
    with _csv_lock:
        for row in _read_applications():
            if row.get("id") == str(application_id):
                return row
    return None


def update_application(application_id: int, **fields) -> None:
    allowed_fields = {"status", "admin_message_id"}
    if not fields or not set(fields).issubset(allowed_fields):
        raise ValueError("Недопустимые поля для обновления заявки")

    with _csv_lock:
        rows = _read_applications()
        for row in rows:
            if row.get("id") == str(application_id):
                row.update({key: str(value) for key, value in fields.items()})
                _write_applications(rows)
                return
        raise LookupError(f"Заявка #{application_id} не найдена")


def application_keyboard(application_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Принять", callback_data=f"approve:{application_id}"
                ),
                InlineKeyboardButton(
                    text="Отклонить", callback_data=f"reject:{application_id}"
                ),
            ]
        ]
    )


def is_valid_roblox_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return False

    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and (host == "roblox.com" or host.endswith(".roblox.com"))
        and bool(parsed.path)
    )


def contact_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Подтвердить номер", request_contact=True)]
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private":
        return

    if message.from_user.id == ADMIN_ID:
        await message.answer("Бот запущен. Заявки будут приходить сюда.")
        return

    await state.clear()
    await state.set_state(ApplicationForm.waiting_contact)
    await message.answer(
        "Верификация\nДля продолжения подтвердите номер телефона кнопкой ниже. ",
        reply_markup=contact_keyboard(),
    )


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext, bot: Bot) -> None:
    current_state = await state.get_state()
    state_data = await state.get_data()

    if (
        message.from_user.id == ADMIN_ID
        and current_state == AdminReply.waiting_text.state
    ):
        application_id = state_data.get("application_id")
        application = get_application(application_id) if application_id else None

        if application and application["status"] == "awaiting_reply":
            update_application(application_id, status="pending")
            if application.get("admin_message_id"):
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=ADMIN_ID,
                        message_id=int(application["admin_message_id"]),
                        reply_markup=application_keyboard(int(application_id)),
                    )
                except TelegramAPIError:
                    pass

        await state.clear()
        await message.answer("Отправка отменена. Заявка снова ожидает решения.")
        return

    await state.clear()
    await message.answer("Заявка отменена.", reply_markup=ReplyKeyboardRemove())


@router.message(ApplicationForm.waiting_contact, F.contact)
async def receive_contact(message: Message, state: FSMContext) -> None:
    contact = message.contact
    if not contact or contact.user_id != message.from_user.id:
        await message.answer("Подтверди собственный номер кнопкой ниже.", reply_markup=contact_keyboard())
        return

    await state.update_data(phone=contact.phone_number)
    await state.set_state(ApplicationForm.waiting_form)
    await message.answer(
        "Заполни анкету одним сообщением. Каждый ответ укажи с новой строки:\n\n"
        "1. Никнейм в Roblox\n"
        "2. Ссылка на профиль Roblox\n"
        "3. Страна\n"
        "4. Часовой пояс\n"
        "5. Возрастной диапазон (14-16, 16-17 или 18+)",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(ApplicationForm.waiting_contact)
async def contact_required(message: Message) -> None:
    await message.answer(
        "Для верификации подтверди номер кнопкой ниже.",
        reply_markup=contact_keyboard(),
    )


@router.message(ApplicationForm.waiting_form, F.text)
async def receive_form(message: Message, state: FSMContext, bot: Bot) -> None:
    lines = [
        re.sub(r"^\s*[1-5][.)]\s*", "", line.strip()).strip()
        for line in message.text.splitlines()
        if line.strip()
    ]
    if len(lines) != 5:
        await message.answer(
            "Нужно указать 5 ответов, каждый с новой строки.\n\n"
            "1. Никнейм в Roblox\n"
            "2. Ссылка на профиль Roblox\n"
            "3. Страна\n"
            "4. Часовой пояс\n"
            "5. Возрастной диапазон (14-16, 16-17 или 18+)"
        )
        return

    nickname, profile, country, timezone_value, age = lines

    if len(nickname) > 64:
        await message.answer("Никнейм должен быть не длиннее 64 символов. Отправь анкету заново.")
        return
    if len(profile) > 300 or not is_valid_roblox_url(profile):
        await message.answer("Укажи полную ссылку профиля с roblox.com. Отправь анкету заново.")
        return
    if len(country) > 80:
        await message.answer("Название страны должно быть не длиннее 80 символов. Отправь анкету заново.")
        return
    if len(timezone_value) > 80:
        await message.answer("Часовой пояс должен быть не длиннее 80 символов. Отправь анкету заново.")
        return
    if age not in {"14-16", "16-17", "18+"}:
        await message.answer("Возраст укажи одним из вариантов: 14-16, 16-17 или 18+.")
        return

    await state.update_data(
        nickname=nickname,
        profile=profile,
        country=country,
        timezone=timezone_value,
        age=age,
    )
    data = await state.get_data()
    user = message.from_user
    application_id = add_application(
        user_id=user.id,
        username=user.username,
        data=data,
    )

    username_text = f"@{html.escape(user.username)}" if user.username else "не указан"
    admin_text = (
        f"<b>Новая заявка #{application_id}</b>\n\n"
        f"<b>Telegram:</b> {username_text}\n"
        f"<b>ID:</b> <code>{user.id}</code>\n"
        f"<b>Телефон:</b> {html.escape(data['phone'])}\n\n"
        f"<b>Roblox:</b> {html.escape(data['nickname'])}\n"
        f"<b>Профиль:</b> <a href=\"{html.escape(data['profile'], quote=True)}\">ссылка</a>\n"
        f"<b>Страна:</b> {html.escape(data['country'])}\n"
        f"<b>Часовой пояс:</b> {html.escape(data['timezone'])}\n"
        f"<b>Возраст:</b> {html.escape(data['age'])}"
    )

    try:
        admin_message = await bot.send_message(
            chat_id=ADMIN_ID,
            text=admin_text,
            parse_mode="HTML",
            reply_markup=application_keyboard(application_id),
        )
    except TelegramAPIError:
        update_application(application_id, status="delivery_error")
        await message.answer("Не удалось отправить заявку администратору. Попробуй позже.")
        await state.clear()
        return

    update_application(
        application_id,
        admin_message_id=admin_message.message_id,
    )
    await state.clear()
    await message.answer("Заявка отправлена.")


@router.message(ApplicationForm.waiting_form)
async def form_text_required(message: Message) -> None:
    await message.answer("Отправь все 5 ответов одним текстовым сообщением, каждый с новой строки.")


@router.callback_query(F.data.startswith("approve:"))
async def approve_application(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно.", show_alert=True)
        return

    if await state.get_state() == AdminReply.waiting_text.state:
        await callback.answer(
            "Сначала заверши текущую заявку или отправь /cancel.",
            show_alert=True,
        )
        return

    try:
        application_id = int(callback.data.split(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Некорректная заявка.", show_alert=True)
        return

    application = get_application(application_id)
    if not application or application["status"] != "pending":
        await callback.answer("Заявка уже обработана.", show_alert=True)
        return

    update_application(application_id, status="awaiting_reply")
    await state.set_state(AdminReply.waiting_text)
    await state.update_data(application_id=application_id)

    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            f"Заявка #{application_id} выбрана. Напиши сообщение для пользователя.\n"
            "Для отмены отправь /cancel."
        )

    await callback.answer("Ожидаю текст.")


@router.callback_query(F.data.startswith("reject:"))
async def reject_application(callback: CallbackQuery) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно.", show_alert=True)
        return

    try:
        application_id = int(callback.data.split(":", 1)[1])
    except (ValueError, AttributeError):
        await callback.answer("Некорректная заявка.", show_alert=True)
        return

    application = get_application(application_id)
    if not application or application["status"] != "pending":
        await callback.answer("Заявка уже обработана.", show_alert=True)
        return

    update_application(application_id, status="rejected")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Заявка отклонена.")


@router.message(AdminReply.waiting_text, F.from_user.id == ADMIN_ID, F.text)
async def send_admin_reply(message: Message, state: FSMContext, bot: Bot) -> None:
    reply_text = message.text.strip()
    if not reply_text:
        await message.answer("Сообщение пустое. Напиши текст для пользователя.")
        return

    data = await state.get_data()
    application_id = data.get("application_id")
    application = get_application(application_id) if application_id else None

    if not application or application["status"] != "awaiting_reply":
        await state.clear()
        await message.answer("Заявка не найдена или уже обработана.")
        return

    try:
        await bot.send_message(
            chat_id=int(application["user_id"]),
            text=reply_text,
        )
    except TelegramForbiddenError:
        await message.answer(
            "Не удалось отправить сообщение: пользователь заблокировал бота. "
            "Заявка осталась в ожидании."
        )
        return
    except TelegramAPIError:
        await message.answer(
            "Не удалось отправить сообщение. Попробуй ещё раз. Заявка осталась в ожидании."
        )
        return

    update_application(application_id, status="approved")
    await state.clear()
    await message.answer("Сообщение отправлено пользователю.")


@router.message(AdminReply.waiting_text, F.from_user.id == ADMIN_ID)
async def admin_text_required(message: Message) -> None:
    await message.answer("Отправь обычное текстовое сообщение или /cancel.")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    _ensure_csv()

    bot = Bot(token=BOT_TOKEN)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dispatcher.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
