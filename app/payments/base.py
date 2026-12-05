from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol
from uuid import UUID

from app.db.models import Money


class PaymentStatus(StrEnum):
    CREATING = "creating"
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"
    EXPIRED = "expired"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


class PaymentCapability(StrEnum):
    CREATE_PAYMENT = "create_payment"
    GET_PAYMENT = "get_payment"
    RECONCILE_PAYMENT = "reconcile_payment"


class FinancialOperation(StrEnum):
    CREATE_PAYMENT = "create_payment"


PaymentMode = Literal["mock", "mcp"]


@dataclass(frozen=True)
class ReceiptLine:
    name: str
    unit_price: Money
    quantity: int


@dataclass(frozen=True)
class CreatePaymentRequest:
    merchant_reference: UUID
    amount: Money
    description: str
    lines: tuple[ReceiptLine, ...]
    expires_at: datetime | None = None


@dataclass(frozen=True)
class ProviderPayment:
    provider_payment_id: str
    merchant_reference: UUID
    amount: Money
    status: PaymentStatus
    confirmation_url: str | None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class PaymentDTO:
    id: UUID
    order_id: UUID
    payer_id: int
    allocation_ids: tuple[UUID, ...]
    mode: PaymentMode
    status: PaymentStatus
    amount: Money
    provider_payment_id: str | None = None
    confirmation_url: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class Found:
    result: ProviderPayment


@dataclass(frozen=True)
class DefinitelyAbsent:
    """The operation cannot subsequently appear under this key."""


@dataclass(frozen=True)
class Unresolved:
    """The provider cannot establish the operation's outcome."""


ReconciliationResult = Found | DefinitelyAbsent | Unresolved


class ProviderUnavailable(Exception):
    """The operation was unavailable or definitely not applied."""


class OutcomeUnknown(Exception):
    """The request may have been applied and needs reconciliation."""


class PaymentProvider(Protocol):
    @property
    def mode(self) -> PaymentMode: ...

    @property
    def connection_ref(self) -> str: ...

    async def capabilities(self) -> frozenset[PaymentCapability]: ...

    async def create_payment(
        self, request: CreatePaymentRequest, *, idempotency_key: str
    ) -> ProviderPayment: ...

    async def get_payment(self, provider_payment_id: str) -> ProviderPayment: ...

    async def reconcile(
        self, operation: FinancialOperation, *, idempotency_key: str
    ) -> ReconciliationResult: ...
