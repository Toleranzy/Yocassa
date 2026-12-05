import asyncio
import json
import sqlite3
from dataclasses import asdict, replace
from datetime import datetime, timezone
from typing import cast
from uuid import UUID, uuid4

from app.contracts import Conflict, Forbidden, InvalidInput, InvalidTransition, NotFound, RequestKey, TenantContext
from app.db.models import AllocationDTO, Money, OrderDTO, OrderEvent, OrderStatus, ParticipantStatus, Role
from app.db.payments import PaymentRecord
from app.db.repository import Repository, UnitOfWork
from app.orders.access import get_chat_order, require_chat_member
from app.payments.base import (
    CancellablePaymentProvider,
    CreatePaymentRequest,
    DefinitelyAbsent,
    FinancialOperation,
    Found,
    OutcomeUnknown,
    PaymentCapability,
    PaymentDTO,
    PaymentProvider,
    PaymentStatus,
    ProviderPayment,
    ProviderUnavailable,
    ReceiptLine,
)
from app.payments.connections import PaymentConnections, select_provider
from app.payments.mock import MockPaymentProvider


_ISSUE_OPERATION = "payment.issue"
_CAN_INVOICE = {OrderStatus.CONFIRMED, OrderStatus.PARTIALLY_PAID}
_OBSERVED_STATUSES = {PaymentStatus.PENDING, PaymentStatus.SUCCEEDED, PaymentStatus.CANCELED, PaymentStatus.EXPIRED}


def _invoice_request(payment: PaymentDTO, order: OrderDTO, allocations: tuple[AllocationDTO, ...]) -> CreatePaymentRequest:
    items = {item.id: item for item in order.items}
    lines = tuple(
        ReceiptLine(
            name=items[allocation.order_item_id].name_snapshot,
            unit_price=items[allocation.order_item_id].unit_price_snapshot,
            quantity=allocation.quantity,
        )
        for allocation in allocations
    )
    if any(line.unit_price.currency != payment.amount.currency for line in lines) or sum(
        line.quantity * line.unit_price.amount_minor for line in lines
    ) != payment.amount.amount_minor:
        raise InvalidInput("Receipt lines do not match the reserved amount.")
    return CreatePaymentRequest(payment.id, payment.amount, f"Заказ {order.id}", lines)


def _request_from_json(payload: str) -> CreatePaymentRequest:
    stored = json.loads(payload)
    return CreatePaymentRequest(
        merchant_reference=UUID(stored["merchant_reference"]), amount=Money(**stored["amount"]),
        description=stored["description"],
        lines=tuple(
            ReceiptLine(line["name"], Money(**line["unit_price"]), line["quantity"]) for line in stored["lines"]
        ),
        expires_at=datetime.fromisoformat(stored["expires_at"]) if stored["expires_at"] else None,
    )


async def _read_payment(
    transaction: UnitOfWork, ctx: TenantContext, payment_id: UUID, *, payer_only: bool = False
) -> PaymentRecord:
    role = await require_chat_member(transaction, ctx)
    record = await transaction.payments.get(payment_id)
    await get_chat_order(transaction, ctx, record.payment.order_id)
    if ctx.actor_id != record.payment.payer_id and (payer_only or role == Role.PARTICIPANT):
        raise Forbidden("The actor cannot access this payment.")
    return record


def _visible_payment(payment: PaymentDTO, actor_id: int) -> PaymentDTO:
    return payment if actor_id == payment.payer_id else replace(payment, confirmation_url=None)


