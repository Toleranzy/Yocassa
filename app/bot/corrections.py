from uuid import UUID

from aiogram.enums import ChatType
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.views import money, order_summary
from app.contracts import Forbidden, InvalidInput, NotFound, RequestKey
from app.db.models import Money
from app.db.repository import Repository
from app.orders.access import require_chat_member
from app.orders.service import OrderService
from app.payments.base import RefundDTO, RefundSplit, RefundStatus
from app.payments.refunds import RefundService
from app.payments.reminders import ReminderService
from app.payments.service import PaymentService


_GROUPS = {ChatType.GROUP, ChatType.SUPERGROUP}
_REFUND_STATUS = {
    RefundStatus.AWAITING_APPROVAL: "ожидает подтверждения",
    RefundStatus.SUBMITTING: "отправляется или ожидает сверки",
    RefundStatus.PENDING: "в обработке",
    RefundStatus.SUCCEEDED: "выполнен",
    RefundStatus.FAILED: "отклонён",
}


def _id(text: str | None) -> UUID:
    try:
        return UUID((text or "").strip())
    except ValueError as error:
        raise InvalidInput("Provide the UUID shown in the previous message.") from error


def _actor(message: Message) -> int:
    if message.from_user is None or message.from_user.is_bot or message.sender_chat is not None:
        raise Forbidden("Use this command as yourself.")
    return message.from_user.id


def _refund_text(refund: RefundDTO) -> str:
    return f"Возврат {money(refund.amount)}: {_REFUND_STATUS[refund.status]}.\nID: {refund.id}"


class CorrectionHandlers:
    def __init__(
        self, repository: Repository, orders: OrderService, payments: PaymentService,
        refunds: RefundService, reminders: ReminderService,
    ) -> None:
        self.repository = repository
        self.orders = orders
        self.payments = payments
        self.refunds = refunds
        self.reminders = reminders

    async def _group(self, message: Message, actor_id: int):
        if message.chat.type not in _GROUPS:
            raise Forbidden("This action requires the linked group.")
        return await self.repository.resolve_telegram_context(actor_id, message.chat.id)

    async def request(self, message: Message, command: CommandObject, request_prefix: str) -> None:
        if message.chat.type != ChatType.PRIVATE:
            await message.answer("Запросите возврат в личном чате с ботом.")
            return
        args = (command.args or "").split(maxsplit=2)
        if len(args) < 2:
            await message.answer("Формат: /refund ID_группы ID_счёта. Бот покажет доли для запроса возврата.")
            return
        try:
            group_id = int(args[0])
        except ValueError:
            raise InvalidInput("Invalid group ID.") from None
        if not -(2**63) <= group_id < 0:
            raise InvalidInput("Invalid group ID.")
        ctx = await self.repository.resolve_telegram_context(_actor(message), group_id)
        payment = await self.payments.get_payment(ctx, _id(args[1]))
        if payment.payer_id != ctx.actor_id:
            raise Forbidden("This command is for the original payer.")
        if len(args) == 2:
            allocated = set(payment.allocation_ids)
            allocations = await self.orders.allocations(ctx, payment.order_id)
            items = "\n".join(f"{row.id} · {money(row.amount)}" for row in allocations if row.id in allocated)
            await message.answer(
                "Доли исходного счёта:\n" + items[:3300]
                + "\nДля запроса укажите ID_доли:сумма_в_минимальных_единицах | причина после ID счёта."
            )
            return
        raw, separator, reason = args[2].partition("|")
        if not separator:
            raise InvalidInput("Specify a reason after |.")
        splits = []
        try:
            for pair in raw.strip().split(","):
                allocation, amount = pair.split(":")
                splits.append(RefundSplit(_id(allocation), Money(int(amount), payment.amount.currency)))
        except ValueError as error:
            raise InvalidInput("Invalid allocation and amount.") from error
        refund = await self.refunds.request_refund(
            ctx, payment.id, tuple(splits), reason=reason, key=RequestKey(request_prefix + ":refund"),
        )
        await message.answer(_refund_text(refund) + "\nПередайте ID менеджеру группы.")

    async def approve(self, message: Message, command: CommandObject) -> None:
        ctx = await self._group(message, _actor(message))
        async with self.repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx, manager=True)
        refund = await self.refunds.get_refund(ctx, _id(command.args))
        keyboard = None
        if refund.status == RefundStatus.AWAITING_APPROVAL:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить возврат", callback_data=f"f:{refund.id.hex}"),
            ]])
        await message.answer(_refund_text(refund), reply_markup=keyboard)

    async def approve_callback(self, callback: CallbackQuery, request_prefix: str) -> None:
        if not isinstance(callback.message, Message):
            raise Forbidden("Use the original group to approve this refund.")
        ctx = await self._group(callback.message, callback.from_user.id)
        refund = await self.refunds.approve_refund(
            ctx, _id(callback.data.removeprefix("f:")), key=RequestKey(request_prefix + ":approve-refund"),
        )
        await callback.answer()
        await callback.message.answer(_refund_text(refund))

    async def refund_status(self, message: Message, command: CommandObject) -> None:
        ctx = await self._group(message, _actor(message))
        refund = await self.refunds.refresh_refund(ctx, _id(command.args))
        await message.answer(_refund_text(refund))

    async def void(self, message: Message, command: CommandObject) -> None:
        ctx = await self._group(message, _actor(message))
        payment = await self.payments.cancel_invoice(ctx, _id(command.args))
        statuses = {"canceled": "Счёт отменён", "expired": "Срок счёта истёк", "succeeded": "Счёт уже оплачен"}
        await message.answer(statuses.get(payment.status, "Проверьте статус счёта перед повторной попыткой."))

    async def close_order(self, message: Message, command: CommandObject, request_prefix: str) -> None:
        ctx = await self._group(message, _actor(message))
        order = (
            await self.orders.get(ctx, _id(command.args)) if command.args
            else await self.orders.get_current_or_latest(ctx)
        )
        if order is None:
            raise NotFound("Order not found.")
        closed = await self.orders.cancel_after_correction(
            ctx, order.id, expected_version=order.version, key=RequestKey(request_prefix + ":close"),
        )
        await message.answer(order_summary(closed))

    async def remind(self, message: Message, command: CommandObject) -> None:
        ctx = await self._group(message, _actor(message))
        option = (command.args or "").strip().lower()
        if option not in ("on", "stop"):
            await message.answer("Формат: /remind on или /remind stop.")
            return
        order = await self.orders.get_current_or_latest(ctx)
        if order is None:
            raise NotFound("Order not found.")
        await self.reminders.set_enabled(ctx, order.id, option == "on")
        await message.answer(
            "Напоминания об открытых счетах включены." if option == "on" else "Напоминания остановлены."
        )

    async def revise_order(self, message: Message, command: CommandObject, request_prefix: str) -> None:
        ctx = await self._group(message, _actor(message))
        revised = await self.orders.revise_corrected(ctx, _id(command.args), key=RequestKey(request_prefix + ":revise"))
        await message.answer("Создана новая версия заказа.\n" + order_summary(revised))
