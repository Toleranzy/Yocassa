import asyncio
import sqlite3
from dataclasses import replace
from uuid import UUID

import aiosqlite
import pytest
import pytest_asyncio

from app.contracts import Conflict, Forbidden, InvalidInput, InvalidTransition, NotFound, RequestKey, TenantContext
from app.db.models import Money, OrderDTO, OrderStatus, ParticipantStatus
from app.db.repository import Repository
from app.orders.commands import AddItem, ChangeItem, RemoveItem, RemoveParticipant, TransferItem
from app.orders.pricing import split_minor
from app.orders.service import OrderService


BUSINESS = UUID(int=1)
OTHER_BUSINESS = UUID(int=2)
OWNER = TenantContext(BUSINESS, 101, -1001)
ALICE = replace(OWNER, actor_id=102)
BOB = replace(OWNER, actor_id=103)
OTHER_CHAT = replace(OWNER, chat_id=-1002)
OUTSIDER = TenantContext(OTHER_BUSINESS, 201, -2001)
TEA = UUID(int=11)
COFFEE = UUID(int=12)
FOREIGN_ITEM = UUID(int=21)


@pytest_asyncio.fixture
async def orders(tmp_path):
    path = tmp_path / "orders.sqlite3"
    repository = Repository(path)
    await repository.initialize()
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.executemany(
            "INSERT INTO users (telegram_user_id, display_name) VALUES (?, ?)",
            [(101, "Owner"), (102, "Alice"), (103, "Bob"), (201, "Other business")],
        )
        await connection.executemany(
            "INSERT INTO businesses (id, name, currency) VALUES (?, ?, 'RUB')",
            [(str(BUSINESS), "Cafe"), (str(OTHER_BUSINESS), "Other cafe")],
        )
        await connection.executemany(
            "INSERT INTO business_chats (business_id, telegram_chat_id) VALUES (?, ?)",
            [(str(ctx.business_id), ctx.chat_id) for ctx in (OWNER, OTHER_CHAT, OUTSIDER)],
        )
        await connection.executemany(
            "INSERT INTO business_members (business_id, telegram_user_id, role) VALUES (?, ?, ?)",
            [
                (str(ctx.business_id), ctx.actor_id, role)
                for ctx, role in ((OWNER, "owner"), (ALICE, "participant"), (BOB, "participant"), (OUTSIDER, "owner"))
            ],
        )
        await connection.executemany(
            """
            INSERT INTO catalog_items (business_id, id, sku, name, unit_price_minor, currency)
            VALUES (?, ?, ?, ?, ?, 'RUB')
            """,
            [
                (str(BUSINESS), str(TEA), "TEA", "Tea", 1099),
                (str(BUSINESS), str(COFFEE), "COFFEE", "Coffee", 2350),
                (str(OTHER_BUSINESS), str(FOREIGN_ITEM), "TEA", "Other Tea", 500),
            ],
        )
        await connection.commit()
    return path, OrderService(repository)


async def collecting(service: OrderService) -> OrderDTO:
    draft = await service.create(ALICE, key=RequestKey("create"))
    return await service.edit(
        ALICE, draft.id, AddItem(TEA, ALICE.actor_id, 2), expected_version=1, key=RequestKey("tea")
    )


def test_minor_units_use_largest_remainder_and_stable_uuid_tie_break():
    first, second, third = (UUID(int=index) for index in range(1, 4))
    weights = {third: 1, second: 1, first: 1}
    assert split_minor(100, weights) == {first: 34, second: 33, third: 33}
    assert split_minor(10, {second: 3, first: 1}) == {first: 3, second: 7}
    assert split_minor(0, weights) == {first: 0, second: 0, third: 0}


@pytest.mark.parametrize(("total", "weights"), [(-1, {TEA: 1}), (1, {}), (5, {TEA: 0}), (5, {TEA: True})])
def test_split_rejects_invalid_money_or_weights(total, weights):
    with pytest.raises(InvalidInput):
        split_minor(total, weights)


