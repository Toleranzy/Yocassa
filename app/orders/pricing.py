from collections.abc import Mapping
from uuid import UUID, uuid5

from app.contracts import InvalidInput
from app.db.models import AllocationDTO, Money, OrderDTO, OrderItemDTO


def split_minor(total: int, weights: Mapping[UUID, int]) -> dict[UUID, int]:
    """Split minor units proportionally, breaking ties by UUID."""
    if type(total) is not int or total < 0:
        raise InvalidInput("The amount to split must be a non-negative integer.")
    if not weights or any(type(weight) is not int or weight <= 0 for weight in weights.values()):
        raise InvalidInput("Provide positive integer weights.")
    denominator = sum(weights.values())
    shares = {key: divmod(total * weights[key], denominator) for key in sorted(weights)}
    amounts = {key: share for key, (share, _) in shares.items()}
    undistributed = total - sum(amounts.values())
    by_remainder = sorted(shares, key=lambda key: (-shares[key][1], key))
    for key in by_remainder[:undistributed]:
        amounts[key] += 1
    return amounts


def order_total(items: tuple[OrderItemDTO, ...], currency: str) -> Money:
    amount = 0
    for item in items:
        if type(item.quantity) is not int or not 1 <= item.quantity < 2**63:
            raise InvalidInput("Quantity must be a positive SQLite integer.")
        if item.unit_price_snapshot.currency != currency:
            raise InvalidInput("Order items must use the order currency.")
        amount += item.quantity * item.unit_price_snapshot.amount_minor
    return Money(amount, currency)


def allocate_order(order: OrderDTO, payer_by_beneficiary: Mapping[int, int]) -> tuple[AllocationDTO, ...]:
    """Allocate each complete line at its exact snapshot price."""
    if order_total(order.items, order.total.currency) != order.total:
        raise InvalidInput("Order total does not match the lines.")
    beneficiaries = {item.beneficiary_id for item in order.items}
    if not payer_by_beneficiary.keys() <= beneficiaries:
        raise InvalidInput("A payer was assigned to a beneficiary with no items.")
    return tuple(
        AllocationDTO(
            id=uuid5(order.id, str(item.id)),
            order_id=order.id,
            order_item_id=item.id,
            beneficiary_id=item.beneficiary_id,
            payer_id=payer_by_beneficiary.get(item.beneficiary_id, item.beneficiary_id),
            amount=Money(item.quantity * item.unit_price_snapshot.amount_minor, order.total.currency),
            quantity=item.quantity,
        )
        for item in order.items
    )
