from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from time import monotonic
from typing import TypeVar
from uuid import uuid4

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from app.contracts import Conflict, Forbidden, RequestKey


_LIFETIME = 30 * 60
_MAX_PENDING = 4096
PAGE_SIZE = 8
T = TypeVar("T")


class StaleButton(Conflict):
    """The screen must be opened again."""


@dataclass(frozen=True)
class Click:
    message: Message
    actor_id: int
    key: RequestKey
    user: User | None = None


Action = Callable[[Click], Awaitable[None]]
TextAction = Callable[[Message], Awaitable[None]]


class Interactions:
    """Short-lived navigation state. Services own orders and financial state."""

    def __init__(self) -> None:
        self._buttons: dict[str, tuple[float, int, int | None, Action, bool]] = {}
        self._text: dict[tuple[int, int], tuple[float, TextAction]] = {}

    def button(
        self, text: str, chat_id: int, owner: int | None, action: Action, *, once: bool = False,
    ) -> InlineKeyboardButton:
        token = f"u:{uuid4().hex}"
        if len(self._buttons) >= _MAX_PENDING:
            del self._buttons[next(iter(self._buttons))]
        self._buttons[token] = (monotonic() + _LIFETIME, chat_id, owner, action, once)
        return InlineKeyboardButton(text=text, callback_data=token)

    async def dispatch(self, callback: CallbackQuery) -> None:
        message = callback.message
        if not isinstance(message, Message) or callback.from_user.is_bot:
            raise Forbidden("The action requires its original chat and user.")
        stored = self._buttons.get(callback.data or "")
        if not stored or stored[0] <= monotonic():
            raise StaleButton("The button has expired.")
        _, chat_id, owner, action, once = stored
        if (
            message.chat.id != chat_id or (owner is not None and owner != callback.from_user.id)
            or (message.chat.type == ChatType.PRIVATE and message.chat.id != callback.from_user.id)
        ):
            raise Forbidden("This button belongs to another chat or user.")
        if once:
            del self._buttons[callback.data]
        await action(Click(message, callback.from_user.id, RequestKey(f"telegram-ui:{callback.data}"), callback.from_user))
        try:
            await callback.answer()
        except TelegramAPIError:
            # A slow provider can outlive Telegram's callback acknowledgement window.
            pass

    def expect_text(self, chat_id: int, owner: int, action: TextAction) -> None:
        key = (chat_id, owner)
        if key not in self._text and len(self._text) >= _MAX_PENDING:
            del self._text[next(iter(self._text))]
        self._text[key] = (monotonic() + _LIFETIME, action)

    def clear_text(self, chat_id: int, owner: int) -> None:
        self._text.pop((chat_id, owner), None)

    async def handle_text(self, message: Message) -> bool:
        if message.from_user is None or message.from_user.is_bot or message.sender_chat is not None:
            return False
        key = (message.chat.id, message.from_user.id)
        stored = self._text.get(key)
        if stored is None:
            return False
        if stored[0] <= monotonic():
            del self._text[key]
            return False
        await stored[1](message)
        return True


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def page_rows(
    rows: Sequence[T], page: int, render: Callable[[int, T], list[InlineKeyboardButton]],
    navigation: Callable[[int, str], InlineKeyboardButton],
) -> list[list[InlineKeyboardButton]]:
    start = page * PAGE_SIZE
    if page < 0 or start >= len(rows):
        raise StaleButton("The selected page is no longer available.")
    visible = [render(index, row) for index, row in enumerate(rows[start:start + PAGE_SIZE], start + 1)]
    controls = []
    if page:
        controls.append(navigation(page - 1, "Назад"))
    if start + PAGE_SIZE < len(rows):
        controls.append(navigation(page + 1, "Дальше"))
    return visible + ([controls] if controls else [])
