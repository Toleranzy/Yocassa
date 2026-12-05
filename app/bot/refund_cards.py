import re
from functools import partial
from uuid import UUID

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message
from iso4217 import Currency

from app.bot.interactions import Click, Interactions, keyboard, page_rows
from app.bot.views import money
from app.contracts import Forbidden, RequestKey, TenantContext
from app.db.models import Money
from app.db.repository import Repository
from app.orders.service import OrderService
from app.payments.base import OutcomeUnknown, RefundSplit, RefundStatus
from app.payments.refunds import RefundDetails, RefundService


_STATUSES = {
    RefundStatus.AWAITING_APPROVAL: "Ожидает решения менеджера",
    RefundStatus.SUBMITTING: "Результат уточняется",
    RefundStatus.PENDING: "В обработке",
    RefundStatus.SUCCEEDED: "Выполнен",
    RefundStatus.FAILED: "Отклонён",
}
_GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}


class RefundCards:
    def __init__(
        self, repository: Repository, orders: OrderService, refunds: RefundService, ui: Interactions,
    ) -> None:
        self.repository = repository
        self.orders = orders
        self.refunds = refunds
        self.ui = ui

    async def _payer_context(self, message: Message, actor_id: int, ctx: TenantContext) -> None:
        if message.chat.type != ChatType.PRIVATE or message.chat.id != actor_id:
            raise Forbidden("The refund form requires the payer's private chat.")
        if await self.repository.resolve_telegram_context(actor_id, ctx.chat_id) != ctx:
            raise Forbidden("The refund context has changed.")

    async def start(
        self, click: Click, *, ctx: TenantContext, payment_id: UUID, page: int = 0,
        request_key: RequestKey | None = None,
    ) -> None:
        await self._payer_context(click.message, click.actor_id, ctx)
        choices = await self.refunds.refundable_splits(ctx, payment_id)
        if not choices:
            await click.message.answer("По этому счёту больше нет доступной суммы для возврата.")
            return
        order = await self.orders.get(ctx, choices[0][0].order_id)
        items = {item.id: item for item in order.items}
        people = {person.user_id: person.display_name for person in order.participants}
        key = request_key or click.key

        def row(index, choice):
            allocation, maximum = choice
            item = items[allocation.order_item_id]
            person = people.get(allocation.beneficiary_id, "Участник")[:18]
            return [self.ui.button(
                f"{index}. {item.name_snapshot[:23]} · {person} · {money(maximum)}",
                click.message.chat.id, click.actor_id, partial(
                    self.amount, ctx=ctx, payment_id=payment_id, allocation_id=allocation.id, request_key=key,
                ),
            )]

        def navigate(destination, label):
            return self.ui.button(
                label, click.message.chat.id, click.actor_id,
                partial(self.start, ctx=ctx, payment_id=payment_id, page=destination, request_key=key),
            )

        await click.message.answer("Выберите долю для возврата. На кнопке указан доступный остаток.",
                                   reply_markup=keyboard(*page_rows(choices, page, row, navigate)))

    async def amount(
        self, click: Click, *, ctx: TenantContext, payment_id: UUID, allocation_id: UUID, request_key: RequestKey,
    ) -> None:
        await self._payer_context(click.message, click.actor_id, ctx)
        choices = await self.refunds.refundable_splits(ctx, payment_id)
        maximum = next((remaining for allocation, remaining in choices if allocation.id == allocation_id), None)
        if maximum is None:
            await click.message.answer("Остаток по этой доле уже использован. Выберите другую долю.")
            return
        self.ui.expect_text(
            click.message.chat.id, click.actor_id, partial(
                self._read_amount, ctx=ctx, payment_id=payment_id, allocation_id=allocation_id,
                maximum=maximum, request_key=request_key,
            ),
        )
        await click.message.answer(
            f"Доступно {money(maximum)}. Введите сумму или выберите весь остаток.",
            reply_markup=keyboard([self.ui.button(
                f"Весь остаток · {money(maximum)}", click.message.chat.id, click.actor_id, partial(
                    self._full_amount, ctx=ctx, payment_id=payment_id, split=RefundSplit(allocation_id, maximum),
                    request_key=request_key,
                ),
            )]),
        )

    async def _full_amount(
        self, click: Click, *, ctx: TenantContext, payment_id: UUID, split: RefundSplit, request_key: RequestKey,
    ) -> None:
        await self._payer_context(click.message, click.actor_id, ctx)
        await self._ask_reason(click.message, ctx, payment_id, split, request_key)

    async def _read_amount(
        self, message: Message, *, ctx: TenantContext, payment_id: UUID, allocation_id: UUID,
        maximum: Money, request_key: RequestKey,
    ) -> None:
        await self._payer_context(message, message.from_user.id, ctx)
        raw = (message.text or "").strip().replace(",", ".")
        exponent = Currency(maximum.currency).exponent or 0
        whole, _, fraction = raw.partition(".")
        if not re.fullmatch(r"[0-9]{1,19}(?:\.[0-9]{1,4})?", raw) or len(fraction) > exponent:
            await message.answer(f"Введите сумму в валюте счёта {maximum.currency}.")
            return
        minor = int(whole) * 10**exponent + int(fraction.ljust(exponent, "0") or "0")
        if not 0 < minor <= maximum.amount_minor:
            await message.answer(f"Введите положительную сумму до {money(maximum)} включительно.")
            return
        split = RefundSplit(allocation_id, Money(minor, maximum.currency))
        await self._ask_reason(message, ctx, payment_id, split, request_key)

    async def _ask_reason(
        self, message: Message, ctx: TenantContext, payment_id: UUID, split: RefundSplit, request_key: RequestKey,
    ) -> None:
        self.ui.expect_text(message.chat.id, ctx.actor_id, partial(
            self._read_reason, ctx=ctx, payment_id=payment_id, split=split, request_key=request_key,
        ))
        await message.answer(f"Возврат {money(split.amount)}. Напишите причину для менеджера.")

    async def _read_reason(
        self, message: Message, *, ctx: TenantContext, payment_id: UUID, split: RefundSplit, request_key: RequestKey,
    ) -> None:
        await self._payer_context(message, message.from_user.id, ctx)
        reason = (message.text or "").strip()
        if not 1 <= len(reason) <= 500:
            await message.answer("Укажите причину длиной до 500 символов.")
            return
        self.ui.clear_text(message.chat.id, ctx.actor_id)
        await message.answer(
            f"Запрос на возврат {money(split.amount)}\nПричина: {reason}",
            reply_markup=keyboard([self.ui.button(
                "Отправить менеджеру", message.chat.id, ctx.actor_id, partial(
                    self.submit, ctx=ctx, payment_id=payment_id, split=split, reason=reason, request_key=request_key,
                ), once=True,
            )]),
        )

    async def submit(
        self, click: Click, *, ctx: TenantContext, payment_id: UUID, split: RefundSplit,
        reason: str, request_key: RequestKey,
    ) -> None:
        await self._payer_context(click.message, click.actor_id, ctx)
        refund = await self.refunds.request_refund(ctx, payment_id, (split,), reason=reason, key=request_key)
        details = await self.refunds.details(ctx, refund.id)
        if refund.status == RefundStatus.AWAITING_APPROVAL:
            try:
                await click.message.bot.send_message(
                    ctx.chat_id, "Поступил запрос на возврат.", reply_markup=keyboard([self.ui.button(
                        "Открыть запрос", ctx.chat_id, None,
                        partial(self.review, business_id=ctx.business_id, refund_id=refund.id),
                    )]),
                )
            except TelegramAPIError:
                await click.message.answer("Запрос сохранён. Менеджер может открыть его в группе через /refunds.")
                return
        await click.message.answer(
            f"Запрос на {money(refund.amount)}. {_STATUSES[refund.status]}.",
            reply_markup=keyboard([self.ui.button(
                "Обновить статус возврата", click.message.chat.id, ctx.actor_id,
                partial(self.payer_status, ctx=ctx, refund_id=refund.id),
            )]),
        )

    @staticmethod
    def _text(details: RefundDetails) -> str:
        refund = details.refund
        text = f"Возврат {money(refund.amount)}\nПлательщик: {details.payer_name}\nПричина: {details.reason}\n{_STATUSES[refund.status]}."
        if not details.available and refund.status == RefundStatus.AWAITING_APPROVAL:
            text += "\nВозврат через это платёжное подключение недоступен."
        return text

    def _manager_buttons(self, ctx: TenantContext, details: RefundDetails):
        refund = details.refund
        if refund.status == RefundStatus.AWAITING_APPROVAL:
            actions = [("Отклонить", "decline")]
            if details.available:
                actions.insert(0, ("Подтвердить возврат", "approve"))
        elif refund.status in (RefundStatus.SUBMITTING, RefundStatus.PENDING):
            actions = [("Обновить статус возврата", "refresh")]
        else:
            return None
        return keyboard([self.ui.button(
            label, ctx.actor_id, ctx.actor_id, partial(
                self.manager_action, ctx=ctx, refund_id=refund.id, action=action,
            ),
        ) for label, action in actions])

    async def payer_status(self, click: Click, *, ctx: TenantContext, refund_id: UUID) -> None:
        await self._payer_context(click.message, click.actor_id, ctx)
        try:
            await self.refunds.refresh_refund(ctx, refund_id)
        except OutcomeUnknown:
            pass
        await click.message.answer(self._text(await self.refunds.details(ctx, refund_id)))

    async def review(self, click: Click, *, business_id: UUID, refund_id: UUID) -> None:
        ctx = await self.repository.resolve_telegram_context(click.actor_id, click.message.chat.id)
        if click.message.chat.type not in _GROUPS or ctx.business_id != business_id:
            raise Forbidden("Refund decisions belong in the original group.")
        details = await self.refunds.details(ctx, refund_id, manager=True)
        try:
            await click.message.bot.send_message(
                ctx.actor_id, self._text(details), reply_markup=self._manager_buttons(ctx, details),
            )
        except TelegramAPIError:
            await click.message.answer("Откройте личный чат с ботом через /start и снова нажмите «Открыть запрос».")

    async def manager_action(self, click: Click, *, ctx: TenantContext, refund_id: UUID, action: str) -> None:
        await self._payer_context(click.message, click.actor_id, ctx)
        try:
            if action == "approve":
                await self.refunds.approve_refund(ctx, refund_id, key=click.key)
            elif action == "decline":
                await self.refunds.decline_refund(ctx, refund_id)
            elif action == "refresh":
                await self.refunds.details(ctx, refund_id, manager=True)
                await self.refunds.refresh_refund(ctx, refund_id)
        except OutcomeUnknown:
            pass
        details = await self.refunds.details(ctx, refund_id, manager=True)
        await click.message.answer(self._text(details), reply_markup=self._manager_buttons(ctx, details))

    async def pending(self, message: Message) -> None:
        if message.chat.type not in _GROUPS or not message.from_user or message.from_user.is_bot or message.sender_chat:
            raise Forbidden("Refunds are managed in their group.")
        ctx = await self.repository.resolve_telegram_context(message.from_user.id, message.chat.id)
        await self._pending_page(message, ctx)

    async def _pending_page(self, message: Message, ctx: TenantContext, page: int = 0) -> None:
        pending = await self.refunds.pending_in_chat(ctx)
        if not pending:
            await message.answer("Открытых запросов на возврат нет.")
            return

        def row(index, refund_id):
            return [self.ui.button(
                f"Запрос {index}", ctx.chat_id, ctx.actor_id, partial(
                    self.review, business_id=ctx.business_id, refund_id=refund_id,
                ),
            )]

        def navigate(destination, label):
            return self.ui.button(
                label, ctx.chat_id, ctx.actor_id, partial(self.pending_page, ctx=ctx, page=destination),
            )

        await message.answer("Выберите запрос на возврат.", reply_markup=keyboard(*page_rows(pending, page, row, navigate)))

    async def pending_page(self, click: Click, *, ctx: TenantContext, page: int) -> None:
        await self._pending_page(click.message, ctx, page)
