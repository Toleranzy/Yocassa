import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, replace
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.contracts import (
    Conflict, InvalidInput, InvalidTransition, JsonValue, RequestKey, TenantContext,
)
from app.db.models import (
    AllocationDTO, Money, OrderDTO, OrderEvent, OrderItemDTO, OrderStatus, ParticipantDTO, ParticipantStatus, Role,
)
from app.db.repository import Repository, UnitOfWork
from app.orders.access import get_chat_order, require_chat_member
from app.orders.commands import OrderEdit
from app.orders.editing import apply_edit
from app.orders.pricing import allocate_order
from app.orders.state_machine import require_transition


def _order_from_json(data: str) -> OrderDTO:
    snapshot = json.loads(data)
    return OrderDTO(
        id=UUID(snapshot["id"]), business_id=UUID(snapshot["business_id"]), chat_id=snapshot["chat_id"],
        status=OrderStatus(snapshot["status"]), version=snapshot["version"], total=Money(**snapshot["total"]),
        items=tuple(
            OrderItemDTO(
                id=UUID(item["id"]), catalog_item_id=UUID(item["catalog_item_id"]),
                beneficiary_id=item["beneficiary_id"], name_snapshot=item["name_snapshot"],
                unit_price_snapshot=Money(**item["unit_price_snapshot"]), quantity=item["quantity"],
                notes=item["notes"],
            )
            for item in snapshot["items"]
        ),
        participants=tuple(
            ParticipantDTO(
                user_id=participant["user_id"], display_name=participant["display_name"],
                status=ParticipantStatus(participant["status"]),
            )
            for participant in snapshot["participants"]
        ),
    )


async def _replay(
    transaction: UnitOfWork, ctx: TenantContext, operation: str, key: RequestKey, request: str
) -> OrderDTO | None:
    if not key.value.strip():
        raise InvalidInput("An order request key is required.")
    stored = await transaction.get_command_result(operation, key.value)
    if stored is None:
        return None
    if stored.actor_id != ctx.actor_id or stored.request_json != request:
        raise Conflict("Request key belongs to a different order command.")
    return _order_from_json(stored.result_json)


async def _record(
    transaction: UnitOfWork, ctx: TenantContext, operation: str, key: RequestKey,
    request: str, order: OrderDTO, previous: OrderDTO | None,
) -> None:
    previous_items = {str(item.id) for item in previous.items} if previous is not None else set()
    current_items = {str(item.id) for item in order.items}
    await transaction.append_event(
        OrderEvent(
            order_id=order.id, business_id=order.business_id, actor_id=ctx.actor_id, chat_id=order.chat_id,
            source="telegram", event_type=operation,
            payload={
                "command": json.loads(request), "version": order.version, "status": order.status,
                "previous_status": previous.status if previous is not None else None,
                "total_minor": order.total.amount_minor,
                "added_items": sorted(current_items - previous_items),
                "removed_items": sorted(previous_items - current_items),
            },
            occurred_at=datetime.now(timezone.utc),
        )
    )
    await transaction.save_command_result(
        operation, key.value, actor_id=ctx.actor_id, request_json=request,
        result_json=json.dumps(asdict(order), default=str),
    )


