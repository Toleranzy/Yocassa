import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import aiosqlite
import pytest
import pytest_asyncio

from app.contracts import Conflict, InvalidInput, NotFound
from app.db.models import (
    Money,
    OrderDTO,
    OrderEvent,
    OrderItemDTO,
    OrderStatus,
    ParticipantDTO,
    ParticipantStatus,
    Role,
)
from app.db.repository import Repository


FIRST_BUSINESS = UUID(int=1)
SECOND_BUSINESS = UUID(int=2)
FIRST_ITEM = UUID(int=11)
SECOND_ITEM = UUID(int=12)
FIRST_CHAT = -10001
SECOND_CHAT = -10002
FIRST_USER = 101
SECOND_USER = 102
SHARED_USER = 103
ORDER_ID = UUID(int=21)


@pytest_asyncio.fixture
async def database(tmp_path):
    path = tmp_path / "nested" / "orders.sqlite3"
    repository = Repository(path)
    await repository.initialize()
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.executemany(
            "INSERT INTO users (telegram_user_id, display_name) VALUES (?, ?)",
            [(FIRST_USER, "Alice"), (SECOND_USER, "Bob"), (SHARED_USER, "Sam")],
        )
        for business, item, chat, user, name, price, shared_role in (
            (FIRST_BUSINESS, FIRST_ITEM, FIRST_CHAT, FIRST_USER, "Lunch", 15000, Role.MANAGER),
            (SECOND_BUSINESS, SECOND_ITEM, SECOND_CHAT, SECOND_USER, "Merch", 25000, Role.PARTICIPANT),
        ):
            await connection.execute(
                "INSERT INTO businesses (id, name, currency) VALUES (?, ?, 'RUB')",
                (str(business), name),
            )
            await connection.execute(
                "INSERT INTO business_chats (business_id, telegram_chat_id) VALUES (?, ?)",
                (str(business), chat),
            )
            await connection.executemany(
                "INSERT INTO business_members (business_id, telegram_user_id, role) VALUES (?, ?, ?)",
                [(str(business), user, Role.OWNER), (str(business), SHARED_USER, shared_role)],
            )
            await connection.execute(
                """
                INSERT INTO catalog_items (business_id, id, sku, name, unit_price_minor, currency)
                VALUES (?, ?, 'SKU', ?, ?, 'RUB')
                """,
                (str(business), str(item), name, price),
            )
        await connection.commit()
    return path, repository


def first_order() -> OrderDTO:
    return OrderDTO(
        id=ORDER_ID,
        business_id=FIRST_BUSINESS,
        chat_id=FIRST_CHAT,
        status=OrderStatus.COLLECTING,
        version=1,
        total=Money(15000, "RUB"),
        items=(OrderItemDTO(UUID(int=31), FIRST_ITEM, FIRST_USER, "Lunch", Money(15000, "RUB"), 1, ""),),
        participants=(ParticipantDTO(FIRST_USER, "Alice", ParticipantStatus.PENDING),),
    )


def order_event() -> OrderEvent:
    return OrderEvent(
        order_id=ORDER_ID,
        business_id=FIRST_BUSINESS,
        actor_id=FIRST_USER,
        chat_id=FIRST_CHAT,
        source="telegram",
        event_type="order_created",
        payload={"items": 1},
        occurred_at=datetime(2026, 12, 5, 14, tzinfo=timezone(timedelta(hours=3))),
    )


