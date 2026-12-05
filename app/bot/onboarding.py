from dataclasses import dataclass
from functools import partial
from io import BytesIO
from pathlib import PurePath
from time import monotonic
from uuid import UUID

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from app.bot.interactions import Click, Interactions, StaleButton, keyboard
from app.bot.views import money
from app.contracts import Conflict, Forbidden, InvalidInput
from app.onboarding.models import BusinessDTO, SetupRequest, VerifiedMember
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


@dataclass
class _SetupWizard:
    deadline: float
    screen: int = 0
    step: str = "name"
    name: str = ""
    currency: str = ""
    preview_id: UUID | None = None
    preview: str = ""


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
    def __init__(self, service: OnboardingService, ui: Interactions) -> None:
        self._service = service
        self.ui = ui
        self._wizards: dict[tuple[int, int], _SetupWizard] = {}

    def _active(self, chat: int, owner: int) -> _SetupWizard | None:
        wizard = self._wizards.get((chat, owner))
        if wizard and wizard.deadline <= monotonic():
            del self._wizards[chat, owner]
            return None
        return wizard

    def _clear(self, chat: int, owner: int) -> None:
        self._wizards.pop((chat, owner), None)
        self.ui.clear_text(chat, owner)

    async def begin(self, message: Message, command: CommandObject, bot: Bot) -> None:
        if message.chat.type in GROUP_TYPES and not command.args:
            member = await _verified_member(bot, message, message.from_user)
            await self._service.require_setup_owner(member)
            self._clear(member.chat_id, member.actor_id)
            if len(self._wizards) >= 256:
                self._clear(*next(iter(self._wizards)))
            wizard = _SetupWizard(monotonic() + 1800)
            self._wizards[member.chat_id, member.actor_id] = wizard
            await self._render(message, member, wizard, "name")
            return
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
        self._clear(member.chat_id, member.actor_id)
        await message.answer(
            f"Бизнес: {draft.request.name}. Валюта: {draft.request.currency}. "
            f"Режим: {draft.request.payment_mode}. Отправьте прайс CSV или Markdown документом (до 1 МиБ)."
        )

    async def catalog(self, message: Message, bot: Bot) -> None:
        user, document = message.from_user, message.document
        if message.chat.type not in GROUP_TYPES or user is None or user.is_bot or document is None:
            return
        wizard = self._active(message.chat.id, user.id)
        if wizard is not None and wizard.step != "catalog":
            await message.answer("Вернитесь к шагу «Прайс», чтобы загрузить файл.")
            return
        if not await self._service.has_draft(message.chat.id, user.id):
            return
        member = await _verified_member(bot, message, user)
        draft = await self._service.pending(member)
        if draft is None:
            return

        suffix = PurePath(document.file_name or "").suffix.lower()
        if suffix not in (".csv", ".md", ".markdown"):
            await self._file_error(message, member, wizard, "Пришлите прайс с расширением .csv, .md или .markdown.")
            return
        if document.file_size is not None and document.file_size > _MAX_PRICE_BYTES:
            await self._file_error(message, member, wizard, "Размер прайса должен быть не больше 1 МиБ.")
            return
        with _PriceFile() as output:
            try:
                await bot.download(document, destination=output)
            except InvalidInput:
                await self._file_error(message, member, wizard, "Размер прайса должен быть не больше 1 МиБ.")
                return
            except TelegramAPIError:
                await self._file_error(message, member, wizard, "Не удалось скачать прайс из Telegram.")
                return
            preview = await self._service.prepare_catalog(
                member, draft, output.getvalue(), format="csv" if suffix == ".csv" else "markdown",
            )
        if preview.errors:
            errors = "\n".join(f"Строка {error.line}, {error.field}: {error.message}" for error in preview.errors[:5])
            await self._file_error(message, member, wizard, f"Исправьте прайс и отправьте его снова.\n{errors}")
            return

        rows = "\n".join(f"{row.sku[:80]} · {row.name[:120]} · {money(row.price)}" for row in preview.rows[:5])
        if wizard is not None:
            wizard.preview_id = preview.id
            wizard.preview = f"Найдено позиций: {len(preview.rows)}.\n{rows}"
            await self._render(message, member, wizard, "mode")
            return
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Сохранить бизнес и прайс", callback_data=f"s:{preview.id.hex}"),
        ]])
        await message.answer(f"Найдено позиций: {len(preview.rows)}.\n{rows}", reply_markup=markup)

    async def _file_error(
        self, message: Message, member: VerifiedMember, wizard: _SetupWizard | None, text: str,
    ) -> None:
        if wizard is None:
            await message.answer(text)
            return
        await self._render(message, member, wizard, "catalog", error=text)

    async def _render(
        self, message: Message, member: VerifiedMember, wizard: _SetupWizard, step: str, *, error: str = "",
    ) -> None:
        wizard.screen += 1
        wizard.step = step
        wizard.deadline = monotonic() + 1800
        screen = wizard.screen
        self.ui.clear_text(member.chat_id, member.actor_id)

        def action(label, target):
            return self.ui.button(
                label, member.chat_id, member.actor_id,
                partial(self._wizard_click, wizard=wizard, screen=screen, target=target),
            )

        rows = []
        if step == "name":
            text = "Шаг 1 из 4 · Название\nНапишите название бизнеса."
            rows = [[action("Отменить настройку", "cancel")]]
        elif step == "currency":
            text = f"Шаг 2 из 4 · Валюта\nБизнес «{wizard.name}». Выберите RUB или введите код валюты."
            rows = [[action("RUB", "RUB"), action("Назад", "name")]]
        elif step == "catalog":
            text = "Шаг 3 из 4 · Прайс\nОтправьте CSV или Markdown документом до 1 МиБ."
            rows = [[action("Назад", "currency")]]
            if error:
                rows.insert(0, [action("Загрузить другой файл", "catalog")])
        elif step == "mode":
            text = f"Шаг 4 из 4 · Платёжный режим\n{wizard.preview}\nВыберите режим оплаты."
            rows = [[action("Тестовый режим", "mock"), action("ЮKassa MCP", "mcp")],
                    [action("Назад", "catalog")]]
        else:
            draft = await self._service.pending(member)
            if draft is None or draft.id != wizard.preview_id:
                raise StaleButton("The setup draft has changed.")
            mode = "Тестовый режим" if draft.request.payment_mode == "mock" else "ЮKassa MCP"
            text = f"Проверьте настройки\n{wizard.name} · {wizard.currency} · {mode}\n{wizard.preview}"
            rows = [[action("Сохранить бизнес и прайс", "save"), action("Назад", "mode")]]
        if step in ("name", "currency"):
            self.ui.expect_text(
                member.chat_id, member.actor_id, partial(self._wizard_text, wizard=wizard, screen=screen),
            )
        await message.answer(f"{text}\n{error}" if error else text, reply_markup=keyboard(*rows))

    def _check_wizard(self, member: VerifiedMember, wizard: _SetupWizard, screen: int) -> None:
        if self._active(member.chat_id, member.actor_id) is not wizard or wizard.screen != screen:
            raise StaleButton("The setup screen has changed.")

    async def _wizard_text(self, message: Message, *, wizard: _SetupWizard, screen: int) -> None:
        member = await _verified_member(message.bot, message, message.from_user)
        self._check_wizard(member, wizard, screen)
        await self._service.require_setup_owner(member)
        if wizard.step == "name":
            name = (message.text or "").strip()
            if not 1 <= len(name) <= 120:
                await message.answer("Введите название длиной до 120 символов.")
                return
            wizard.name = name
            await self._render(message, member, wizard, "currency")
        else:
            await self._choose_currency(message, member, wizard, (message.text or "").strip().upper())

    async def _choose_currency(self, message: Message, member: VerifiedMember, wizard: _SetupWizard, currency: str) -> None:
        try:
            draft = await self._service.begin(member, SetupRequest(wizard.name, currency, "mock"))
        except InvalidInput:
            await message.answer("Укажите код валюты из трёх букв, например RUB.")
            return
        except Conflict:
            await message.answer("Укажите действующую валюту вашего бизнеса.")
            return
        wizard.currency = draft.request.currency
        wizard.preview_id = None
        wizard.preview = ""
        await self._render(message, member, wizard, "catalog")

    async def _wizard_click(self, click: Click, *, wizard: _SetupWizard, screen: int, target: str) -> None:
        member = await _verified_member(click.message.bot, click.message, click.user)
        self._check_wizard(member, wizard, screen)
        await self._service.require_setup_owner(member)
        if target == "RUB":
            await self._choose_currency(click.message, member, wizard, "RUB")
        elif target in ("mock", "mcp"):
            if wizard.preview_id is None:
                raise StaleButton("There is no catalog preview.")
            try:
                wizard.preview_id = await self._service.select_payment_mode(member, wizard.preview_id, target)
            except ProviderUnavailable:
                await self._render(click.message, member, wizard, "mode", error="Для MCP нужно настроить подключение на сервере.")
                return
            await self._render(click.message, member, wizard, "confirm")
        elif target == "save":
            if wizard.preview_id is None:
                raise StaleButton("There is no catalog preview.")
            business = await self._service.confirm(member, wizard.preview_id)
            self._clear(member.chat_id, member.actor_id)
            await self._saved(click.message, business)
        elif target == "cancel":
            self._clear(member.chat_id, member.actor_id)
            await click.message.answer("Настройка отменена. Для нового запуска используйте /setup.")
        else:
            await self._render(click.message, member, wizard, target)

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
        await self._saved(callback.message, business)

    async def _saved(self, message: Message, business: BusinessDTO) -> None:
        if business.payment_mode == "mock":
            instructions = "Участники могут выполнить /join. Добавьте позицию, подтвердите заказ в /order и откройте /pay в личке."
        else:
            instructions = (
                "Участники могут выполнить /join. Настройка MCP сохранена. "
                "Для выставления счёта нужен токен этого подключения в окружении бота."
            )
        await message.answer(f"Бизнес «{business.name}» и прайс сохранены. {instructions}")

    async def join(self, message: Message, bot: Bot) -> None:
        member = await _verified_member(bot, message, message.from_user)
        await self._service.join(member)
        await message.answer("Участие в заказах этой группы доступно.")
