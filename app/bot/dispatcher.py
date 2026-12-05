import asyncio
from collections.abc import Mapping
from functools import partial
from uuid import UUID

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, LinkPreviewOptions, Message, Update

from app.ai.agent import IntentExtractor
from app.ai.provider import IntentProviderUnavailable
from app.ai.resolver import OrderIntentResolver, ProposedEdit
from app.ai.schemas import Clarify
from app.bot.corrections import CorrectionHandlers
from app.bot.interactions import PAGE_SIZE, Click, Interactions, StaleButton, keyboard, page_rows
from app.bot.onboarding import SetupHandlers, TelegramPermissionsUnavailable
from app.bot.order_cards import OrderCards
from app.bot.refund_cards import RefundCards
from app.bot.views import money, my_share, order_button, order_summary, payment_status
from app.catalog.service import CatalogService
from app.contracts import Conflict, Forbidden, InvalidInput, InvalidTransition, NotFound, RequestKey, TenantContext
from app.db.models import OrderDTO, OrderStatus, Role
from app.db.repository import Repository
from app.onboarding.service import OnboardingService
from app.orders.commands import AddItem, RemoveParticipant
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
    "В личном чате: /my — ваша корзина, /pay — счёт. /refunds показывает менеджеру запросы в группе."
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
    StaleButton: "Эта кнопка устарела. Откройте свежую карточку через /start, /order или /setup.",
}


