import asyncio
import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import cast
from uuid import UUID, uuid4

from app.contracts import Conflict, Forbidden, InvalidInput, InvalidTransition, NotFound, RequestKey, TenantContext
from app.db.models import AllocationDTO, Money, OrderEvent, Role
from app.db.payments import PaymentRecord
from app.db.refunds import RefundRecord
from app.db.repository import Repository, UnitOfWork
from app.orders.access import get_chat_order, require_chat_member
from app.payments.base import (
    CreateRefundRequest, DefinitelyAbsent, FinancialOperation, Found, OutcomeUnknown,
    PaymentCapability, PaymentStatus, ProviderRefund, ProviderUnavailable,
    RefundDTO, RefundProvider, RefundSplit, RefundStatus,
)
from app.payments.connections import PaymentConnections, select_provider
from app.payments.mock import MockPaymentProvider
from app.payments.service import apply_order_payment_status


_REQUEST = "refund.request"
_APPROVE = "refund.approve"
_PAID = {PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.REFUNDED}
_ACTIVE = {RefundStatus.SUBMITTING, RefundStatus.PENDING}


@dataclass(frozen=True)
class RefundDetails:
    refund: RefundDTO
    payer_name: str
    reason: str
    available: bool


async def _check_balance(
    transaction: UnitOfWork, payment: PaymentRecord, amounts: dict[UUID, int],
    *, actor_id: int, role: Role,
) -> None:
    invoice = payment.payment
    if invoice.status not in _PAID:
        raise InvalidTransition("A refund requires a settled invoice.")
    allocations = {a.id: a for a in await transaction.get_allocations(invoice.order_id)}
    if not amounts.keys() <= set(invoice.allocation_ids):
        raise NotFound("The refund split does not belong to this payment.")
    reserved = await transaction.refunds.reserved_amounts(invoice.id)
    for allocation_id, amount in amounts.items():
        allocation = allocations[allocation_id]
        if role == Role.PARTICIPANT and actor_id not in (invoice.payer_id, allocation.beneficiary_id):
            raise Forbidden("The actor cannot request a refund for this share.")
        if not 0 < amount <= allocation.amount.amount_minor - reserved.get(allocation_id, 0):
            raise Conflict("Refund exceeds the available balance of the selected share.")


async def _replay(
    transaction: UnitOfWork, ctx: TenantContext, operation: str, key: RequestKey, payload: str,
) -> UUID | None:
    if not key.value.strip():
        raise InvalidInput("A refund request key is required.")
    saved = await transaction.get_command_result(operation, key.value)
    if saved is None:
        return None
    if saved.actor_id != ctx.actor_id or saved.request_json != payload:
        raise Conflict("The request key belongs to a different refund operation.")
    return UUID(json.loads(saved.result_json))


async def _save_command(
    transaction: UnitOfWork, ctx: TenantContext, operation: str, key: RequestKey, payload: str, refund_id: UUID,
) -> None:
    await transaction.save_command_result(
        operation, key.value, actor_id=ctx.actor_id,
        request_json=payload, result_json=json.dumps(str(refund_id)),
    )