@pytest.mark.asyncio
async def test_confirm_snapshots_prices_and_allocates_one_payer_for_two(orders):
    path, service = orders
    order = await collecting(service)

    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            "UPDATE catalog_items SET unit_price_minor = 1500, name = 'New Tea' WHERE business_id = ? AND id = ?",
            (str(BUSINESS), str(TEA)),
        )
        await connection.commit()
    order = await service.edit(
        ALICE, order.id, ChangeItem(order.items[0].id, quantity=3), expected_version=2, key=RequestKey("quantity")
    )
    assert (order.items[0].name_snapshot, order.total) == ("Tea", Money(3297, "RUB"))
    order = await service.edit(
        BOB, order.id, AddItem(COFFEE, BOB.actor_id, 1, "без сахара"),
        expected_version=3, key=RequestKey("coffee"),
    )
    assert order.total == Money(5647, "RUB")
    assert order.beneficiary_totals == {ALICE.actor_id: Money(3297, "RUB"), BOB.actor_id: Money(2350, "RUB")}
    ready = await service.request_confirmation(OWNER, order.id, expected_version=4, key=RequestKey("review"))
    confirmed = await service.confirm(
        OWNER, order.id, expected_version=ready.version, key=RequestKey("confirm"),
        payer_by_beneficiary={ALICE.actor_id: BOB.actor_id},
    )
    assert confirmed.status == OrderStatus.CONFIRMED
    assert {participant.user_id for participant in confirmed.participants} == {ALICE.actor_id, BOB.actor_id}
    allocations = await service.allocations(ALICE, order.id)
    assert sum(allocation.amount.amount_minor for allocation in allocations) == confirmed.total.amount_minor
    assert {
        allocation.beneficiary_id: (allocation.payer_id, allocation.amount.amount_minor, allocation.quantity)
        for allocation in allocations
    } == {ALICE.actor_id: (BOB.actor_id, 3297, 3), BOB.actor_id: (BOB.actor_id, 2350, 1)}
    events = await service.history(OWNER, order.id)
    assert [event.payload["version"] for event in events] == list(range(1, 7))
    assert events[1].payload["added_items"] == [str(next(
        item.id for item in order.items if item.beneficiary_id == ALICE.actor_id
    ))]


@pytest.mark.asyncio
async def test_transfer_splits_quantity_and_removal_cancels_the_beneficiary(orders):
    _, service = orders
    order = await collecting(service)
    line = order.items[0]
    with pytest.raises(Forbidden):
        await service.edit(
            ALICE, order.id, TransferItem(line.id, BOB.actor_id, 1), expected_version=2, key=RequestKey("transfer")
        )
    moved = await service.edit(
        OWNER, order.id, TransferItem(line.id, BOB.actor_id, 1), expected_version=2, key=RequestKey("transfer")
    )
    assert moved.total == order.total
    assert {part.beneficiary_id: part.quantity for part in moved.items} == {ALICE.actor_id: 1, BOB.actor_id: 1}
    transferred = next(part for part in moved.items if part.beneficiary_id == BOB.actor_id)
    assert transferred.unit_price_snapshot == line.unit_price_snapshot
    with pytest.raises(Forbidden):
        await service.edit(
            ALICE, order.id, RemoveItem(transferred.id), expected_version=3, key=RequestKey("wrong-line")
        )
    removed = await service.edit(
        BOB, order.id, RemoveParticipant(BOB.actor_id), expected_version=3, key=RequestKey("remove-bob")
    )
    assert removed.total == Money(1099, "RUB")
    assert removed.participants[1].status == ParticipantStatus.CANCELLED
    empty = await service.edit(
        ALICE, order.id, RemoveItem(line.id), expected_version=4, key=RequestKey("remove-alice")
    )
    assert empty.items == () and empty.total == Money(0, "RUB")
    assert all(member.status == ParticipantStatus.CANCELLED for member in empty.participants)
    with pytest.raises(InvalidTransition):
        await service.request_confirmation(OWNER, order.id, expected_version=5, key=RequestKey("empty"))