async def apply_order_payment_status(transaction: UnitOfWork, order: OrderDTO) -> None:
    balances = {balance.beneficiary_id: balance for balance in await transaction.payments.beneficiary_totals(order.id)}
    paid = sum(balance.paid_minor for balance in balances.values())
    if paid > order.total.amount_minor:
        raise OutcomeUnknown("Recorded payments exceed the order's confirmed amount.")
    status = order.status
    if order.status == OrderStatus.CANCELLED:
        return
    if paid and paid == order.total.amount_minor:
        status = OrderStatus.PAID
    elif paid:
        status = OrderStatus.PARTIALLY_PAID

    participants = []
    for participant in order.participants:
        balance = balances.get(participant.user_id)
        if balance is None or participant.status == ParticipantStatus.CANCELLED:
            participants.append(participant)
            continue
        if balance.refund_pending:
            participant_status = ParticipantStatus.REFUND_PENDING
        elif balance.refunded_minor:
            participant_status = (
                ParticipantStatus.REFUNDED
                if balance.refunded_minor == balance.due_minor
                else ParticipantStatus.PARTIALLY_REFUNDED
            )
        elif status == OrderStatus.PAID or (balance.paid_minor > 0 and balance.paid_minor == balance.due_minor):
            participant_status = ParticipantStatus.PAID
        elif balance.paid_minor:
            participant_status = ParticipantStatus.PARTIALLY_PAID
        elif balance.has_invoice:
            participant_status = ParticipantStatus.INVOICED
        else:
            participant_status = ParticipantStatus.PENDING
        participants.append(replace(participant, status=participant_status))

    if status != order.status or tuple(participants) != order.participants:
        await transaction.update_order(
            replace(order, status=status, participants=tuple(participants), version=order.version + 1),
            expected_version=order.version,
        )


