from collections.abc import Mapping
from uuid import UUID

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, LinkPreviewOptions, Message, Update

from app.ai.agent import IntentExtractor
from app.ai.provider import IntentProviderUnavailable
from app.ai.resolver import OrderIntentResolver, ProposedEdit
from app.ai.schemas import Clarify
from app.bot.corrections import CorrectionHandlers
from app.bot.onboarding import SetupHandlers, TelegramPermissionsUnavailable
from app.bot.views import my_share, order_button, order_summary, payment_view
from app.catalog.service import CatalogService
from app.contracts import Conflict, Forbidden, InvalidInput, InvalidTransition, NotFound, RequestKey, TenantContext
from app.db.models import OrderDTO, OrderStatus, Role
from app.db.repository import Repository
from app.onboarding.service import OnboardingService
from app.orders.commands import RemoveParticipant
from app.orders.service import OrderService
from app.payments.base import OutcomeUnknown, PaymentDTO, PaymentStatus, ProviderUnavailable
from app.payments.connections import PaymentConnections
from app.payments.mock import MockPaymentProvider
from app.payments.refunds import RefundService
from app.payments.reminders import ReminderService
from app.payments.service import PaymentService


_GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}
_ITEMS_PER_PAGE = 10
_HELP = (
    "В группе напишите «добавь 2 Латте», «измени Латте на 3» или «убери Латте».\n"
    "/order — заказ и подтверждение, /status — состояние заказа, /cancel — отмена.\n"
    "/items — номера ваших строк для изменения или удаления.\n"
    "/confirm — подтверждение с оплатой за другого участника для менеджера.\n"
    "/setup — настройка бизнеса администратором, /join — участие в заказах группы.\n"
    "/remind — напоминания, /refund — запрос возврата в личном чате.\n"
    "В личном чате: /my — ваша доля, /pay — счёт. "
    "Если доступно несколько групп, укажите её ID после команды."
)


class GroupSelectionRequired(InvalidInput):
    """The member has multiple linked groups."""


_ERRORS = {
    Forbidden: "У вас нет прав на это действие.",
    NotFound: "Заказ или подключённая группа не найдены.",
    Conflict: "Данные изменились. Откройте свежий /order и повторите действие.",
    InvalidInput: "Проверьте параметры команды.",
    InvalidTransition: "Действие недоступно в текущем состоянии заказа.",
    IntentProviderUnavailable: "Распознавание временно недоступно. Попробуйте позже.",
    OutcomeUnknown: "Статус счёта уточняется. Откройте /pay позже.",
    ProviderUnavailable: "Платёжное подключение сейчас недоступно.",
    TelegramPermissionsUnavailable: "Не удалось проверить права в Telegram. Проверьте права бота в группе.",
    GroupSelectionRequired: "Укажите ID группы после команды, например /pay -1001234567890.",
}