@pytest.mark.asyncio
async def test_replacing_product_refreshes_snapshot_and_invalidates_old_confirmation(orders):
    _, service = orders
    order = await collecting(service)
    ready = await service.request_confirmation(OWNER, order.id, expected_version=2, key=RequestKey("review"))
    revised = await service.edit(
        ALICE, order.id, ChangeItem(order.items[0].id, catalog_item_id=COFFEE),
        expected_version=ready.version, key=RequestKey("replace"),
    )
    assert revised.status == OrderStatus.COLLECTING
    assert (revised.items[0].name_snapshot, revised.total) == ("Coffee", Money(4700, "RUB"))
    with pytest.raises(Conflict):
        await service.confirm(OWNER, order.id, expected_version=ready.version, key=RequestKey("old-confirm"))
    with pytest.raises(InvalidTransition):
        await service.confirm(OWNER, order.id, expected_version=revised.version, key=RequestKey("skip-review"))
    assert await service.allocations(OWNER, order.id) == ()


@pytest.mark.asyncio
async def test_scope_and_membership_are_checked_for_reads_and_writes(orders):
    _, service = orders
    order = await collecting(service)
    with pytest.raises(NotFound):
        await service.get(OTHER_CHAT, order.id)
    with pytest.raises(NotFound):
        await service.history(OUTSIDER, order.id)
    with pytest.raises(NotFound):
        await service.allocations(OTHER_CHAT, order.id)
    with pytest.raises(Forbidden):
        await service.get(replace(OWNER, actor_id=OUTSIDER.actor_id), order.id)
    with pytest.raises(Forbidden):
        await service.request_confirmation(ALICE, order.id, expected_version=2, key=RequestKey("participant-review"))
    with pytest.raises(NotFound):
        await service.edit(
            ALICE, order.id, AddItem(FOREIGN_ITEM, ALICE.actor_id, 1),
            expected_version=2, key=RequestKey("foreign-catalog"),
        )
    with pytest.raises(NotFound):
        await service.edit(
            OWNER, order.id, AddItem(TEA, OUTSIDER.actor_id, 1),
            expected_version=2, key=RequestKey("foreign-beneficiary"),
        )
    assert await service.get(OWNER, order.id) == order


@pytest.mark.asyncio
async def test_competing_edits_and_replay_preserve_original_result(orders):
    _, service = orders
    order = await collecting(service)
    assert (await service.create(ALICE, key=RequestKey("create"))).status == OrderStatus.DRAFT
    with pytest.raises(Conflict):
        await service.create(BOB, key=RequestKey("second-draft"))

    commands = [(ChangeItem(order.items[0].id, quantity=n), RequestKey(f"edit-{n}")) for n in (3, 4)]
    results = await asyncio.gather(
        *(service.edit(ALICE, order.id, edit, expected_version=2, key=key) for edit, key in commands),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Conflict) for result in results) == 1
    winner = next(i for i, result in enumerate(results) if isinstance(result, OrderDTO))
    winning_command, winning_key = commands[winner]
    committed = results[winner]
    assert committed.version == 3
    assert await service.edit(ALICE, order.id, winning_command, expected_version=2, key=winning_key) == committed
    with pytest.raises(Conflict):
        await service.edit(ALICE, order.id, ChangeItem(order.items[0].id, quantity=5),
                           expected_version=2, key=winning_key)
    with pytest.raises(InvalidInput):
        await service.edit(ALICE, order.id, ChangeItem(order.items[0].id, quantity=True),
                           expected_version=3, key=RequestKey("boolean"))
    with pytest.raises(InvalidInput):
        await service.edit(ALICE, order.id, ChangeItem(order.items[0].id, quantity=2**62),
                           expected_version=3, key=RequestKey("overflow"))
    assert len(await service.history(OWNER, order.id)) == 3


