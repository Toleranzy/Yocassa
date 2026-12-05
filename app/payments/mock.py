from dataclasses import replace
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from app.contracts import Conflict, InvalidInput, InvalidTransition
from app.payments.base import (
    CreatePaymentRequest,
    DefinitelyAbsent,
    FinancialOperation,
    Found,
    PaymentCapability,
    PaymentStatus,
    ProviderPayment,
    ProviderUnavailable,
    ReconciliationResult,
    Unresolved,
)


class MockPaymentProvider:
    """Process-local test ledger. Links use the reserved .invalid domain."""

    mode: Literal["mock"] = "mock"
    connection_ref = "local-mock"

    def __init__(
        self, *, outcome: Literal["pending", "succeeded", "canceled", "unavailable"] = "pending"
    ) -> None:
        self._outcome = outcome
        self._requests: dict[str, CreatePaymentRequest] = {}
        self._payments: dict[str, ProviderPayment] = {}
        self._rejected_keys: set[str] = set()

    async def capabilities(self) -> frozenset[PaymentCapability]:
        return frozenset(PaymentCapability)

    @staticmethod
    def _provider_id(key: str) -> str:
        return f"mock_{uuid5(NAMESPACE_URL, f'yocassa-mock:{key}').hex}"

    async def create_payment(
        self, request: CreatePaymentRequest, *, idempotency_key: str
    ) -> ProviderPayment:
        provider_id = self._provider_id(idempotency_key)
        previous = self._requests.get(idempotency_key)
        if previous is not None and previous != request:
            raise Conflict("Provider key already has a different request.")
        if provider_id in self._payments:
            return self._payments[provider_id]
        if idempotency_key in self._rejected_keys or self._outcome == "unavailable":
            self._rejected_keys.add(idempotency_key)
            raise ProviderUnavailable("Mock provider rejected the request before creating a payment.")

        if (
            not request.lines
            or request.amount.amount_minor <= 0
            or any(line.quantity <= 0 or line.unit_price.currency != request.amount.currency for line in request.lines)
            or sum(line.quantity * line.unit_price.amount_minor for line in request.lines)
            != request.amount.amount_minor
        ):
            raise InvalidInput("Mock receipt lines must match the positive payment amount.")

        status = PaymentStatus(self._outcome)
        payment = ProviderPayment(
            provider_payment_id=provider_id, merchant_reference=request.merchant_reference,
            amount=request.amount, status=status,
            confirmation_url=f"https://payments.invalid/mock/{provider_id}" if status == PaymentStatus.PENDING else None,
            expires_at=request.expires_at,
        )
        self._requests[idempotency_key] = request
        self._payments[provider_id] = payment
        return payment

    async def get_payment(self, provider_payment_id: str) -> ProviderPayment:
        try:
            return self._payments[provider_payment_id]
        except KeyError as error:
            raise ProviderUnavailable("Mock payment is not available in this provider instance.") from error

    async def reconcile(
        self, operation: FinancialOperation, *, idempotency_key: str
    ) -> ReconciliationResult:
        if operation != FinancialOperation.CREATE_PAYMENT:
            return Unresolved()
        payment = self._payments.get(self._provider_id(idempotency_key))
        if payment is not None:
            return Found(payment)
        if idempotency_key in self._rejected_keys:
            return DefinitelyAbsent()
        return Unresolved()

    def set_status(self, provider_payment_id: str, status: PaymentStatus) -> None:
        """Simulate a terminal provider result in tests or a local demo."""
        payment = self._payments[provider_payment_id]
        if status == payment.status:
            return
        if payment.status != PaymentStatus.PENDING or status not in {
            PaymentStatus.SUCCEEDED, PaymentStatus.CANCELED, PaymentStatus.EXPIRED,
        }:
            raise InvalidTransition("Mock payment cannot move to this status.")
        self._payments[provider_payment_id] = replace(payment, status=status, confirmation_url=None)