class TelegramBot:
    def __init__(
        self, repository: Repository, extractor: IntentExtractor, connections: PaymentConnections,
    ) -> None:
        self.repository = repository
        self.extractor = extractor
        self.orders = OrderService(repository)
        self.resolver = OrderIntentResolver(CatalogService(repository), self.orders)
        self.payments = PaymentService(repository, connections)

    async def context(self, message: Message, actor_id: int, selected: int | None = None) -> TenantContext:
        if message.chat.type in _GROUPS:
            return await self.repository.resolve_telegram_context(actor_id, message.chat.id)
        if message.chat.type != ChatType.PRIVATE:
            raise NotFound("Unsupported Telegram chat.")
        try:
            return await self.repository.resolve_telegram_context(actor_id, selected)
        except Conflict as error:
            raise GroupSelectionRequired from error

    async def role(self, context: TenantContext) -> Role | None:
        async with self.repository.transaction(context.business_id, write=False) as transaction:
            return await transaction.get_role(context.actor_id)

    async def send_summary(self, message: Message, ctx: TenantContext, order: OrderDTO, *, actions: bool) -> None:
        keyboard = None
        if actions and message.chat.type in _GROUPS and await self.role(ctx) in (Role.OWNER, Role.MANAGER):
            if order.status == OrderStatus.COLLECTING and order.items:
                keyboard = order_button(order, "r")
            elif order.status == OrderStatus.AWAITING_CONFIRMATION:
                keyboard = order_button(order, "c")
        await message.answer(order_summary(order), reply_markup=keyboard)

    async def send_payment(self, message: Message, context: TenantContext, payment: PaymentDTO) -> None:
        text, keyboard = payment_view(payment, context.chat_id)
        await message.answer(
            text, reply_markup=keyboard, link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    @staticmethod
    def actor(message: Message) -> int:
        if message.from_user is None or message.from_user.is_bot or message.sender_chat is not None:
            raise Forbidden("The Telegram message has no eligible actor.")
        return message.from_user.id

    @staticmethod
    def selected_group(command: CommandObject) -> int | None:
        if not command.args:
            return None
        try:
            value = int(command.args)
        except ValueError as error:
            raise InvalidInput("Invalid group ID.") from error
        if not -(2**63) <= value < 0:
            raise InvalidInput("Invalid group ID.")
        return value

    async def help(self, message: Message) -> None:
        actor_id = self.actor(message)
        personal = f"\nВаш ID для назначения плательщика: {actor_id}." if message.chat.type == ChatType.PRIVATE else ""
        await message.answer(_HELP + personal)

    async def summary(self, message: Message, command: CommandObject) -> None:
        if message.chat.type not in _GROUPS:
            await message.answer("Откройте /order или /status в группе заказа. В личном чате используйте /my или /pay.")
            return
        ctx = await self.context(message, self.actor(message))
        order = await self.orders.get_current_or_latest(ctx)
        if order is None:
            await message.answer("Заказов пока нет. Добавьте первую позицию сообщением в группе.")
            return
        await self.send_summary(message, ctx, order, actions=command.command == "order")

    async def my(self, message: Message, command: CommandObject) -> None:
        if message.chat.type != ChatType.PRIVATE:
            await message.answer("Откройте /my в личном чате с ботом.")
            return
        ctx = await self.context(message, self.actor(message), self.selected_group(command))
        order = await self.orders.get_current_or_latest(ctx)
        await message.answer(my_share(order, ctx.actor_id) if order else "Заказов пока нет.")

    async def items(self, message: Message, command: CommandObject) -> None:
        if message.chat.type not in _GROUPS:
            await message.answer("Откройте /items в группе заказа.")
            return
        try:
            page = int(command.args or "1")
        except ValueError:
            raise InvalidInput("Invalid page number.") from None
        ctx = await self.context(message, self.actor(message))
        order = await self.orders.get_active(ctx)
        lines = [line for line in order.items if line.beneficiary_id == ctx.actor_id] if order else []
        if not lines:
            await message.answer("В активном заказе у вас нет позиций.")
            return
        pages = (len(lines) + _ITEMS_PER_PAGE - 1) // _ITEMS_PER_PAGE
        if not 1 <= page <= pages:
            await message.answer(f"Укажите страницу от 1 до {pages}.")
            return
        start = (page - 1) * _ITEMS_PER_PAGE
        rows = "\n".join(
            f"#{line.id} · {line.name_snapshot[:120]} × {line.quantity}"
            for line in lines[start:start + _ITEMS_PER_PAGE]
        )
        suffix = f"\nСледующая страница: /items {page + 1}" if page < pages else ""
        await message.answer(f"Ваши позиции · {page}/{pages}\n{rows}{suffix}")

    async def confirm_with_payers(self, message: Message, command: CommandObject, request_prefix: str) -> None:
        if message.chat.type not in _GROUPS:
            raise Forbidden("Order confirmation requires its group.")
        ctx = await self.context(message, self.actor(message))
        if await self.role(ctx) not in (Role.OWNER, Role.MANAGER):
            raise Forbidden("Order confirmation requires a manager.")
        if not command.args:
            order = await self.orders.get_active(ctx)
            if order is None or order.status != OrderStatus.AWAITING_CONFIRMATION:
                await message.answer("Сначала отправьте заказ на подтверждение через /order.")
                return
            await message.answer(
                f"/confirm {order.id} {order.version} ID_участника:ID_плательщика\n"
                "Укажите одну или несколько пар через пробел. Свой ID участники видят в личном /start."
            )
            return

        try:
            raw_id, raw_version, *pairs = command.args.split()
            order_id = UUID(raw_id)
            version = int(raw_version)
            assignments = [tuple(map(int, pair.split(":"))) for pair in pairs]
            payers = dict(assignments)
        except ValueError as error:
            raise InvalidInput("Provide the order ID, version and beneficiary:payer pairs.") from error
        if not payers or len(payers) != len(pairs) or any(
            not 0 < user_id < 2**63 for assignment in assignments for user_id in assignment
        ):
            raise InvalidInput("Use distinct beneficiaries and valid Telegram user IDs.")
        order = await self.orders.confirm(
            ctx, order_id, expected_version=version, key=RequestKey(request_prefix + ":confirm"),
            payer_by_beneficiary=payers,
        )
        await self.send_summary(message, ctx, order, actions=False)

    async def pay(self, message: Message, command: CommandObject, request_prefix: str) -> None:
        if message.chat.type != ChatType.PRIVATE:
            await message.answer("Откройте /pay в личном чате с ботом. ID этой группы: " + str(message.chat.id))
            return
        ctx = await self.context(message, self.actor(message), self.selected_group(command))
        order = await self.orders.get_current_or_latest(ctx)
        if order is None or order.status not in (OrderStatus.CONFIRMED, OrderStatus.PARTIALLY_PAID, OrderStatus.PAID):
            await message.answer("Счёт появится после подтверждения заказа.")
            return
        allocations = await self.orders.allocations(ctx, order.id)
        selected = tuple(allocation.id for allocation in allocations if allocation.payer_id == ctx.actor_id)
        if not selected or not any(a.amount.amount_minor for a in allocations if a.id in selected):
            await message.answer("У вас нет назначенных долей к оплате.")
            return
        payment = await self.payments.issue_invoice(
            ctx, order.id, selected, expected_version=order.version, key=RequestKey(request_prefix + ":pay"),
        )
        if payment.status == PaymentStatus.CREATING:
            payment = await self.payments.refresh_payment(ctx, payment.id)
        elif payment.mode == "mcp" and payment.status == PaymentStatus.PENDING:
            try:
                payment = await self.payments.refresh_payment(ctx, payment.id)
            except (OutcomeUnknown, ProviderUnavailable):
                await message.answer("Хранится последний известный статус. Проверьте /pay позже.")
        await self.send_payment(message, ctx, payment)

    async def cancel(self, message: Message, request_prefix: str) -> None:
        if message.chat.type not in _GROUPS:
            await message.answer("Откройте /cancel в группе заказа.")
            return
        ctx = await self.context(message, self.actor(message))
        order = await self.orders.get_active(ctx)
        if order is None:
            await message.answer("Активного заказа нет.")
            return
        if await self.role(ctx) in (Role.OWNER, Role.MANAGER):
            await message.answer("Отменить весь заказ?", reply_markup=order_button(order, "x"))
        elif order.status == OrderStatus.CONFIRMED or order.status == OrderStatus.PARTIALLY_PAID:
            await message.answer("Заказ подтверждён. Для отмены доли обратитесь к менеджеру.")
        else:
            revised = await self.orders.edit(
                ctx, order.id, RemoveParticipant(ctx.actor_id),
                expected_version=order.version, key=RequestKey(request_prefix + ":cancel-share"),
            )
            await self.send_summary(message, ctx, revised, actions=True)

    async def text(self, message: Message, request_prefix: str) -> None:
        if message.chat.type not in _GROUPS:
            return
        try:
            ctx = await self.context(message, self.actor(message))
        except (NotFound, Forbidden):
            return
        intent = await self.extractor.extract(message.text, locale="ru")
        resolution = await self.resolver.resolve(ctx, intent, locale="ru")
        if isinstance(resolution, Clarify):
            await message.answer(resolution.question)
        if isinstance(resolution, ProposedEdit):
            order_id, version = resolution.order_id, resolution.expected_version
            if order_id is None:
                draft = await self.orders.create(ctx, key=RequestKey(request_prefix + ":create"))
                order_id, version = draft.id, draft.version
            revised = await self.orders.edit(
                ctx, order_id, resolution.edit, expected_version=version, key=RequestKey(request_prefix + ":edit"),
            )
            await self.send_summary(message, ctx, revised, actions=True)

    async def order_callback(self, callback: CallbackQuery, request_prefix: str) -> None:
        message = callback.message
        if not isinstance(message, Message) or message.chat.type not in _GROUPS:
            raise Forbidden("Order action requires its group.")
        try:
            _, action, order_hex, raw_version = callback.data.split(":")
            order_id, version = UUID(hex=order_hex), int(raw_version)
        except ValueError as error:
            raise InvalidInput("Invalid order action.") from error
        ctx = await self.context(message, callback.from_user.id)
        handler = {"r": self.orders.request_confirmation, "c": self.orders.confirm, "x": self.orders.cancel_unpaid}.get(action)
        if handler is None:
            raise InvalidInput("Unknown order action.")
        revised = await handler(
            ctx, order_id, expected_version=version, key=RequestKey(request_prefix + ":order-action"),
        )
        await callback.answer()
        await self.send_summary(message, ctx, revised, actions=True)

    async def mock_callback(self, callback: CallbackQuery) -> None:
        message = callback.message
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
            raise Forbidden("Mock payment action requires a private chat.")
        try:
            _, raw_payment, raw_chat = callback.data.split(":")
            payment_id, group_id = UUID(hex=raw_payment), int(raw_chat)
        except ValueError as error:
            raise InvalidInput("Invalid payment action.") from error
        if not -(2**63) <= group_id < 0:
            raise InvalidInput("Invalid group ID.")
        ctx = await self.context(message, callback.from_user.id, group_id)
        updated = await self.payments.simulate_mock_payment(ctx, payment_id)
        await callback.answer()
        await self.send_payment(message, ctx, updated)


def build_dispatcher(
    repository: Repository, extractor: IntentExtractor, provider: MockPaymentProvider,
    *, mcp_connection_refs: Mapping[int, str] | None = None, connections: PaymentConnections | None = None,
) -> Dispatcher:
    connections = connections or PaymentConnections(provider)
    handlers = TelegramBot(repository, extractor, connections)
    setup = SetupHandlers(OnboardingService(repository, mcp_connection_refs=mcp_connection_refs))
    corrections = CorrectionHandlers(
        repository, handlers.orders, handlers.payments, RefundService(repository, connections),
        ReminderService(repository, handlers.payments),
    )
    router = Router()
    router.message.register(setup.begin, Command("setup"))
    router.message.register(setup.join, Command("join"))
    router.message.register(setup.catalog, F.document)
    router.message.register(handlers.help, Command("start", "help"))
    router.message.register(handlers.summary, Command("order", "status"))
    router.message.register(handlers.confirm_with_payers, Command("confirm"))
    router.message.register(handlers.my, Command("my"))
    router.message.register(handlers.items, Command("items"))
    router.message.register(handlers.pay, Command("pay"))
    router.message.register(handlers.cancel, Command("cancel"))
    router.message.register(corrections.request, Command("refund"))
    router.message.register(corrections.approve, Command("approve_refund"))
    router.message.register(corrections.refund_status, Command("refund_status"))
    router.message.register(corrections.void, Command("void_invoice"))
    router.message.register(corrections.close_order, Command("close_order"))
    router.message.register(corrections.revise_order, Command("revise_order"))
    router.message.register(corrections.remind, Command("remind"))
    router.message.register(handlers.text, F.text & ~F.text.startswith("/"))
    router.callback_query.register(handlers.order_callback, F.data.startswith("o:"))
    router.callback_query.register(handlers.mock_callback, F.data.startswith("m:"))
    router.callback_query.register(setup.confirm, F.data.startswith("s:"))
    router.callback_query.register(corrections.approve_callback, F.data.startswith("f:"))

    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    @dispatcher.update.outer_middleware()
    async def deduplicate_and_report(handler, event: Update, data: dict):
        if event.message is None and event.callback_query is None:
            return await handler(event, data)
        bot: Bot = data["bot"]
        if not await repository.claim_telegram_update(bot.id, event.update_id):
            return None
        data["request_prefix"] = f"telegram:{bot.id}:{event.update_id}"
        try:
            return await handler(event, data)
        except tuple(_ERRORS) as error:
            message = _ERRORS[type(error)]
            if event.callback_query is not None:
                return await event.callback_query.answer(message, show_alert=True)
            return await event.message.answer(message)

    return dispatcher