class TelegramBot:
    def __init__(
        self, repository: Repository, extractor: IntentExtractor, connections: PaymentConnections, ui: Interactions,
        refunds: RefundService,
    ) -> None:
        self.repository = repository
        self.extractor = extractor
        self.orders = OrderService(repository)
        self.resolver = OrderIntentResolver(CatalogService(repository), self.orders)
        self.payments = PaymentService(repository, connections)
        self.ui = ui
        self.cards = OrderCards(repository, self.orders, ui)
        self.refund_cards = RefundCards(repository, self.orders, refunds, ui)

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

    async def send_summary(
        self, message: Message, ctx: TenantContext, order: OrderDTO, *, actions: bool, show_share: bool = False,
    ) -> None:
        manager = await self.role(ctx) in (Role.OWNER, Role.MANAGER)
        rows = []
        if actions and message.chat.type in _GROUPS and manager:
            if order.status == OrderStatus.COLLECTING and order.items:
                rows.extend(order_button(order, "r").inline_keyboard)
            elif order.status == OrderStatus.AWAITING_CONFIRMATION:
                rows.extend(self.cards.confirmation_menu(message.chat.id, order).inline_keyboard)
        rows.append([self.cards.cart_button(message.chat.id, ctx.chat_id)])
        extra = self.cards.progress(order)[:1600] if manager else (
            "\nОжидает оплаты" if order.status == OrderStatus.CONFIRMED else ""
        )
        if show_share:
            extra += "\n" + my_share(order, ctx.actor_id)
        text = order_summary(order)[:4000 - len(extra)] + extra
        await message.answer(text, reply_markup=keyboard(*rows))

    async def send_payment(self, message: Message, context: TenantContext, payment: PaymentDTO) -> None:
        order = await self.orders.get(context, payment.order_id)
        allocations = await self.orders.allocations(context, order.id)
        selected = set(payment.allocation_ids)
        names = {line.id: line.name_snapshot for line in order.items}
        lines = "\n".join(f"{names[row.order_item_id][:100]} × {row.quantity}" for row in allocations if row.id in selected)
        async with self.repository.transaction(context.business_id, write=False) as transaction:
            name = await transaction.get_business_name()
        label = "Тестовый счёт" if payment.mode == "mock" else "Счёт"
        text = f"{name}\n{label} на {money(payment.amount)}\n{payment_status(payment.status)}.\n{lines[:2900]}"
        rows = []
        if payment.status == PaymentStatus.PENDING and payment.confirmation_url:
            button = (
                InlineKeyboardButton(text="Симулировать оплату", callback_data=f"m:{payment.id.hex}:{context.chat_id}")
                if payment.mode == "mock" else InlineKeyboardButton(text="Оплатить", url=payment.confirmation_url)
            )
            rows.append([button])
        rows.append([self.ui.button(
            "Обновить статус", message.chat.id, context.actor_id,
            partial(self.payment_button, ctx=context, payment_id=payment.id, refresh=True),
        )])
        if payment.status in (PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED):
            if payment.mode == "mock":
                rows.append([self.ui.button(
                    "Запросить возврат", message.chat.id, context.actor_id,
                    partial(self.refund_cards.start, ctx=context, payment_id=payment.id),
                )])
            else:
                text += "\nВозврат через это платёжное подключение недоступен."
        rows.append([self.ui.button(
            "Данные счёта", message.chat.id, context.actor_id,
            partial(self.payment_button, ctx=context, payment_id=payment.id, refresh=False),
        )])
        await message.answer(
            text, reply_markup=keyboard(*rows), link_preview_options=LinkPreviewOptions(is_disabled=True),
        )

    async def payment_button(self, click: Click, *, ctx: TenantContext, payment_id: UUID, refresh: bool) -> None:
        current = await self.repository.resolve_telegram_context(click.actor_id, ctx.chat_id)
        if current != ctx:
            raise Forbidden("The payment context has changed.")
        payment = await self.payments.get_payment(ctx, payment_id)
        if payment.payer_id != ctx.actor_id:
            raise Forbidden("Only the payer can open the invoice.")
        if not refresh:
            await click.message.answer(f"ID счёта: {payment.id}\nID группы: {ctx.chat_id}")
            return
        try:
            payment = await self.payments.refresh_payment(ctx, payment_id)
        except (OutcomeUnknown, ProviderUnavailable):
            await click.message.answer("Провайдер пока не подтвердил статус. Будет показан последний известный статус.")
        await self.send_payment(click.message, ctx, payment)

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
        self.actor(message)
        buttons = [
            self.ui.button(text, message.chat.id, None, partial(self.quick_button, action=action))
            for text, action in (("Моя корзина", "cart"), ("Оплатить", "pay"), ("Статус заказа", "status"), ("Помощь", "help"))
        ]
        await message.answer(_HELP, reply_markup=keyboard(buttons[:2], buttons[2:]))

    async def personal_id(self, message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE:
            raise Forbidden("Open your Telegram ID in the private chat.")
        await message.answer(f"Ваш Telegram ID: {self.actor(message)}.")

    async def quick_button(self, click: Click, *, action: str) -> None:
        if action == "help":
            await click.message.answer(_HELP)
        elif click.message.chat.type in _GROUPS:
            if action == "pay":
                await click.message.answer("Откройте личный чат с ботом и выберите «Оплатить» в /start.")
                return
            await self.group_action(click, action=action, group_id=click.message.chat.id)
        else:
            await self.choose_group(click, action=action)

    async def choose_group(self, click: Click, *, action: str, page: int = 0) -> None:
        groups = await self.repository.telegram_groups(click.actor_id)
        if not groups:
            await click.message.answer("Сначала выполните /join в подключённой группе бизнеса.")
            return
        if len(groups) == 1:
            await self.group_action(click, action=action, group_id=groups[0][0])
            return
        start = page * PAGE_SIZE
        if not 0 <= start < len(groups):
            raise StaleButton("The group list has changed.")
        async def group_label(group_id: int, business: str) -> tuple[int, str]:
            try:
                group = await click.message.bot.get_chat(group_id, request_timeout=5)
            except TelegramAPIError:
                return group_id, business
            if group.title and group.title != business:
                return group_id, f"{business} · {group.title}"
            return group_id, business

        labels = dict(await asyncio.gather(*(
            group_label(group_id, business) for group_id, business in groups[start:start + PAGE_SIZE]
        )))

        def row(index, group):
            group_id, _ = group
            return [self.ui.button(
                f"{index}. {labels[group_id][:58]}", click.message.chat.id, click.actor_id,
                partial(self.group_action, action=action, group_id=group_id),
            )]

        def navigate(destination, label):
            return self.ui.button(
                label, click.message.chat.id, click.actor_id, partial(self.choose_group, action=action, page=destination),
            )

        await click.message.answer("Выберите группу по названию.", reply_markup=keyboard(
            *page_rows(groups, page, row, navigate),
        ))

    async def group_action(self, click: Click, *, action: str, group_id: int) -> None:
        ctx = await self.repository.resolve_telegram_context(click.actor_id, group_id)
        if action == "pay":
            if click.message.chat.type != ChatType.PRIVATE:
                raise Forbidden("The invoice can be sent only to a private chat.")
            await self.open_invoice(click.message, ctx, click.key)
        elif action == "cart":
            await self.cards.open_cart(click, group_id=group_id)
        else:
            order = await self.orders.get_current_or_latest(ctx)
            if order is None:
                await click.message.answer("Заказов пока нет.")
            else:
                await self.send_summary(click.message, ctx, order, actions=False)

    async def summary(self, message: Message, command: CommandObject) -> None:
        if message.chat.type not in _GROUPS:
            if command.command == "status" and message.chat.type == ChatType.PRIVATE:
                click = Click(message, self.actor(message), RequestKey("telegram-status"))
                selected = self.selected_group(command)
                if selected is None:
                    await self.choose_group(click, action="status")
                else:
                    await self.group_action(click, action="status", group_id=selected)
                return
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
        actor_id, selected = self.actor(message), self.selected_group(command)
        if selected is None:
            await self.choose_group(Click(message, actor_id, RequestKey("telegram-cart")), action="cart")
            return
        ctx = await self.context(message, actor_id, selected)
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
                "Укажите одну или несколько пар через пробел. Свой ID участники видят в личном /id."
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
            await message.answer("Откройте /pay в личном чате с ботом и выберите нужную группу.")
            return
        actor_id, selected = self.actor(message), self.selected_group(command)
        key = RequestKey(request_prefix + ":pay")
        if selected is None:
            await self.choose_group(Click(message, actor_id, key), action="pay")
            return
        ctx = await self.context(message, actor_id, selected)
        await self.open_invoice(message, ctx, key)

    async def open_invoice(self, message: Message, ctx: TenantContext, key: RequestKey) -> None:
        order = await self.orders.get_current_or_latest(ctx)
        if order is None or order.status not in (OrderStatus.CONFIRMED, OrderStatus.PARTIALLY_PAID, OrderStatus.PAID):
            await message.answer("Счёт появится после подтверждения заказа.")
            return
        allocations = await self.orders.allocations(ctx, order.id)
        selected = tuple(allocation.id for allocation in allocations if allocation.payer_id == ctx.actor_id)
        if not selected or not any(a.amount.amount_minor for a in allocations if a.id in selected):
            await message.answer("У вас нет назначенных долей к оплате.")
            return
        try:
            payment = await self.payments.current_invoice(ctx, order.id)
            if payment is None:
                payment = await self.payments.issue_invoice(
                    ctx, order.id, selected, expected_version=order.version,
                    key=RequestKey(f"{key.value}:{order.id}:{order.version}"),
                )
        except OutcomeUnknown:
            payment = await self.payments.current_invoice(ctx, order.id)
            if payment is None:
                raise
            await self.send_payment(message, ctx, payment)
            return
        if payment.status == PaymentStatus.CREATING or (
            payment.mode == "mcp" and payment.status == PaymentStatus.PENDING
        ):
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
        if await self.ui.handle_text(message):
            return
        if message.chat.type not in _GROUPS:
            return
        try:
            ctx = await self.context(message, self.actor(message))
        except (NotFound, Forbidden):
            return
        intent = await self.extractor.extract(message.text, locale="ru")
        resolution = await self.resolver.resolve(ctx, intent, locale="ru")
        if isinstance(resolution, Clarify):
            await message.answer(resolution.question, reply_markup=keyboard([
                self.cards.cart_button(message.chat.id, ctx.chat_id, ctx.actor_id),
            ]))
        if isinstance(resolution, ProposedEdit):
            order_id, version = resolution.order_id, resolution.expected_version
            if order_id is None:
                draft = await self.orders.create(ctx, key=RequestKey(request_prefix + ":create"))
                order_id, version = draft.id, draft.version
            revised = await self.orders.edit(
                ctx, order_id, resolution.edit, expected_version=version, key=RequestKey(request_prefix + ":edit"),
            )
            await self.send_summary(message, ctx, revised, actions=True, show_share=isinstance(resolution.edit, AddItem))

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
    ui = Interactions()
    refunds = RefundService(repository, connections)
    handlers = TelegramBot(repository, extractor, connections, ui, refunds)
    setup = SetupHandlers(OnboardingService(repository, mcp_connection_refs=mcp_connection_refs), ui)
    corrections = CorrectionHandlers(
        repository, handlers.orders, handlers.payments, refunds,
        ReminderService(repository, handlers.payments),
    )
    router = Router()
    router.message.register(setup.begin, Command("setup"))
    router.message.register(setup.join, Command("join"))
    router.message.register(setup.catalog, F.document)
    router.message.register(handlers.help, Command("start", "help"))
    router.message.register(handlers.personal_id, Command("id"))
    router.message.register(handlers.summary, Command("order", "status"))
    router.message.register(handlers.confirm_with_payers, Command("confirm"))
    router.message.register(handlers.my, Command("my"))
    router.message.register(handlers.items, Command("items"))
    router.message.register(handlers.pay, Command("pay"))
    router.message.register(handlers.cancel, Command("cancel"))
    router.message.register(corrections.request, Command("refund"))
    router.message.register(handlers.refund_cards.pending, Command("refunds"))
    router.message.register(corrections.approve, Command("approve_refund"))
    router.message.register(corrections.refund_status, Command("refund_status"))
    router.message.register(corrections.void, Command("void_invoice"))
    router.message.register(corrections.close_order, Command("close_order"))
    router.message.register(corrections.revise_order, Command("revise_order"))
    router.message.register(corrections.remind, Command("remind"))
    router.message.register(handlers.text, F.text & ~F.text.startswith("/"))
    router.callback_query.register(handlers.order_callback, F.data.startswith("o:"))
    router.callback_query.register(ui.dispatch, F.data.startswith("u:"))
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
