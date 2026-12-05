from app.contracts import InvalidTransition
from app.db.models import OrderStatus


_EDITABLE = {OrderStatus.DRAFT, OrderStatus.COLLECTING, OrderStatus.AWAITING_CONFIRMATION}
_ALLOWED = {
    OrderStatus.COLLECTING: _EDITABLE,
    OrderStatus.AWAITING_CONFIRMATION: {OrderStatus.COLLECTING},
    OrderStatus.CONFIRMED: {OrderStatus.AWAITING_CONFIRMATION},
    OrderStatus.CANCELLED: _EDITABLE | {OrderStatus.CONFIRMED},
}


def require_transition(current: OrderStatus, target: OrderStatus) -> None:
    if current not in _ALLOWED.get(target, ()):
        raise InvalidTransition(f"Order cannot move from {current} to {target}.")
