from functools import partial
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.interactions import Click, Interactions, StaleButton, keyboard, page_rows
from app.bot.views import money, my_share, order_button, order_summary, participant_status
from app.contracts import Forbidden, TenantContext
from app.db.models import Money, OrderDTO, OrderItemDTO, OrderStatus, ParticipantStatus
from app.db.repository import Repository
from app.orders.access import require_chat_member
from app.orders.commands import ChangeItem, RemoveItem
from app.orders.service import OrderService


_EDITABLE = {OrderStatus.DRAFT, OrderStatus.COLLECTING, OrderStatus.AWAITING_CONFIRMATION}
_UNPAID = {ParticipantStatus.PENDING, ParticipantStatus.INVOICED, ParticipantStatus.PARTIALLY_PAID}


class OrderCards:
    def __init__(self, repository: Repository, orders: OrderService, ui: Interactions) -> None:
        self.repository = repository
        self.orders = orders
        self.ui = ui

    def cart_button(self, chat_id: int, group_id: int, owner: int | None = None) -> InlineKeyboardButton:
        return self.ui.button("Моя корзина", chat_id, owner, partial(self.open_cart, group_id=group_id))

    def confirmation_menu(self, chat_id: int, order: OrderDTO) -> InlineKeyboardMarkup:
        return keyboard(
            [self.ui.button("Каждый за себя", chat_id, None, partial(self.preview, order=order, assignments={}))],
            [self.ui.button("Назначить плательщика", chat_id, None, partial(self.choose_beneficiary, order=order, assignments={}))],
            [self.ui.button("Изменить заказ", chat_id, None, partial(self.finish, order=order, assignments=None))],
        )

    async def open_cart(self, click: Click, *, group_id: int) -> None:
        ctx = await self.repository.resolve_telegram_context(click.actor_id, group_id)
        order = await self.orders.get_current_or_latest(ctx)
        if order is None:
            await click.message.answer("В этой группе пока нет заказов.")
            return
        await self.show_cart(click.message, ctx, order)

    async def _current(self, click: Click, order: OrderDTO, *, manager: bool = False) -> tuple[TenantContext, OrderDTO]:
        ctx = await self.repository.resolve_telegram_context(click.actor_id, order.chat_id)
        if ctx.business_id != order.business_id:
            raise Forbidden("The business binding has changed.")
        if manager:
            async with self.repository.transaction(ctx.business_id, write=False) as transaction:
                await require_chat_member(transaction, ctx, manager=True)
        current = await self.orders.get(ctx, order.id)
        if current.version != order.version:
            raise StaleButton("The order has changed.")
        return ctx, current

    async def show_cart(self, message: Message, ctx: TenantContext, order: OrderDTO, page: int = 0) -> None:
        lines = [line for line in order.items if line.beneficiary_id == ctx.actor_id]
        text = my_share(order, ctx.actor_id)
        if not lines:
            await message.answer(text)
            return
        if order.status not in _EDITABLE:
            rows = "\n".join(f"{line.name_snapshot[:100]} × {line.quantity}" for line in lines)
            await message.answer(f"{text}\n{rows[:3500]}")
            return

        def line_button(position: int, line: OrderItemDTO) -> list[InlineKeyboardButton]:
            return [self.ui.button(
                f"{position}. {line.name_snapshot[:38]} × {line.quantity}", message.chat.id, ctx.actor_id,
                partial(self.show_line, order=order, line_id=line.id),
            )]

        def navigation(destination: int, label: str) -> InlineKeyboardButton:
            return self.ui.button(
                label, message.chat.id, ctx.actor_id, partial(self.cart_page, order=order, page=destination),
            )

        await message.answer(
            f"{text}\nВыберите строку, чтобы изменить количество или удалить её.",
            reply_markup=keyboard(*page_rows(lines, page, line_button, navigation)),
        )

    async def cart_page(self, click: Click, *, order: OrderDTO, page: int) -> None:
        ctx, current = await self._current(click, order)
        await self.show_cart(click.message, ctx, current, page)

    async def show_line(self, click: Click, *, order: OrderDTO, line_id: UUID) -> None:
        ctx, current = await self._current(click, order)
        line = next((item for item in current.items if item.id == line_id and item.beneficiary_id == ctx.actor_id), None)
        if line is None or current.status not in _EDITABLE:
            raise StaleButton("The row is no longer editable.")
        options = []
        for label, quantity in (("−1", line.quantity - 1), ("+1", line.quantity + 1)):
            if 1 <= quantity < 2**63 and quantity * line.unit_price_snapshot.amount_minor < 2**63:
                options.append(self.ui.button(
                    label, click.message.chat.id, ctx.actor_id,
                    partial(self.edit_line, order=current, change=ChangeItem(line.id, quantity=quantity)),
                ))
        remove = self.ui.button(
            "Удалить позицию", click.message.chat.id, ctx.actor_id,
            partial(self.edit_line, order=current, change=RemoveItem(line.id)),
        )
        total = Money(line.quantity * line.unit_price_snapshot.amount_minor, current.total.currency)
        await click.message.answer(
            f"{line.name_snapshot[:200]} × {line.quantity}\nСумма {money(total)}",
            reply_markup=keyboard(*([options] if options else []), [remove], [self.cart_button(
                click.message.chat.id, ctx.chat_id, ctx.actor_id,
            )]),
        )

    async def edit_line(self, click: Click, *, order: OrderDTO, change: ChangeItem | RemoveItem) -> None:
        ctx, current = await self._current(click, order)
        if not any(item.id == change.item_id and item.beneficiary_id == ctx.actor_id for item in current.items):
            raise Forbidden("Only the owner can edit this cart row.")
        revised = await self.orders.edit(ctx, current.id, change, expected_version=current.version, key=click.key)
        await self.show_cart(click.message, ctx, revised)

    async def choose_beneficiary(
        self, click: Click, *, order: OrderDTO, assignments: dict[int, int], page: int = 0,
    ) -> None:
        await self._current(click, order, manager=True)
        people = [person for person in order.participants if person.user_id in order.beneficiary_totals]

        def row(index, person):
            return [self.ui.button(
                f"{index}. {person.display_name[:50]}", click.message.chat.id, click.actor_id,
                partial(self.choose_payer, order=order, assignments=assignments, beneficiary=person.user_id),
            )]

        def navigate(destination, label):
            return self.ui.button(
                label, click.message.chat.id, click.actor_id,
                partial(self.choose_beneficiary, order=order, assignments=assignments, page=destination),
            )

        await click.message.answer(
            "За чью долю нужно назначить плательщика?",
            reply_markup=keyboard(*page_rows(people, page, row, navigate), [self.ui.button(
                "К распределению", click.message.chat.id, click.actor_id,
                partial(self.preview, order=order, assignments=assignments),
            )]),
        )

    async def choose_payer(
        self, click: Click, *, order: OrderDTO, assignments: dict[int, int], beneficiary: int, page: int = 0,
    ) -> None:
        ctx, _ = await self._current(click, order, manager=True)
        async with self.repository.transaction(ctx.business_id, write=False) as transaction:
            names = await transaction.list_member_names()

        def row(index, member):
            user_id, name = member
            return [self.ui.button(
                f"{index}. {name[:50]}", click.message.chat.id, click.actor_id,
                partial(self.preview, order=order, assignments={**assignments, beneficiary: user_id}),
            )]

        def navigate(destination, label):
            return self.ui.button(
                label, click.message.chat.id, click.actor_id,
                partial(self.choose_payer, order=order, assignments=assignments, beneficiary=beneficiary, page=destination),
            )

        await click.message.answer(
            "Кто оплатит эту долю?",
            reply_markup=keyboard(*page_rows(list(names.items()), page, row, navigate), [self.ui.button(
                "К участникам", click.message.chat.id, click.actor_id,
                partial(self.choose_beneficiary, order=order, assignments=assignments),
            )]),
        )

    async def preview(self, click: Click, *, order: OrderDTO, assignments: dict[int, int], page: int = 0) -> None:
        ctx, _ = await self._current(click, order, manager=True)
        async with self.repository.transaction(ctx.business_id, write=False) as transaction:
            names = await transaction.list_member_names()
        totals = order.beneficiary_totals
        start = page * 15
        rows = []
        for beneficiary, amount in list(totals.items())[start:start + 15]:
            payer = assignments.get(beneficiary, beneficiary)
            name, payer_name = names.get(beneficiary, "Участник")[:55], names.get(payer, "Участник")[:55]
            rows.append(f"{name} оплачивает свою долю — {money(amount)}" if payer == beneficiary
                        else f"{payer_name} за {name} — {money(amount)}")
        controls = [self.ui.button(
            "Подтвердить заказ", click.message.chat.id, click.actor_id,
            partial(self.finish, order=order, assignments=assignments),
        )]
        navigation = [self.ui.button(
            label, click.message.chat.id, click.actor_id,
            partial(self.preview, order=order, assignments=assignments, page=destination),
        ) for destination, label in ((page - 1, "Назад"), (page + 1, "Дальше"))
            if 0 <= destination * 15 < len(totals)]
        change = self.ui.button(
            "Изменить плательщиков", click.message.chat.id, click.actor_id,
            partial(self.choose_beneficiary, order=order, assignments=assignments),
        )
        await click.message.answer(
            f"Проверьте распределение · всего {money(order.total)}\n" + "\n".join(rows),
            reply_markup=keyboard(*([navigation] if navigation else []), controls, [change]),
        )

    async def finish(self, click: Click, *, order: OrderDTO, assignments: dict[int, int] | None) -> None:
        ctx, current = await self._current(click, order, manager=True)
        rows = [[self.cart_button(click.message.chat.id, ctx.chat_id)]]
        if assignments is None:
            revised = await self.orders.reopen_for_edit(ctx, current.id, expected_version=current.version, key=click.key)
            prefix = "Заказ снова открыт для редактирования.\n"
            rows = order_button(revised, "r").inline_keyboard + rows
        else:
            revised = await self.orders.confirm(
                ctx, current.id, expected_version=current.version, key=click.key, payer_by_beneficiary=assignments,
            )
            prefix = "Плательщики могут открыть раздел «Оплатить» в личном чате с ботом.\n"
        await click.message.answer(prefix + order_summary(revised), reply_markup=keyboard(*rows))

    def progress(self, order: OrderDTO) -> str:
        if order.status not in (OrderStatus.CONFIRMED, OrderStatus.PARTIALLY_PAID):
            return ""
        names = {person.user_id: person for person in order.participants if person.status in _UNPAID}
        rows = [f"{names[user_id].display_name[:70]} — {participant_status(names[user_id].status)}"
                for user_id in order.beneficiary_totals if user_id in names]
        return "\nОжидает оплаты\n" + "\n".join(rows) if rows else ""
