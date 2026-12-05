from dataclasses import replace
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from app.contracts import Conflict, InvalidInput, InvalidTransition
from app.payments.base import (
    CreatePaymentRequest,
    CreateRefundRequest,
    DefinitelyAbsent,
    FinancialOperation,
    Found,
    PaymentCapability,
    PaymentDTO,
    PaymentStatus,
    ProviderPayment,
    ProviderRefund,
    ProviderUnavailable,
    ReconciliationResult,
    RefundStatus,
    Unresolved,
)


class MockPaymentProvider:
    """Process-local test ledger. Links use the reserved .invalid domain."""

    mode: Literal["mock"] = "mock"
    connection_ref = "local-mock"

    def __init__(
        self, *, outcome: Literal["pending", "succeeded", "canceled", "unavailable"] = "pending",
        refund_outcome: Literal["pending", "succeeded", "failed"] = "succeeded",
    ) -> None:
        self._outcome = outcome
        self._requests: dict[str, CreatePaymentRequest] = {}
        self._payments: dict[str, ProviderPayment] = {}
        self._rejected_keys: set[str] = set()
        self._refund_outcome = RefundStatus(refund_outcome)
        self._refund_requests: dict[str, CreateRefundRequest] = {}
        self._refunds: dict[str, ProviderRefund] = {}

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

    def restore_payment(self, payment: PaymentDTO) -> None:
        """Recover an observed mock result from the application's durable record."""
        provider_id = payment.provider_payment_id
        if (
            payment.mode != "mock" or provider_id != self._provider_id(f"invoice:{payment.id}")
            or payment.status == PaymentStatus.CREATING
        ):
            return
        status = payment.status
        if status in {PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.REFUNDED}:
            status = PaymentStatus.SUCCEEDED
        restored = ProviderPayment(
            provider_id, payment.id, payment.amount, status, payment.confirmation_url, payment.expires_at,
        )
        if status == PaymentStatus.PENDING:
            self._payments.setdefault(provider_id, restored)
        else:
            self._payments[provider_id] = restored

    async def reconcile(
        self, operation: FinancialOperation, *, idempotency_key: str
    ) -> ReconciliationResult:
        if operation == FinancialOperation.REFUND:
            refund = self._refunds.get(self._refund_id(idempotency_key))
            return Found(refund) if refund is not None else Unresolved()
        payment = self._payments.get(self._provider_id(idempotency_key))
        if payment is not None:
            return Found(payment)
        if idempotency_key in self._rejected_keys:
            return DefinitelyAbsent()
        return Unresolved()

    async def cancel_payment(self, provider_payment_id: str) -> ProviderPayment:
        payment = await self.get_payment(provider_payment_id)
        if payment.status == PaymentStatus.PENDING:
            self.set_status(provider_payment_id, PaymentStatus.CANCELED)
        return await self.get_payment(provider_payment_id)

    @staticmethod
    def _refund_id(key: str) -> str:
        return f"mock_refund_{uuid5(NAMESPACE_URL, f'yocassa-mock-refund:{key}').hex}"

    async def refund(self, request: CreateRefundRequest, *, idempotency_key: str) -> ProviderRefund:
        refund_id = self._refund_id(idempotency_key)
        previous = self._refund_requests.get(idempotency_key)
        if previous is not None:
            if previous != request:
                raise Conflict("Provider refund key already has a different request.")
            return self._refunds[refund_id]
        payment = await self.get_payment(request.provider_payment_id)
        reserved = sum(
            refund.amount.amount_minor for refund in self._refunds.values()
            if refund.provider_payment_id == payment.provider_payment_id and refund.status != RefundStatus.FAILED
        )
        if (
            payment.status != PaymentStatus.SUCCEEDED or request.amount.currency != payment.amount.currency
            or not 0 < request.amount.amount_minor <= payment.amount.amount_minor - reserved
        ):
            raise ProviderUnavailable("The mock refund exceeds the refundable balance.")
        refund = ProviderRefund(
            refund_id, request.merchant_reference, payment.provider_payment_id, request.amount, self._refund_outcome,
        )
        self._refund_requests[idempotency_key] = request
        self._refunds[refund_id] = refund
        return refund

    async def get_refund(self, provider_refund_id: str) -> ProviderRefund:
        try:
            return self._refunds[provider_refund_id]
        except KeyError:
            raise ProviderUnavailable("Mock refund is not available in this provider instance.") from None

    def set_refund_status(self, provider_refund_id: str, status: RefundStatus) -> None:
        refund = self._refunds[provider_refund_id]
        if refund.status == status:
            return
        if refund.status != RefundStatus.PENDING or status not in {RefundStatus.SUCCEEDED, RefundStatus.FAILED}:
            raise InvalidTransition("Mock refund cannot move to this status.")
        self._refunds[provider_refund_id] = replace(refund, status=status)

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