class OrderService:
    def __init__(self, repository: Repository) -> None:
        self._repository = repository

    async def create(self, ctx: TenantContext, *, key: RequestKey) -> OrderDTO:
        operation = "order.create"
        request = json.dumps({"chat_id": ctx.chat_id})
        async with self._repository.transaction(ctx.business_id) as transaction:
            await require_chat_member(transaction, ctx)
            cached = await _replay(transaction, ctx, operation, key, request)
            if cached is not None:
                return cached
            order = OrderDTO(
                id=uuid4(), business_id=ctx.business_id, chat_id=ctx.chat_id, status=OrderStatus.DRAFT,
                version=1, total=Money(0, await transaction.get_business_currency()),
            )
            await transaction.insert_order(order, created_by=ctx.actor_id)
            await _record(transaction, ctx, operation, key, request, order, None)
            return order

    async def get(self, ctx: TenantContext, order_id: UUID) -> OrderDTO:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            return await get_chat_order(transaction, ctx, order_id)

    async def get_active(self, ctx: TenantContext) -> OrderDTO | None:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            return await transaction.get_active_order(ctx.chat_id)

    async def get_current_or_latest(self, ctx: TenantContext) -> OrderDTO | None:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            return await transaction.get_active_order(ctx.chat_id) or await transaction.get_latest_order(ctx.chat_id)

    async def history(self, ctx: TenantContext, order_id: UUID) -> tuple[OrderEvent, ...]:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            await get_chat_order(transaction, ctx, order_id)
            return await transaction.get_order_events(order_id)

    async def allocations(self, ctx: TenantContext, order_id: UUID) -> tuple[AllocationDTO, ...]:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await require_chat_member(transaction, ctx)
            await get_chat_order(transaction, ctx, order_id)
            return await transaction.get_allocations(order_id)

    async def edit(
        self, ctx: TenantContext, order_id: UUID, edit: OrderEdit, *, expected_version: int, key: RequestKey
    ) -> OrderDTO:
        async def change(transaction: UnitOfWork, order: OrderDTO, role: Role) -> OrderDTO:
            require_transition(order.status, OrderStatus.COLLECTING)
            revised = await apply_edit(transaction, order, edit, actor_id=ctx.actor_id, role=role)
            return replace(revised, status=OrderStatus.COLLECTING)

        return await self._mutate(
            ctx, order_id, expected_version, key, "order.edit",
            {"edit": type(edit).__name__, "values": asdict(edit)}, change,
        )

    async def request_confirmation(
        self, ctx: TenantContext, order_id: UUID, *, expected_version: int, key: RequestKey
    ) -> OrderDTO:
        async def request(_transaction: UnitOfWork, order: OrderDTO, _role: Role) -> OrderDTO:
            require_transition(order.status, OrderStatus.AWAITING_CONFIRMATION)
            if not order.items:
                raise InvalidTransition("An empty order cannot be sent for confirmation.")
            return replace(order, status=OrderStatus.AWAITING_CONFIRMATION)

        return await self._mutate(
            ctx, order_id, expected_version, key, "order.request_confirmation", {}, request, manager=True,
        )

    async def confirm(
        self, ctx: TenantContext, order_id: UUID, *, expected_version: int, key: RequestKey,
        payer_by_beneficiary: Mapping[int, int] | None = None,
    ) -> OrderDTO:
        payers = dict(payer_by_beneficiary or {})
        if any(type(beneficiary) is not int or type(payer) is not int for beneficiary, payer in payers.items()):
            raise InvalidInput("Payer and beneficiary must be Telegram user IDs.")

        async def settle(transaction: UnitOfWork, order: OrderDTO, _role: Role) -> OrderDTO:
            require_transition(order.status, OrderStatus.CONFIRMED)
            allocations = allocate_order(order, payers)
            members = {allocation.payer_id for allocation in allocations} | {
                allocation.beneficiary_id for allocation in allocations
            }
            for member in sorted(members):
                await transaction.get_member_display_name(member)
            await transaction.insert_allocations(order, allocations)
            return replace(order, status=OrderStatus.CONFIRMED)

        return await self._mutate(
            ctx, order_id, expected_version, key, "order.confirm",
            {"payers": [[beneficiary, payer] for beneficiary, payer in sorted(payers.items())]},
            settle, manager=True,
        )

    async def reopen_for_edit(
        self, ctx: TenantContext, order_id: UUID, *, expected_version: int, key: RequestKey,
    ) -> OrderDTO:
        async def reopen(_transaction: UnitOfWork, order: OrderDTO, _role: Role) -> OrderDTO:
            if order.status != OrderStatus.AWAITING_CONFIRMATION:
                raise InvalidTransition("Only an order awaiting confirmation can return to editing.")
            return replace(order, status=OrderStatus.COLLECTING)

        return await self._mutate(
            ctx, order_id, expected_version, key, "order.reopen", {}, reopen, manager=True,
        )

    async def cancel_unpaid(
        self, ctx: TenantContext, order_id: UUID, *, expected_version: int, key: RequestKey
    ) -> OrderDTO:
        async def cancel(transaction: UnitOfWork, order: OrderDTO, _role: Role) -> OrderDTO:
            require_transition(order.status, OrderStatus.CANCELLED)
            if await transaction.has_order_payments(order.id):
                raise InvalidTransition("An invoiced order requires the payment correction workflow.")
            return replace(
                order, status=OrderStatus.CANCELLED,
                participants=tuple(
                    replace(participant, status=ParticipantStatus.CANCELLED) for participant in order.participants
                ),
            )

        return await self._mutate(
            ctx, order_id, expected_version, key, "order.cancel_unpaid", {}, cancel, manager=True,
        )

    async def cancel_after_correction(
        self, ctx: TenantContext, order_id: UUID, *, expected_version: int, key: RequestKey
    ) -> OrderDTO:
        async def cancel(transaction: UnitOfWork, order: OrderDTO, _role: Role) -> OrderDTO:
            if order.status == OrderStatus.CANCELLED or not await transaction.has_order_payments(order.id):
                raise InvalidTransition("Use the correction workflow only for an invoiced order.")
            if await transaction.refunds.order_requires_correction(order.id):
                raise InvalidTransition("Cancel pending invoices or finish refunds before closing this order.")
            return replace(
                order, status=OrderStatus.CANCELLED,
                participants=tuple(
                    participant if participant.status in (ParticipantStatus.REFUNDED, ParticipantStatus.PARTIALLY_REFUNDED)
                    else replace(participant, status=ParticipantStatus.CANCELLED)
                    for participant in order.participants
                ),
            )

        return await self._mutate(
            ctx, order_id, expected_version, key, "order.cancel_corrected", {}, cancel, manager=True,
        )

    async def revise_corrected(self, ctx: TenantContext, previous_id: UUID, *, key: RequestKey) -> OrderDTO:
        operation = "order.revise_corrected"
        request = json.dumps({"previous_order_id": str(previous_id)})
        async with self._repository.transaction(ctx.business_id) as transaction:
            await require_chat_member(transaction, ctx, manager=True)
            previous = await get_chat_order(transaction, ctx, previous_id)
            cached = await _replay(transaction, ctx, operation, key, request)
            if cached is not None:
                return cached
            if previous.status != OrderStatus.CANCELLED or not await transaction.has_order_payments(previous_id):
                raise InvalidTransition("Close the invoiced order before creating a revision.")
            if await transaction.refunds.order_requires_correction(previous_id):
                raise InvalidTransition("Finish payment corrections before creating a revision.")
            items = tuple(sorted((replace(item, id=uuid4()) for item in previous.items), key=lambda item: item.id))
            beneficiaries = {item.beneficiary_id for item in items}
            for beneficiary in sorted(beneficiaries):
                await transaction.get_member_display_name(beneficiary)
            order = replace(
                previous, id=uuid4(), version=1, items=items,
                status=OrderStatus.COLLECTING if items else OrderStatus.DRAFT,
                participants=tuple(
                    replace(participant, status=ParticipantStatus.PENDING)
                    for participant in previous.participants if participant.user_id in beneficiaries
                ),
            )
            await transaction.insert_order(order, created_by=ctx.actor_id)
            await transaction.link_revision(order.id, previous.id)
            await _record(transaction, ctx, operation, key, request, order, None)
            return order

    async def _mutate(
        self, ctx: TenantContext, order_id: UUID, expected_version: int, key: RequestKey,
        operation: str, args: dict[str, JsonValue],
        apply: Callable[[UnitOfWork, OrderDTO, Role], Awaitable[OrderDTO]], *, manager: bool = False,
    ) -> OrderDTO:
        if type(expected_version) is not int or not 1 <= expected_version < 2**63 - 1:
            raise InvalidInput("Expected version is outside the writable range.")
        request = json.dumps(
            {"order_id": str(order_id), "expected_version": expected_version, **args},
            default=str, sort_keys=True,
        )
        async with self._repository.transaction(ctx.business_id) as transaction:
            role = await require_chat_member(transaction, ctx, manager=manager)
            current = await get_chat_order(transaction, ctx, order_id)
            cached = await _replay(transaction, ctx, operation, key, request)
            if cached is not None:
                return cached
            if current.version != expected_version:
                raise Conflict("Order version has changed.")
            revised = replace(await apply(transaction, current, role), version=current.version + 1)
            await transaction.update_order(revised, expected_version=expected_version)
            await _record(transaction, ctx, operation, key, request, revised, current)
            return revised