@pytest.mark.asyncio
async def test_initialize_is_repeatable_and_keeps_data(database):
    path, repository = database
    await asyncio.gather(repository.initialize(), Repository(path).initialize())
    async with repository.transaction(FIRST_BUSINESS) as transaction:
        assert (await transaction.get_catalog_item(FIRST_ITEM)).sku == "SKU"
    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall("PRAGMA user_version") == [(5,)]
        assert await connection.execute_fetchall("PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
async def test_initialize_refuses_unknown_schema_version(tmp_path):
    path = tmp_path / "orders.sqlite3"
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA user_version = 6")
    with pytest.raises(RuntimeError, match="Unsupported SQLite schema version: 6"):
        await Repository(path).initialize()
    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall("PRAGMA user_version") == [(6,)]


@pytest.mark.asyncio
async def test_schema_install_rolls_back_if_ddl_fails(tmp_path):
    path = tmp_path / "incompatible.sqlite3"
    async with aiosqlite.connect(path) as connection:
        await connection.execute("CREATE TABLE orders (legacy_id INTEGER)")
    with pytest.raises(sqlite3.OperationalError, match="orders already exists"):
        await Repository(path).initialize()
    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall("PRAGMA user_version") == [(0,)]
        assert await connection.execute_fetchall(
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
        ) == [("orders",)]


@pytest.mark.asyncio
async def test_orders_catalog_and_roles_are_scoped_by_business(database):
    _, repository = database
    order = first_order()
    async with repository.transaction(FIRST_BUSINESS) as transaction:
        await transaction.insert_order(order, created_by=FIRST_USER)
        assert await transaction.get_order(ORDER_ID) == order
        assert await transaction.get_active_order(FIRST_CHAT) == order
        assert (await transaction.get_catalog_item(FIRST_ITEM)).price == Money(15000, "RUB")
        assert await transaction.get_role(SHARED_USER) == Role.MANAGER
        assert await transaction.get_role(SECOND_USER) is None

    async with repository.transaction(SECOND_BUSINESS) as transaction:
        assert (await transaction.get_catalog_item(SECOND_ITEM)).price == Money(25000, "RUB")
        assert await transaction.get_role(SHARED_USER) == Role.PARTICIPANT
        assert await transaction.get_active_order(FIRST_CHAT) is None
        with pytest.raises(NotFound):
            await transaction.get_catalog_item(FIRST_ITEM)
        with pytest.raises(NotFound):
            await transaction.get_order(ORDER_ID)
        with pytest.raises(NotFound):
            await transaction.insert_order(order, created_by=SECOND_USER)
        with pytest.raises(NotFound):
            await transaction.update_order(replace(order, version=2), expected_version=1)
        with pytest.raises(NotFound):
            await transaction.update_order(
                replace(order, business_id=SECOND_BUSINESS, chat_id=SECOND_CHAT, version=2),
                expected_version=1,
            )
        with pytest.raises(NotFound):
            await transaction.append_event(
                replace(order_event(), business_id=SECOND_BUSINESS, chat_id=SECOND_CHAT)
            )

        own_order = replace(
            order,
            business_id=SECOND_BUSINESS,
            chat_id=SECOND_CHAT,
            status=OrderStatus.DRAFT,
            total=Money(0, "RUB"),
            items=(),
            participants=(),
        )
        await transaction.insert_order(own_order, created_by=SECOND_USER)
        assert await transaction.get_order(ORDER_ID) == own_order

    async with repository.transaction(FIRST_BUSINESS) as transaction:
        assert await transaction.get_order(ORDER_ID) == order


@pytest.mark.asyncio
async def test_unknown_business_scope_is_rejected(database):
    _, repository = database
    with pytest.raises(NotFound):
        async with repository.transaction(UUID(int=999)):
            pytest.fail("A transaction was opened for an unknown business.")


@pytest.mark.asyncio
async def test_foreign_catalog_reference_or_participant_leaves_no_partial_order(database):
    _, repository = database
    order = first_order()
    cross_business_item = replace(order.items[0], catalog_item_id=SECOND_ITEM)
    cross_business_participant = replace(order.participants[0], user_id=SECOND_USER)
    async with repository.transaction(FIRST_BUSINESS) as transaction:
        for invalid_order in (
            replace(order, items=(cross_business_item,)),
            replace(order, participants=(cross_business_participant,)),
            replace(order, total=Money(15000, "USD")),
        ):
            with pytest.raises(InvalidInput):
                await transaction.insert_order(invalid_order, created_by=FIRST_USER)
            with pytest.raises(NotFound):
                await transaction.get_order(ORDER_ID)

        with pytest.raises(NotFound):
            await transaction.insert_order(replace(order, chat_id=SECOND_CHAT), created_by=FIRST_USER)
        await transaction.insert_order(order, created_by=FIRST_USER)
        with pytest.raises(Conflict):
            await transaction.insert_order(replace(order, id=UUID(int=22)), created_by=FIRST_USER)

        with pytest.raises(InvalidInput):
            await transaction.update_order(
                replace(order, version=2, items=(cross_business_item,)), expected_version=1
            )
        assert await transaction.get_order(ORDER_ID) == order

    async with repository.transaction(FIRST_BUSINESS) as transaction:
        assert await transaction.get_order(ORDER_ID) == order


@pytest.mark.asyncio
async def test_order_and_event_roll_back_together(database):
    path, repository = database
    with pytest.raises(RuntimeError, match="abort"):
        async with repository.transaction(FIRST_BUSINESS) as transaction:
            await transaction.insert_order(first_order(), created_by=FIRST_USER)
            await transaction.append_event(order_event())
            raise RuntimeError("abort")

    async with repository.transaction(FIRST_BUSINESS) as transaction:
        with pytest.raises(NotFound):
            await transaction.get_order(ORDER_ID)
        await transaction.insert_order(first_order(), created_by=FIRST_USER)
        with pytest.raises(NotFound):
            await transaction.append_event(replace(order_event(), chat_id=SECOND_CHAT))
        await transaction.append_event(order_event())

    async with aiosqlite.connect(path) as connection:
        events = await connection.execute_fetchall("SELECT payload_json, occurred_at FROM order_events")
        assert len(events) == 1
        payload, occurred_at = events[0]
        assert json.loads(payload) == {"items": 1}
        assert occurred_at == "2026-12-05T11:00:00+00:00"


@pytest.mark.asyncio
async def test_cancelled_transaction_releases_lock_and_rolls_back(database):
    _, repository = database
    written = asyncio.Event()

    async def writer():
        async with repository.transaction(FIRST_BUSINESS) as transaction:
            await transaction.insert_order(first_order(), created_by=FIRST_USER)
            written.set()
            await asyncio.Future()

    task = asyncio.create_task(writer())
    try:
        await asyncio.wait_for(written.wait(), timeout=3)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async with repository.transaction(FIRST_BUSINESS) as transaction:
        with pytest.raises(NotFound):
            await transaction.get_order(ORDER_ID)
        await transaction.insert_order(first_order(), created_by=FIRST_USER)


@pytest.mark.asyncio
async def test_competing_edits_require_the_current_version(database):
    _, repository = database
    order = first_order()
    async with repository.transaction(FIRST_BUSINESS) as transaction:
        await transaction.insert_order(order, created_by=FIRST_USER)

    async def edit(quantity: int):
        revised = replace(
            order,
            version=2,
            total=Money(15000 * quantity, "RUB"),
            items=(replace(order.items[0], quantity=quantity),),
        )
        async with repository.transaction(FIRST_BUSINESS) as transaction:
            await transaction.update_order(revised, expected_version=1)
        return revised

    results = await asyncio.gather(edit(2), edit(3), return_exceptions=True)
    successes = [result for result in results if isinstance(result, OrderDTO)]
    assert len(successes) == 1
    assert sum(isinstance(result, Conflict) for result in results) == 1

    async with repository.transaction(FIRST_BUSINESS) as transaction:
        revised = await transaction.get_order(ORDER_ID)
        assert revised == successes[0]
        emptied = replace(revised, version=3, total=Money(0, "RUB"), items=(), participants=())
        await transaction.update_order(emptied, expected_version=2)
        assert await transaction.get_order(ORDER_ID) == emptied


@pytest.mark.asyncio
async def test_disabling_membership_and_chat_preserves_history(database):
    path, repository = database
    order = first_order()
    async with repository.transaction(FIRST_BUSINESS) as transaction:
        await transaction.insert_order(order, created_by=FIRST_USER)

    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            "UPDATE business_members SET enabled = 0 WHERE business_id = ? AND telegram_user_id = ?",
            (str(FIRST_BUSINESS), FIRST_USER),
        )
        await connection.execute(
            "UPDATE business_chats SET enabled = 0 WHERE business_id = ? AND telegram_chat_id = ?",
            (str(FIRST_BUSINESS), FIRST_CHAT),
        )
        await connection.commit()

    async with repository.transaction(FIRST_BUSINESS) as transaction:
        assert await transaction.get_role(FIRST_USER) is None
        assert await transaction.get_active_order(FIRST_CHAT) is None
        assert await transaction.get_order(ORDER_ID) == order
        with pytest.raises(NotFound):
            await transaction.insert_order(replace(order, id=UUID(int=22)), created_by=FIRST_USER)