class RefundService:
    def __init__(
        self, repository: Repository, provider: RefundProvider | PaymentConnections, *, timeout: float = 25,
    ) -> None:
        self._repository = repository
        self._provider = provider
        self._timeout = timeout

    async def refundable_splits(self, ctx: TenantContext, payment_id: UUID) -> tuple[tuple[AllocationDTO, Money], ...]:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            payment = (await transaction.payments.get(payment_id)).payment
            await get_chat_order(transaction, ctx, payment.order_id)
            if payment.payer_id != ctx.actor_id:
                raise Forbidden("Only the original payer can open this refund form.")
            if payment.mode == "mcp":
                raise ProviderUnavailable("This MCP connection does not support creating refunds.")
            if payment.status not in _PAID:
                raise InvalidTransition("A refund requires a settled invoice.")
            allocations = await transaction.get_allocations(payment.order_id)
            reserved = await transaction.refunds.reserved_amounts(payment_id)
            return tuple(
                (a, Money(a.amount.amount_minor - reserved.get(a.id, 0), a.amount.currency))
                for a in allocations if a.id in payment.allocation_ids and a.amount.amount_minor > reserved.get(a.id, 0)
            )

    async def pending_in_chat(self, ctx: TenantContext) -> tuple[UUID, ...]:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx, manager=True)
            return await transaction.refunds.pending_in_chat(ctx.chat_id)

    async def details(self, ctx: TenantContext, refund_id: UUID, *, manager: bool = False) -> RefundDetails:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            record, payment = await self._read(transaction, ctx, refund_id, manager=manager)
            order = await get_chat_order(transaction, ctx, payment.payment.order_id)
            payer_id = payment.payment.payer_id
            names = await transaction.list_member_names()
            fallback = next((person.display_name for person in order.participants if person.user_id == payer_id), "Плательщик")
            return RefundDetails(record.refund, names.get(payer_id, fallback), record.reason, payment.payment.mode == "mock")

    async def decline_refund(self, ctx: TenantContext, refund_id: UUID) -> RefundDTO:
        async with self._repository.transaction(ctx.business_id) as transaction:
            record, payment = await self._read(transaction, ctx, refund_id, manager=True)
            if record.refund.status == RefundStatus.AWAITING_APPROVAL:
                await transaction.refunds.decline(refund_id)
                await transaction.append_event(OrderEvent(
                    payment.payment.order_id, ctx.business_id, ctx.actor_id, ctx.chat_id,
                    "telegram", "refund.declined", {"refund_id": str(refund_id)}, datetime.now(timezone.utc),
                ))
                return (await transaction.refunds.get(refund_id)).refund
            if record.refund.status != RefundStatus.FAILED:
                raise Conflict("The refund has already been processed.")
            return record.refund

    async def request_refund(
        self, ctx: TenantContext, payment_id: UUID, splits: tuple[RefundSplit, ...],
        *, reason: str, key: RequestKey,
    ) -> RefundDTO:
        reason = reason.strip()
        amounts = {split.allocation_id: split.amount.amount_minor for split in splits}
        if not amounts or len(amounts) != len(splits) or not 1 <= len(reason) <= 500:
            raise InvalidInput("Specify distinct refund splits and a reason.")
        payload = json.dumps([
            str(payment_id), reason, sorted((str(split.allocation_id), asdict(split.amount)) for split in splits),
        ])
        async with self._repository.transaction(ctx.business_id) as transaction:
            role = await require_chat_member(transaction, ctx)
            payment = await transaction.payments.get(payment_id)
            await get_chat_order(transaction, ctx, payment.payment.order_id)
            cached = await _replay(transaction, ctx, _REQUEST, key, payload)
            if cached is not None:
                return (await transaction.refunds.get(cached)).refund
            if any(split.amount.currency != payment.payment.amount.currency for split in splits):
                raise InvalidInput("Refund currency does not match the invoice.")
            await _check_balance(transaction, payment, amounts, actor_id=ctx.actor_id, role=role)
            refund_id = uuid4()
            await transaction.refunds.request(
                refund_id, payment_id, payment.payment.order_id, ctx.actor_id, reason, splits,
            )
            await _save_command(transaction, ctx, _REQUEST, key, payload, refund_id)
            return (await transaction.refunds.get(refund_id)).refund

    async def _read(
        self, transaction: UnitOfWork, ctx: TenantContext, refund_id: UUID, *, manager: bool = False,
    ) -> tuple[RefundRecord, PaymentRecord]:
        role = await require_chat_member(transaction, ctx, manager=manager)
        record = await transaction.refunds.get(refund_id)
        payment = await transaction.payments.get(record.refund.payment_id)
        await get_chat_order(transaction, ctx, payment.payment.order_id)
        if role == Role.PARTICIPANT and ctx.actor_id not in (record.requested_by, payment.payment.payer_id):
            raise Forbidden("The actor cannot access this refund.")
        return record, payment

    async def get_refund(self, ctx: TenantContext, refund_id: UUID) -> RefundDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            record, _ = await self._read(transaction, ctx, refund_id)
            return record.refund

    def _connection(self, payment: PaymentRecord) -> tuple[RefundProvider, str]:
        if payment.payment.provider_payment_id is None:
            raise ProviderUnavailable("The original payment connection is unavailable.")
        provider = select_provider(self._provider, payment.payment.mode, payment.connection_ref)
        if isinstance(provider, MockPaymentProvider):
            provider.restore_payment(payment.payment)
        return cast(RefundProvider, provider), payment.payment.provider_payment_id

    async def approve_refund(self, ctx: TenantContext, refund_id: UUID, *, key: RequestKey) -> RefundDTO:
        payload = json.dumps(str(refund_id))
        async with self._repository.transaction(ctx.business_id) as transaction:
            record, payment = await self._read(transaction, ctx, refund_id, manager=True)
            cached = await _replay(transaction, ctx, _APPROVE, key, payload)
            if cached is not None or record.refund.status != RefundStatus.AWAITING_APPROVAL:
                return record.refund
            provider, provider_id = self._connection(payment)
            if provider.mode == "mcp":
                raise ProviderUnavailable("YooKassa MCP does not support creating refunds.")
            amounts = await transaction.refunds.requested_amounts(refund_id)
            await _check_balance(transaction, payment, amounts, actor_id=ctx.actor_id, role=Role.MANAGER)
            request = CreateRefundRequest(refund_id, provider_id, record.refund.amount, record.reason)
            provider_key = f"refund:{refund_id}"
            await transaction.refunds.reserve(
                refund_id, ctx.actor_id, provider_key, json.dumps(asdict(request), default=str),
            )
            await _save_command(transaction, ctx, _APPROVE, key, payload, refund_id)
            await apply_order_payment_status(transaction, await transaction.get_order(payment.payment.order_id))

        try:
            async with asyncio.timeout(self._timeout):
                if PaymentCapability.REFUND not in await provider.capabilities():
                    raise ProviderUnavailable("This provider cannot create a refund.")
                observed = await provider.refund(request, idempotency_key=provider_key)
        except ProviderUnavailable:
            await self._record(ctx, refund_id, None)
            raise
        except asyncio.CancelledError:
            await self._mark_unknown(ctx, refund_id)
            raise
        except Exception as error:
            await self._mark_unknown(ctx, refund_id)
            raise OutcomeUnknown("The refund needs reconciliation.") from error
        await self._record(ctx, refund_id, observed)
        return await self.get_refund(ctx, refund_id)

    async def refresh_refund(self, ctx: TenantContext, refund_id: UUID) -> RefundDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            record, payment = await self._read(transaction, ctx, refund_id)
        if record.refund.status not in _ACTIVE:
            return record.refund
        provider, _ = self._connection(payment)
        try:
            async with asyncio.timeout(self._timeout):
                capabilities = await provider.capabilities()
                if record.refund.provider_refund_id and PaymentCapability.GET_REFUND in capabilities:
                    result = Found(await provider.get_refund(record.refund.provider_refund_id))
                elif record.key and PaymentCapability.RECONCILE_REFUND in capabilities:
                    result = await provider.reconcile(FinancialOperation.REFUND, idempotency_key=record.key)
                else:
                    raise OutcomeUnknown("The provider cannot reconcile this refund.")
        except (TimeoutError, ProviderUnavailable) as error:
            raise OutcomeUnknown("The provider could not verify the refund.") from error
        if isinstance(result, Found) and isinstance(result.result, ProviderRefund):
            await self._record(ctx, refund_id, result.result)
        elif isinstance(result, DefinitelyAbsent) and record.refund.status == RefundStatus.SUBMITTING:
            await self._record(ctx, refund_id, None)
        else:
            raise OutcomeUnknown("The refund still needs reconciliation.")
        return await self.get_refund(ctx, refund_id)

    async def _mark_unknown(self, ctx: TenantContext, refund_id: UUID) -> None:
        async with self._repository.transaction(ctx.business_id) as transaction:
            await transaction.refunds.mark_unknown(refund_id)

    async def _record(self, ctx: TenantContext, refund_id: UUID, observed: ProviderRefund | None) -> None:
        try:
            async with self._repository.transaction(ctx.business_id) as transaction:
                record = await transaction.refunds.get(refund_id)
                refund = record.refund
                payment = (await transaction.payments.get(refund.payment_id)).payment
                if refund.status not in _ACTIVE:
                    return
                if observed is not None and (
                    not isinstance(observed, ProviderRefund)
                    or observed.merchant_reference != refund.id or observed.amount != refund.amount
                    or observed.provider_payment_id != payment.provider_payment_id or not observed.provider_refund_id
                    or refund.provider_refund_id not in (None, observed.provider_refund_id)
                    or observed.status not in (RefundStatus.PENDING, RefundStatus.SUCCEEDED, RefundStatus.FAILED)
                ):
                    raise OutcomeUnknown("The provider response does not match the refund.")
                status = observed.status if observed is not None else RefundStatus.FAILED
                if refund.status == status or (observed is None and refund.status != RefundStatus.SUBMITTING):
                    return
                await transaction.refunds.record_response(refund_id, observed)
                if status == RefundStatus.SUCCEEDED:
                    await transaction.refunds.update_payment_total(payment.id)
                order = await transaction.get_order(payment.order_id)
                await apply_order_payment_status(transaction, order)
                await transaction.append_event(OrderEvent(
                    order.id, ctx.business_id, refund.approved_by or ctx.actor_id, order.chat_id,
                    "system", "refund.status",
                    {"refund_id": str(refund_id), "status": status, "amount_minor": refund.amount.amount_minor},
                    datetime.now(timezone.utc),
                ))
        except (OutcomeUnknown, sqlite3.Error) as error:
            await self._mark_unknown(ctx, refund_id)
            raise OutcomeUnknown("The refund result could not be recorded.") from error