@pytest.mark.asyncio
async def test_confirmation_conflict_and_atomic_event_rollback(orders):
    path, service = orders
    order = await collecting(service)
    await service.request_confirmation(OWNER, order.id, expected_version=2, key=RequestKey("review"))
    with pytest.raises(NotFound):
        await service.confirm(
            OWNER, order.id, expected_version=3, key=RequestKey("foreign-payer"),
            payer_by_beneficiary={ALICE.actor_id: OUTSIDER.actor_id},
        )
    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            """
            CREATE TRIGGER reject_confirmation BEFORE INSERT ON order_events
            WHEN NEW.event_type = 'order.confirm' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
        await service.confirm(OWNER, order.id, expected_version=3, key=RequestKey("confirm-1"))
    assert await service.allocations(OWNER, order.id) == ()
    assert (await service.get(OWNER, order.id)).status == OrderStatus.AWAITING_CONFIRMATION

    async with aiosqlite.connect(path) as connection:
        await connection.execute("DROP TRIGGER reject_confirmation")
    results = await asyncio.gather(
        *(service.confirm(OWNER, order.id, expected_version=3, key=RequestKey(f"confirm-{n}")) for n in (1, 2)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Conflict) for result in results) == 1
    assert sum(isinstance(result, OrderDTO) for result in results) == 1
    allocation, = await service.allocations(OWNER, order.id)
    assert allocation.amount == Money(2198, "RUB")


@pytest.mark.asyncio
async def test_cancel_confirmed_without_invoice_keeps_allocations_for_history(orders):
    _, service = orders
    order = await collecting(service)
    await service.request_confirmation(OWNER, order.id, expected_version=2, key=RequestKey("review"))
    await service.confirm(OWNER, order.id, expected_version=3, key=RequestKey("confirm"))
    allocations = await service.allocations(OWNER, order.id)

    cancelled = await service.cancel_unpaid(OWNER, order.id, expected_version=4, key=RequestKey("cancel"))
    assert cancelled.status == OrderStatus.CANCELLED
    assert cancelled.total == Money(2198, "RUB")
    assert cancelled.participants[0].status == ParticipantStatus.CANCELLED
    assert await service.allocations(OWNER, order.id) == allocations


@pytest.mark.asyncio
async def test_cancel_before_invoice_and_preserve_order_with_invoice(orders):
    path, service = orders
    order = await collecting(service)
    await service.request_confirmation(OWNER, order.id, expected_version=2, key=RequestKey("review"))
    confirmed = await service.confirm(OWNER, order.id, expected_version=3, key=RequestKey("confirm"))
    before = await service.allocations(OWNER, order.id)
    with pytest.raises(InvalidTransition):
        await service.edit(ALICE, order.id, RemoveItem(order.items[0].id), expected_version=4, key=RequestKey("edit-closed"))

    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.execute(
            """
            INSERT INTO payments
                (business_id, order_id, id, payer_id, mode, connection_ref, amount_minor, currency, status, idempotency_key)
            VALUES (?, ?, ?, ?, 'mock', 'local', 2198, 'RUB', 'pending', 'test-payment')
            """,
            (str(BUSINESS), str(order.id), str(UUID(int=999)), ALICE.actor_id),
        )
        await connection.commit()

    with pytest.raises(InvalidTransition, match="correction"):
        await service.cancel_unpaid(OWNER, order.id, expected_version=4, key=RequestKey("cancel"))
    assert await service.get(OWNER, order.id) == confirmed
    assert await service.allocations(OWNER, order.id) == before

    draft = await service.create(OTHER_CHAT, key=RequestKey("new-chat"))
    with pytest.raises(Forbidden):
        await service.cancel_unpaid(replace(OTHER_CHAT, actor_id=ALICE.actor_id), draft.id,
                                    expected_version=1, key=RequestKey("cancel-draft"))
    cancelled = await service.cancel_unpaid(OTHER_CHAT, draft.id, expected_version=1, key=RequestKey("cancel-draft"))
    assert cancelled.status == OrderStatus.CANCELLED
    assert (await service.create(OTHER_CHAT, key=RequestKey("after-cancel"))).id != draft.id
