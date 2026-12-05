from io import BytesIO
from pathlib import PurePath
from uuid import UUID

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from app.bot.views import money
from app.contracts import Forbidden, InvalidInput
from app.onboarding.models import SetupRequest, VerifiedMember
from app.onboarding.service import OnboardingService
from app.payments.base import ProviderUnavailable


GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
_ADMINS = {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}
_MAX_PRICE_BYTES = 1024 * 1024
_USAGE = "В группе: /setup Название бизнеса | RUB | mock. Затем отправьте прайс CSV или Markdown."


class TelegramPermissionsUnavailable(Exception):
    """The bot could not verify current group permissions."""


class _PriceFile(BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > _MAX_PRICE_BYTES:
            raise InvalidInput("The price file exceeds 1 MiB.")
        return super().write(data)


async def _verified_member(bot: Bot, message: Message, user: User | None) -> VerifiedMember:
    if message.chat.type not in GROUP_TYPES or user is None or user.is_bot or message.sender_chat is not None:
        raise Forbidden("Use this action as yourself in the target group.")
    try:
        membership = await bot.get_chat_member(message.chat.id, user.id)
    except TelegramAPIError:
        raise TelegramPermissionsUnavailable from None
    if membership.user.id != user.id:
        raise Forbidden("The Telegram membership did not match the caller.")
    restricted_member = membership.status == ChatMemberStatus.RESTRICTED and getattr(membership, "is_member", False)
    if membership.status not in _ADMINS | {ChatMemberStatus.MEMBER} and not restricted_member:
        raise Forbidden("The actor is not a member of this group.")
    return VerifiedMember(message.chat.id, user.id, user.full_name, membership.status in _ADMINS)


class SetupHandlers:
    def __init__(self, service: OnboardingService) -> None:
        self._service = service

    async def begin(self, message: Message, command: CommandObject, bot: Bot) -> None:
        parts = [part.strip() for part in (command.args or "").split("|")]
        if message.chat.type not in GROUP_TYPES or len(parts) != 3 or parts[2].lower() not in ("mock", "mcp"):
            await message.answer(_USAGE)
            return
        member = await _verified_member(bot, message, message.from_user)
        if not member.administrator:
            raise Forbidden("Setup requires a current Telegram administrator.")
        mode = "mcp" if parts[2].lower() == "mcp" else "mock"
        try:
            draft = await self._service.begin(member, SetupRequest(parts[0], parts[1], mode))
        except ProviderUnavailable:
            await message.answer("Для MCP нужен псевдоним подключения в настройках сервера.")
            return
        await message.answer(
            f"Бизнес: {draft.request.name}. Валюта: {draft.request.currency}. "
            f"Режим: {draft.request.payment_mode}. Отправьте прайс CSV или Markdown документом (до 1 МиБ)."
        )

    async def catalog(self, message: Message, bot: Bot) -> None:
        user, document = message.from_user, message.document
        if message.chat.type not in GROUP_TYPES or user is None or user.is_bot or document is None:
            return
        if not await self._service.has_draft(message.chat.id, user.id):
            return
        member = await _verified_member(bot, message, user)
        draft = await self._service.pending(member)
        if draft is None:
            return

        suffix = PurePath(document.file_name or "").suffix.lower()
        if suffix not in (".csv", ".md", ".markdown"):
            await message.answer("Пришлите прайс с расширением .csv, .md или .markdown.")
            return
        if document.file_size is not None and document.file_size > _MAX_PRICE_BYTES:
            await message.answer("Размер прайса должен быть не больше 1 МиБ.")
            return
        with _PriceFile() as output:
            try:
                await bot.download(document, destination=output)
            except InvalidInput:
                await message.answer("Размер прайса должен быть не больше 1 МиБ.")
                return
            except TelegramAPIError:
                await message.answer("Не удалось скачать прайс из Telegram. Отправьте документ ещё раз.")
                return
            preview = await self._service.prepare_catalog(
                member, draft, output.getvalue(), format="csv" if suffix == ".csv" else "markdown",
            )
        if preview.errors:
            errors = "\n".join(f"Строка {error.line}, {error.field}: {error.message}" for error in preview.errors[:5])
            await message.answer(f"Исправьте прайс и отправьте его снова.\n{errors}")
            return

        rows = "\n".join(f"{row.sku[:80]} · {row.name[:120]} · {money(row.price)}" for row in preview.rows[:5])
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Сохранить бизнес и прайс", callback_data=f"s:{preview.id.hex}"),
        ]])
        await message.answer(f"Найдено позиций: {len(preview.rows)}.\n{rows}", reply_markup=keyboard)

    async def confirm(self, callback: CallbackQuery, bot: Bot) -> None:
        if not isinstance(callback.message, Message):
            raise Forbidden("Setup must be confirmed in the target group.")
        try:
            preview_id = UUID(hex=callback.data.removeprefix("s:"))
        except ValueError as error:
            raise InvalidInput("Invalid setup preview.") from error
        member = await _verified_member(bot, callback.message, callback.from_user)
        business = await self._service.confirm(member, preview_id)
        await callback.answer()
        if business.payment_mode == "mock":
            instructions = "Участники могут выполнить /join. Добавьте позицию, подтвердите заказ в /order и откройте /pay в личке."
        else:
            instructions = (
                "Участники могут выполнить /join. Настройка MCP сохранена. "
                "Для выставления счёта нужен токен этого подключения в окружении бота."
            )
        await callback.message.answer(f"Бизнес «{business.name}» и прайс сохранены. {instructions}")

    async def join(self, message: Message, bot: Bot) -> None:
        member = await _verified_member(bot, message, message.from_user)
        await self._service.join(member)
        await message.answer("Участие в заказах этой группы доступно.")
