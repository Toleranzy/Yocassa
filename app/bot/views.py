from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from iso4217 import Currency

from app.db.models import Money, OrderDTO, OrderStatus, ParticipantStatus
from app.payments.base import PaymentDTO, PaymentStatus


_ORDER_STATUS = {
    OrderStatus.DRAFT: "Черновик",
    OrderStatus.COLLECTING: "Сбор заказа",
    OrderStatus.AWAITING_CONFIRMATION: "Ожидает подтверждения",
    OrderStatus.CONFIRMED: "Подтверждён",
    OrderStatus.PARTIALLY_PAID: "Частично оплачен",
    OrderStatus.PAID: "Оплачен",
    OrderStatus.CANCELLED: "Отменён",
}

_SHARE_STATUS = {
    ParticipantStatus.PENDING: "Ожидает оплаты",
    ParticipantStatus.INVOICED: "Счёт выставлен",
    ParticipantStatus.PARTIALLY_PAID: "Частично оплачено",
    ParticipantStatus.PAID: "Оплачено",
    ParticipantStatus.CANCELLED: "Отменено",
    ParticipantStatus.REFUND_PENDING: "Ожидает возврата",
    ParticipantStatus.PARTIALLY_REFUNDED: "Частичный возврат",
    ParticipantStatus.REFUNDED: "Возвращено",
}

_PAYMENT_STATUS = {
    PaymentStatus.CREATING: "Создаётся или ожидает сверки",
    PaymentStatus.PENDING: "Ожидает оплаты",
    PaymentStatus.SUCCEEDED: "Оплачено",
    PaymentStatus.CANCELED: "Счёт отменён",
    PaymentStatus.EXPIRED: "Срок счёта истёк",
    PaymentStatus.PARTIALLY_REFUNDED: "Частичный возврат",
    PaymentStatus.REFUNDED: "Возвращено",
}


def money(amount: Money) -> str:
    try:
        exponent = Currency(amount.currency).exponent
    except ValueError:
        exponent = None
    if not exponent:
        return f"{amount.amount_minor} {amount.currency}"
    whole, fraction = divmod(amount.amount_minor, 10**exponent)
    return f"{whole},{fraction:0{exponent}d} {amount.currency}"


def order_summary(order: OrderDTO) -> str:
    lines = [f"{item.name_snapshot} × {item.quantity}" for item in order.items]
    title = f"{_ORDER_STATUS[order.status]}. Итого: {money(order.total)}"
    if not lines:
        return f"{title}\nВ заказе пока нет позиций."
    return f"{title}\n" + "\n".join(lines)[:3800]


def my_share(order: OrderDTO, actor_id: int) -> str:
    share = order.beneficiary_totals.get(actor_id)
    if share is None:
        return "В этом заказе у вас нет позиций."
    status = next(participant.status for participant in order.participants if participant.user_id == actor_id)
    return f"Ваша доля: {money(share)}. {_SHARE_STATUS[status]}."


def order_button(order: OrderDTO, action: str) -> InlineKeyboardMarkup:
    labels = {"r": "Отправить на подтверждение", "c": "Подтвердить заказ", "x": "Отменить заказ"}
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=labels[action], callback_data=f"o:{action}:{order.id.hex}:{order.version}")
    ]])


def payment_view(payment: PaymentDTO, chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    label = "Тестовый счёт" if payment.mode == "mock" else "Счёт"
    text = f"{label}: {money(payment.amount)}. {_PAYMENT_STATUS[payment.status]}.\nID: {payment.id}"
    if payment.confirmation_url:
        text += f"\n{payment.confirmation_url}"
    button = None
    if payment.mode == "mock" and payment.status == PaymentStatus.PENDING and payment.confirmation_url:
        button = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Симулировать оплату", callback_data=f"m:{payment.id.hex}:{chat_id}")
        ]])
    return text, button