class PaymentService:
    def __init__(
        self, repository: Repository, provider: PaymentProvider | PaymentConnections, *, timeout: float = 25,
    ) -> None:
        self._repository = repository
        self._provider = provider
        self._timeout = timeout

    async def issue_invoice(
        self, ctx: TenantContext, order_id: UUID, allocation_ids: tuple[UUID, ...],
        *, expected_version: int, key: RequestKey,
    ) -> PaymentDTO:
        selection = tuple(sorted(set(allocation_ids)))
        if not selection or len(selection) != len(allocation_ids):
            raise InvalidInput("Select one or more distinct allocations.")
        if not key.value.strip() or type(expected_version) is not int or expected_version < 1:
            raise InvalidInput("An invoice request key and positive order version are required.")
        request_json = json.dumps(
            {"order_id": str(order_id), "allocation_ids": [str(aid) for aid in selection], "version": expected_version}
        )

        async with self._repository.transaction(ctx.business_id) as transaction:
            await require_chat_member(transaction, ctx)
            order = await get_chat_order(transaction, ctx, order_id)
            saved = await transaction.get_command_result(_ISSUE_OPERATION, key.value)
            if saved is not None:
                if saved.actor_id != ctx.actor_id or saved.request_json != request_json:
                    raise Conflict("Request key belongs to a different invoice.")
                payment_id = UUID(json.loads(saved.result_json))
                record = await _read_payment(transaction, ctx, payment_id, payer_only=True)
            else:
                record = await self._reserve(transaction, ctx, order, selection, expected_version)
                await transaction.save_command_result(
                    _ISSUE_OPERATION, key.value, actor_id=ctx.actor_id,
                    request_json=request_json, result_json=json.dumps(str(record.payment.id)),
                )

        if record.attempt_state == "prepared":
            return await self._submit(ctx, record.payment.id)
        return record.payment

    async def _reserve(
        self, transaction: UnitOfWork, ctx: TenantContext, order: OrderDTO,
        selection: tuple[UUID, ...], expected_version: int,
    ) -> PaymentRecord:
        if order.status not in _CAN_INVOICE and order.status != OrderStatus.PAID:
            raise InvalidTransition("An invoice requires a confirmed order.")
        available = {allocation.id: allocation for allocation in await transaction.get_allocations(order.id)}
        if not all(aid in available for aid in selection):
            raise NotFound("One or more allocations are outside this order.")
        chosen = tuple(available[aid] for aid in selection)
        if any(allocation.payer_id != ctx.actor_id for allocation in chosen):
            raise Forbidden("Only the assigned payer can invoice these allocations.")

        live = await transaction.payments.live_allocations(order.id)
        existing_ids = {live[aid] for aid in selection if aid in live}
        if existing_ids:
            if len(existing_ids) == 1:
                existing = await transaction.payments.get(next(iter(existing_ids)))
                if existing.payment.allocation_ids == selection and existing.payment.payer_id == ctx.actor_id:
                    return existing
            raise Conflict("The selected allocations overlap an existing invoice.")
        if order.status not in _CAN_INVOICE:
            raise InvalidTransition("The order is already paid.")
        if order.version != expected_version:
            raise Conflict("Order version has changed.")
        mode, connection_ref = await transaction.get_payment_configuration()
        provider = select_provider(self._provider, mode, connection_ref)

        amount = Money(sum(allocation.amount.amount_minor for allocation in chosen), order.total.currency)
        if amount.amount_minor == 0:
            raise InvalidInput("No invoice is needed for a zero payment.")
        payment = PaymentDTO(
            id=uuid4(), order_id=order.id, payer_id=ctx.actor_id, allocation_ids=selection,
            mode=provider.mode, status=PaymentStatus.CREATING, amount=amount,
        )
        request = _invoice_request(payment, order, chosen)
        request_json = json.dumps(asdict(request), default=str)
        await transaction.payments.prepare(
            payment, connection_ref=provider.connection_ref,
            idempotency_key=f"invoice:{payment.id}", request_json=request_json,
        )
        return await transaction.payments.get(payment.id)

    async def get_payment(self, ctx: TenantContext, payment_id: UUID) -> PaymentDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            record = await _read_payment(transaction, ctx, payment_id)
        return _visible_payment(record.payment, ctx.actor_id)

    async def current_invoice(self, ctx: TenantContext, order_id: UUID) -> PaymentDTO | None:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            await get_chat_order(transaction, ctx, order_id)
            allocations = await transaction.get_allocations(order_id)
            selection = tuple(sorted(a.id for a in allocations if a.payer_id == ctx.actor_id))
            live = await transaction.payments.live_allocations(order_id)
            ids = {live.get(allocation_id) for allocation_id in selection}
            if len(ids) != 1 or None in ids:
                return None
            record = await _read_payment(transaction, ctx, next(iter(ids)), payer_only=True)
            return record.payment if record.payment.allocation_ids == selection else None

    async def refresh_payment(self, ctx: TenantContext, payment_id: UUID) -> PaymentDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            record = await _read_payment(transaction, ctx, payment_id)
        payment = record.payment
        if payment.status not in (PaymentStatus.CREATING, PaymentStatus.PENDING):
            return _visible_payment(payment, ctx.actor_id)
        if record.attempt_state == "prepared":
            if ctx.actor_id != payment.payer_id:
                return _visible_payment(payment, ctx.actor_id)
            return await self._submit(ctx, payment_id)

        await self._reconcile_observation(ctx.business_id, record)
        return await self.get_payment(ctx, payment_id)

    async def reconcile_mcp_payment(self, business_id: UUID, payment_id: UUID) -> None:
        """Poll an existing MCP attempt from the internal worker without submitting it."""
        async with self._repository.transaction(business_id, write=False) as transaction:
            record = await transaction.payments.get(payment_id)
        if (
            record.payment.mode == "mcp"
            and record.payment.status in (PaymentStatus.CREATING, PaymentStatus.PENDING)
            and record.attempt_state in ("in_flight", "unknown", "resolved")
        ):
            await self._reconcile_observation(business_id, record)

    async def _reconcile_observation(self, business_id: UUID, record: PaymentRecord) -> None:
        payment = record.payment
        provider = self._provider_for(record)
        try:
            async with asyncio.timeout(self._timeout):
                capabilities = await provider.capabilities()
                if payment.provider_payment_id is not None and PaymentCapability.GET_PAYMENT in capabilities:
                    result = Found(await provider.get_payment(payment.provider_payment_id))
                elif PaymentCapability.RECONCILE_PAYMENT in capabilities:
                    result = await provider.reconcile(
                        FinancialOperation.CREATE_PAYMENT, idempotency_key=record.idempotency_key,
                    )
                else:
                    raise OutcomeUnknown("The provider cannot verify this invoice.")
        except (TimeoutError, ProviderUnavailable) as error:
            raise OutcomeUnknown("The provider could not verify this invoice.") from error
        if isinstance(result, DefinitelyAbsent) and payment.status == PaymentStatus.CREATING:
            await self._reject(business_id, payment.id)
        elif isinstance(result, Found) and isinstance(result.result, ProviderPayment):
            await self._record_observation(business_id, payment.id, result.result)
        else:
            raise OutcomeUnknown("The invoice still requires reconciliation.")

    async def simulate_mock_payment(self, ctx: TenantContext, payment_id: UUID) -> PaymentDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            record = await _read_payment(transaction, ctx, payment_id, payer_only=True)
        if record.payment.mode != "mock":
            raise Forbidden("Only mock payments can be simulated.")
        if record.payment.status == PaymentStatus.PENDING and record.payment.provider_payment_id:
            provider = self._provider_for(record)
            if not isinstance(provider, MockPaymentProvider):
                raise ProviderUnavailable("The simulated payment provider is unavailable.")
            try:
                provider.set_status(record.payment.provider_payment_id, PaymentStatus.SUCCEEDED)
            except KeyError:
                raise OutcomeUnknown("The mock invoice could not be restored.") from None
        return await self.refresh_payment(ctx, payment_id)

    async def cancel_invoice(self, ctx: TenantContext, payment_id: UUID) -> PaymentDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx, manager=True)
            record = await _read_payment(transaction, ctx, payment_id)
        if record.payment.status == PaymentStatus.CREATING:
            raise OutcomeUnknown("Reconcile invoice creation before cancelling.")
        if record.payment.status in (PaymentStatus.CANCELED, PaymentStatus.EXPIRED):
            return _visible_payment(record.payment, ctx.actor_id)
        if record.payment.status != PaymentStatus.PENDING:
            raise InvalidTransition("A settled invoice must use the refund workflow.")
        provider = self._provider_for(record)
        # A previous cancellation may have succeeded despite a lost response.
        payment = await self.refresh_payment(ctx, payment_id)
        if payment.status in (PaymentStatus.CANCELED, PaymentStatus.EXPIRED):
            return payment
        if payment.status != PaymentStatus.PENDING or not payment.provider_payment_id:
            raise InvalidTransition("A settled invoice must use the refund workflow.")
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx, manager=True)
        try:
            async with asyncio.timeout(self._timeout):
                if PaymentCapability.CANCEL_PAYMENT not in await provider.capabilities():
                    raise ProviderUnavailable("This provider cannot cancel an invoice.")
                observation = await cast(CancellablePaymentProvider, provider).cancel_payment(payment.provider_payment_id)
        except TimeoutError:
            raise OutcomeUnknown("Check the provider status before repeating cancellation.") from None
        await self._record_observation(ctx.business_id, payment_id, observation)
        return await self.get_payment(ctx, payment_id)

    def _provider_for(self, record: PaymentRecord) -> PaymentProvider:
        provider = select_provider(self._provider, record.payment.mode, record.connection_ref)
        if isinstance(provider, MockPaymentProvider):
            provider.restore_payment(record.payment)
        return provider

    async def _submit(self, ctx: TenantContext, payment_id: UUID) -> PaymentDTO:
        async with self._repository.transaction(ctx.business_id) as transaction:
            record = await _read_payment(transaction, ctx, payment_id, payer_only=True)
            provider = self._provider_for(record)
            if not await transaction.payments.claim(payment_id):
                return record.payment
            if record.request_json is None:
                raise OutcomeUnknown("The prepared invoice payload is unavailable.")
            request = _request_from_json(record.request_json)

        try:
            async with asyncio.timeout(self._timeout):
                if PaymentCapability.CREATE_PAYMENT not in await provider.capabilities():
                    raise ProviderUnavailable("This provider cannot create a payment.")
                observed = await provider.create_payment(request, idempotency_key=record.idempotency_key)
        except ProviderUnavailable:
            await self._reject(ctx.business_id, payment_id)
            raise
        except asyncio.CancelledError:
            await self._mark_unknown(ctx.business_id, payment_id)
            raise
        except Exception as error:
            await self._mark_unknown(ctx.business_id, payment_id)
            raise OutcomeUnknown("Invoice submission requires reconciliation.") from error

        await self._record_observation(ctx.business_id, payment_id, observed)
        return await self.get_payment(ctx, payment_id)

    async def _mark_unknown(self, business_id: UUID, payment_id: UUID) -> None:
        async with self._repository.transaction(business_id) as transaction:
            await transaction.payments.mark_unknown(payment_id)

    async def _reject(self, business_id: UUID, payment_id: UUID) -> None:
        async with self._repository.transaction(business_id) as transaction:
            record = await transaction.payments.get(payment_id)
            if record.payment.status == PaymentStatus.CREATING:
                await transaction.payments.record_rejection(payment_id)
                await self._event(transaction, business_id, record.payment, PaymentStatus.CANCELED)

    async def _record_observation(self, business_id: UUID, payment_id: UUID, observed: ProviderPayment) -> None:
        try:
            async with self._repository.transaction(business_id) as transaction:
                record = await transaction.payments.get(payment_id)
                payment = record.payment
                if (
                    not isinstance(observed, ProviderPayment)
                    or observed.merchant_reference != payment.id or observed.amount != payment.amount
                    or not isinstance(observed.provider_payment_id, str) or not observed.provider_payment_id.strip()
                    or not isinstance(observed.status, PaymentStatus) or observed.status not in _OBSERVED_STATUSES
                    or payment.provider_payment_id not in (None, observed.provider_payment_id)
                    or (observed.confirmation_url is not None and not isinstance(observed.confirmation_url, str))
                    or (
                        observed.expires_at is not None
                        and (not isinstance(observed.expires_at, datetime) or observed.expires_at.utcoffset() is None)
                    )
                ):
                    raise OutcomeUnknown("Provider response does not match the reserved invoice.")
                if payment.status not in (PaymentStatus.CREATING, PaymentStatus.PENDING):
                    return
                if observed.status == PaymentStatus.PENDING and observed.confirmation_url is None:
                    observed = replace(observed, confirmation_url=payment.confirmation_url)
                if (
                    payment.status == observed.status and payment.confirmation_url == observed.confirmation_url
                    and payment.expires_at == observed.expires_at
                ):
                    return
                await transaction.payments.record_response(payment_id, observed)
                order = await transaction.get_order(payment.order_id)
                await apply_order_payment_status(transaction, order)
                if payment.status != observed.status:
                    await self._event(transaction, business_id, payment, observed.status)
        except (OutcomeUnknown, sqlite3.Error) as error:
            await self._mark_unknown(business_id, payment_id)
            raise OutcomeUnknown("The invoice result could not be recorded and needs reconciliation.") from error

    @staticmethod
    async def _event(
        transaction: UnitOfWork, business_id: UUID, payment: PaymentDTO, status: PaymentStatus
    ) -> None:
        order = await transaction.get_order(payment.order_id)
        await transaction.append_event(
            OrderEvent(
                order_id=order.id, business_id=business_id, actor_id=payment.payer_id, chat_id=order.chat_id,
                source="system", event_type="payment.status",
                payload={
                    "payment_id": str(payment.id), "previous_status": payment.status,
                    "status": status, "amount_minor": payment.amount.amount_minor,
                },
                occurred_at=datetime.now(timezone.utc),
            )
        )
