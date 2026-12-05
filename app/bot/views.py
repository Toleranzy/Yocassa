from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from iso4217 import Currency

from app.db.models import Money, OrderDTO, OrderStatus, ParticipantStatus
from app.payments.base import PaymentStatus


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
    lines = []
    for item in order.items:
        subtotal = Money(item.quantity * item.unit_price_snapshot.amount_minor, item.unit_price_snapshot.currency)
        lines.append(f"{item.name_snapshot} × {item.quantity} · {money(subtotal)}")
    title = f"{_ORDER_STATUS[order.status]}. Итого: {money(order.total)}"
    if not lines:
        return f"{title}\nВ заказе пока нет позиций."
    return f"{title}\n" + "\n".join(lines)[:3800]


def my_share(order: OrderDTO, actor_id: int) -> str:
    share = order.beneficiary_totals.get(actor_id)
    if share is None:
        return "В этом заказе у вас нет позиций."
    status = next(participant.status for participant in order.participants if participant.user_id == actor_id)
    details = (
        _ORDER_STATUS[order.status] if order.status in
        (OrderStatus.DRAFT, OrderStatus.COLLECTING, OrderStatus.AWAITING_CONFIRMATION) else participant_status(status)
    )
    return f"Ваша доля: {money(share)}. {details}."


def participant_status(status: ParticipantStatus) -> str:
    return _SHARE_STATUS[status]


def payment_status(status: PaymentStatus) -> str:
    return _PAYMENT_STATUS[status]


def order_button(order: OrderDTO, action: str) -> InlineKeyboardMarkup:
    labels = {"r": "Отправить на подтверждение", "c": "Подтвердить заказ", "x": "Отменить заказ"}
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=labels[action], callback_data=f"o:{action}:{order.id.hex}:{order.version}")
    ]])
