from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from app.contracts import InvalidInput, JsonValue


class Role(StrEnum):
    OWNER = "owner"
    MANAGER = "manager"
    PARTICIPANT = "participant"


class OrderStatus(StrEnum):
    DRAFT = "draft"
    COLLECTING = "collecting"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    CONFIRMED = "confirmed"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"
    CANCELLED = "cancelled"


class ParticipantStatus(StrEnum):
    PENDING = "pending"
    INVOICED = "invoiced"
    PARTIALLY_PAID = "partially_paid"
    PAID = "paid"
    CANCELLED = "cancelled"
    REFUND_PENDING = "refund_pending"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


@dataclass(frozen=True)
class Money:
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        if type(self.amount_minor) is not int or not 0 <= self.amount_minor < 2**63:
            raise InvalidInput("Amount must be a non-negative SQLite integer.")
        if len(self.currency) != 3 or not (
            self.currency.isascii() and self.currency.isalpha() and self.currency.isupper()
        ):
            raise InvalidInput("Currency must be a three-letter uppercase code.")


@dataclass(frozen=True)
class CatalogItemDTO:
    id: UUID
    business_id: UUID
    sku: str
    name: str
    description: str
    price: Money
    active: bool
    unit: str = ""


@dataclass(frozen=True)
class CommandResult:
    actor_id: int
    request_json: str
    result_json: str


@dataclass(frozen=True)
class OrderItemDTO:
    id: UUID
    catalog_item_id: UUID
    beneficiary_id: int
    name_snapshot: str
    unit_price_snapshot: Money
    quantity: int
    notes: str


@dataclass(frozen=True)
class ParticipantDTO:
    user_id: int
    display_name: str
    status: ParticipantStatus


@dataclass(frozen=True)
class OrderDTO:
    id: UUID
    business_id: UUID
    chat_id: int
    status: OrderStatus
    version: int
    total: Money
    items: tuple[OrderItemDTO, ...] = ()
    participants: tuple[ParticipantDTO, ...] = ()

    @property
    def beneficiary_totals(self) -> dict[int, Money]:
        shares: dict[int, int] = {}
        for item in self.items:
            shares[item.beneficiary_id] = (
                shares.get(item.beneficiary_id, 0) + item.quantity * item.unit_price_snapshot.amount_minor
            )
        return {beneficiary: Money(amount, self.total.currency) for beneficiary, amount in shares.items()}


@dataclass(frozen=True)
class AllocationDTO:
    id: UUID
    order_id: UUID
    order_item_id: UUID
    beneficiary_id: int
    payer_id: int
    amount: Money
    quantity: int


@dataclass(frozen=True)
class OrderEvent:
    order_id: UUID
    business_id: UUID
    actor_id: int
    chat_id: int
    source: Literal["telegram", "system"]
    event_type: str
    payload: dict[str, JsonValue]
    occurred_at: datetime
