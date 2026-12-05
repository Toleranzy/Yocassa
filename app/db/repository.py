import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import aiosqlite

from app.catalog.search import normalize_catalog_name
from app.contracts import Conflict, InvalidInput, NotFound, TenantContext
from app.db.models import (
    AllocationDTO,
    CatalogItemDTO,
    CommandResult,
    Money,
    OrderDTO,
    OrderEvent,
    OrderItemDTO,
    OrderStatus,
    ParticipantDTO,
    ParticipantStatus,
    Role,
)
from app.db.payments import PaymentStore
from app.db.refunds import RefundStore


_MIGRATIONS = (
    "schema.sql", "catalog_imports.sql", "telegram_updates.sql", "business_setup.sql", "refunds_reminders.sql",
    "payment_polling.sql",
)


class Repository:
    def __init__(self, path: str | Path) -> None:
        if str(path) == ":memory:":
            raise ValueError("Repository requires a file shared by its SQLite connections.")
        self._path = Path(path)

    async def initialize(self) -> None:
        """Apply pending migrations atomically, starting from the recorded version."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connection_transaction(write=True) as connection:
            async with connection.execute("PRAGMA user_version") as cursor:
                row = await cursor.fetchone()
            version = row[0]
            if not 0 <= version <= len(_MIGRATIONS):
                raise RuntimeError(f"Unsupported SQLite schema version: {version}.")

            # executescript would commit the open transaction before running DDL.
            for migration in _MIGRATIONS[version:]:
                schema = files("app.db").joinpath(migration).read_text(encoding="utf-8")
                statement = ""
                for line in schema.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        await connection.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError(f"Incomplete SQLite schema statement in {migration}.")
            if version < len(_MIGRATIONS):
                await connection.execute(f"PRAGMA user_version = {len(_MIGRATIONS)}")

    async def resolve_telegram_context(self, actor_id: int, chat_id: int | None) -> TenantContext:
        async with self._connection_transaction(write=False) as connection:
            rows = await connection.execute_fetchall(
                """
                SELECT chats.business_id, chats.telegram_chat_id
                FROM business_chats AS chats
                JOIN business_members AS members ON members.business_id = chats.business_id
                WHERE chats.enabled = 1 AND members.enabled = 1 AND members.telegram_user_id = ?
                  AND (? IS NULL OR chats.telegram_chat_id = ?)
                LIMIT 2
                """,
                (actor_id, chat_id, chat_id),
            )
        if not rows:
            raise NotFound("No active Telegram group for this user.")
        if len(rows) != 1:
            raise Conflict("Select a Telegram group explicitly.")
        row = rows[0]
        return TenantContext(UUID(row["business_id"]), actor_id, row["telegram_chat_id"])

    async def claim_telegram_update(self, bot_id: int, update_id: int) -> bool:
        async with self._connection_transaction(write=True) as connection:
            async with connection.execute(
                "INSERT INTO telegram_updates VALUES (?, ?) ON CONFLICT DO NOTHING",
                (bot_id, update_id),
            ) as cursor:
                return cursor.rowcount == 1

    async def telegram_groups(self, actor_id: int) -> tuple[tuple[int, str], ...]:
        async with self._connection_transaction(write=False) as connection:
            rows = await connection.execute_fetchall(
                """
                SELECT chats.telegram_chat_id, businesses.name FROM business_chats AS chats
                JOIN businesses ON businesses.id = chats.business_id
                JOIN business_members AS members ON members.business_id = chats.business_id
                WHERE chats.enabled = 1 AND members.enabled = 1 AND members.telegram_user_id = ?
                ORDER BY businesses.name, chats.telegram_chat_id
                """,
                (actor_id,),
            )
        return tuple((row["telegram_chat_id"], row["name"]) for row in rows)

    def administrative_transaction(self, *, write: bool = True) -> AbstractAsyncContextManager[aiosqlite.Connection]:
        """Open a transaction for trusted setup or cross-tenant maintenance."""
        return self._connection_transaction(write=write)

    @asynccontextmanager
    async def transaction(self, business_id: UUID, *, write: bool = True) -> AsyncIterator["UnitOfWork"]:
        """Open an existing business's transaction."""
        async with self._connection_transaction(write=write) as connection:
            business = await connection.execute_fetchall(
                "SELECT 1 FROM businesses WHERE id = ?", (str(business_id),)
            )
            if not business:
                raise NotFound("Business not found.")
            yield UnitOfWork(connection, business_id)

    @asynccontextmanager
    async def _connection_transaction(self, *, write: bool) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self._path, timeout=5) as connection:
            connection.row_factory = sqlite3.Row
            await connection.execute("PRAGMA foreign_keys = ON")
            if not write:
                await connection.execute("PRAGMA query_only = ON")
            await connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
            except BaseException:
                await connection.rollback()
                raise
            else:
                await connection.commit()


class UnitOfWork:
    def __init__(self, connection: aiosqlite.Connection, business_id: UUID) -> None:
        self._connection = connection
        self._business_id = business_id
        self.payments = PaymentStore(connection, business_id)
        self.refunds = RefundStore(connection, business_id)

    async def set_reminders(self, order_id: UUID, enabled: bool) -> None:
        await self._connection.execute(
            """
            INSERT INTO reminder_orders (business_id, order_id, enabled) VALUES (?, ?, ?)
            ON CONFLICT (business_id, order_id) DO UPDATE SET enabled = excluded.enabled
            """,
            (str(self._business_id), str(order_id), enabled),
        )

    async def link_revision(self, order_id: UUID, previous_id: UUID) -> None:
        async with self._connection.execute(
            """
            INSERT INTO order_revisions (business_id, order_id, previous_order_id)
            VALUES (?, ?, ?) ON CONFLICT (business_id, previous_order_id) DO NOTHING
            """,
            (str(self._business_id), str(order_id), str(previous_id)),
        ) as cursor:
            if not cursor.rowcount:
                raise Conflict("An order revision already exists.")

    async def get_business_currency(self) -> str:
        rows = await self._connection.execute_fetchall(
            "SELECT currency FROM businesses WHERE id = ?", (str(self._business_id),)
        )
        return rows[0]["currency"]

    async def get_business_name(self) -> str:
        rows = await self._connection.execute_fetchall(
            "SELECT name FROM businesses WHERE id = ?", (str(self._business_id),),
        )
        return rows[0]["name"]

    async def get_payment_configuration(self) -> tuple[str, str | None]:
        rows = await self._connection.execute_fetchall(
            "SELECT payment_mode, connection_ref FROM business_payment_configs WHERE business_id = ?",
            (str(self._business_id),),
        )
        return (rows[0]["payment_mode"], rows[0]["connection_ref"]) if rows else ("mock", None)

    async def get_catalog_item(self, item_id: UUID) -> CatalogItemDTO:
        rows = await self._connection.execute_fetchall(
            """
            SELECT id, sku, name, description, unit_price_minor, currency, active, unit
            FROM catalog_items WHERE business_id = ? AND id = ?
            """,
            (str(self._business_id), str(item_id)),
        )
        if not rows:
            raise NotFound("Catalog item not found.")
        return self._catalog_item_from_row(rows[0])

    def _catalog_item_from_row(self, row: sqlite3.Row) -> CatalogItemDTO:
        return CatalogItemDTO(
            id=UUID(row["id"]),
            business_id=self._business_id,
            sku=row["sku"],
            name=row["name"],
            description=row["description"],
            price=Money(row["unit_price_minor"], row["currency"]),
            active=bool(row["active"]),
            unit=row["unit"],
        )

    async def search_catalog(self, query: str, *, limit: int) -> tuple[CatalogItemDTO, ...]:
        name_query = normalize_catalog_name(query)
        if not name_query:
            return ()
        await self._connection.create_function(
            "normalize_catalog_name", 1, normalize_catalog_name, deterministic=True
        )
        rows = await self._connection.execute_fetchall(
            """
            SELECT id, sku, name, description, unit_price_minor, currency, active, unit,
                CASE
                    WHEN sku = :sku THEN 0
                    WHEN normalize_catalog_name(name) = :name THEN 1
                    WHEN instr(normalize_catalog_name(name), :name) > 0 THEN 2
                END AS rank
            FROM catalog_items
            WHERE business_id = :business_id AND active = 1 AND rank IS NOT NULL
            ORDER BY rank, sku LIMIT :limit
            """,
            {"sku": query.strip(), "name": name_query, "business_id": str(self._business_id), "limit": limit},
        )
        return tuple(self._catalog_item_from_row(row) for row in rows)

    async def upsert_catalog_item(self, item: CatalogItemDTO) -> bool:
        """Preserve the ID for an existing SKU. Return whether the row was inserted."""
        if item.business_id != self._business_id:
            raise NotFound("Catalog item not found.")
        values = (
            item.name, item.description, item.price.amount_minor, item.price.currency, item.active, item.unit
        )
        scope = (str(self._business_id), item.sku)
        async with self._connection.execute(
            """
            UPDATE catalog_items SET name = ?, description = ?, unit_price_minor = ?,
                currency = ?, active = ?, unit = ? WHERE business_id = ? AND sku = ?
            """,
            (*values, *scope),
        ) as cursor:
            if cursor.rowcount:
                return False
        await self._connection.execute(
            """
            INSERT INTO catalog_items
                (business_id, sku, id, name, description, unit_price_minor, currency, active, unit)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*scope, str(item.id), *values),
        )
        return True

    async def save_catalog_preview(self, preview_id: UUID, actor_id: int, rows_json: str) -> None:
        await self._connection.execute(
            """
            INSERT INTO catalog_import_previews (business_id, id, actor_id, rows_json)
            VALUES (?, ?, ?, ?)
            """,
            (str(self._business_id), str(preview_id), actor_id, rows_json),
        )

    async def get_catalog_preview(self, preview_id: UUID, actor_id: int) -> str:
        rows = await self._connection.execute_fetchall(
            "SELECT rows_json FROM catalog_import_previews WHERE business_id = ? AND id = ? AND actor_id = ?",
            (str(self._business_id), str(preview_id), actor_id),
        )
        if not rows:
            raise NotFound("Catalog import preview not found.")
        return rows[0]["rows_json"]

    async def delete_catalog_preview(self, preview_id: UUID, actor_id: int) -> None:
        await self._connection.execute(
            "DELETE FROM catalog_import_previews WHERE business_id = ? AND id = ? AND actor_id = ?",
            (str(self._business_id), str(preview_id), actor_id),
        )

    async def get_command_result(self, operation: str, key: str) -> CommandResult | None:
        rows = await self._connection.execute_fetchall(
            """
            SELECT actor_id, request_json, result_json FROM command_results
            WHERE business_id = ? AND operation = ? AND request_key = ?
            """,
            (str(self._business_id), operation, key),
        )
        return CommandResult(*rows[0]) if rows else None

    async def save_command_result(
        self, operation: str, key: str, *, actor_id: int, request_json: str, result_json: str
    ) -> None:
        await self._connection.execute(
            """
            INSERT INTO command_results
                (business_id, operation, request_key, actor_id, request_json, result_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (str(self._business_id), operation, key, actor_id, request_json, result_json),
        )

    async def get_role(self, actor_id: int) -> Role | None:
        rows = await self._connection.execute_fetchall(
            """
            SELECT role FROM business_members
            WHERE business_id = ? AND telegram_user_id = ? AND enabled = 1
            """,
            (str(self._business_id), actor_id),
        )
        return Role(rows[0]["role"]) if rows else None

    async def get_member_display_name(self, user_id: int) -> str:
        rows = await self._connection.execute_fetchall(
            """
            SELECT users.display_name FROM business_members AS members
            JOIN users ON users.telegram_user_id = members.telegram_user_id
            WHERE members.business_id = ? AND members.telegram_user_id = ? AND members.enabled = 1
            """,
            (str(self._business_id), user_id),
        )
        if not rows:
            raise NotFound("Active business member not found.")
        return rows[0]["display_name"]

    async def list_member_names(self) -> dict[int, str]:
        rows = await self._connection.execute_fetchall(
            """
            SELECT users.telegram_user_id, users.display_name FROM business_members AS members
            JOIN users ON users.telegram_user_id = members.telegram_user_id
            WHERE members.business_id = ? AND members.enabled = 1
            ORDER BY users.display_name, users.telegram_user_id
            """,
            (str(self._business_id),),
        )
        return {row["telegram_user_id"]: row["display_name"] for row in rows}

    async def has_active_chat(self, chat_id: int) -> bool:
        rows = await self._connection.execute_fetchall(
            "SELECT 1 FROM business_chats WHERE business_id = ? AND telegram_chat_id = ? AND enabled = 1",
            (str(self._business_id), chat_id),
        )
        return bool(rows)

    async def has_order_payments(self, order_id: UUID) -> bool:
        rows = await self._connection.execute_fetchall(
            "SELECT 1 FROM payments WHERE business_id = ? AND order_id = ? LIMIT 1",
            (str(self._business_id), str(order_id)),
        )
        return bool(rows)

    async def insert_allocations(self, order: OrderDTO, allocations: tuple[AllocationDTO, ...]) -> None:
        if order.business_id != self._business_id:
            raise NotFound("Order not found.")
        if any(allocation.order_id != order.id or allocation.amount.currency != order.total.currency
               for allocation in allocations):
            raise InvalidInput("Allocation does not belong to this order or currency.")
        await self._connection.executemany(
            """
            INSERT INTO allocations
                (business_id, order_id, id, order_item_id, beneficiary_id, payer_id, amount_minor, quantity)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (
                    str(self._business_id), str(order.id), str(allocation.id), str(allocation.order_item_id),
                    allocation.beneficiary_id, allocation.payer_id,
                    allocation.amount.amount_minor, allocation.quantity,
                )
                for allocation in allocations
            ),
        )

    async def get_allocations(self, order_id: UUID) -> tuple[AllocationDTO, ...]:
        rows = await self._connection.execute_fetchall(
            """
            SELECT allocations.id, order_item_id, beneficiary_id, payer_id, amount_minor, quantity, orders.currency
            FROM allocations JOIN orders ON orders.business_id = allocations.business_id
                                         AND orders.id = allocations.order_id
            WHERE allocations.business_id = ? AND allocations.order_id = ?
            ORDER BY order_item_id, allocations.id
            """,
            (str(self._business_id), str(order_id)),
        )
        return tuple(
            AllocationDTO(
                id=UUID(row["id"]), order_id=order_id, order_item_id=UUID(row["order_item_id"]),
                beneficiary_id=row["beneficiary_id"], payer_id=row["payer_id"],
                amount=Money(row["amount_minor"], row["currency"]), quantity=row["quantity"],
            )
            for row in rows
        )

    async def get_order_events(self, order_id: UUID) -> tuple[OrderEvent, ...]:
        rows = await self._connection.execute_fetchall(
            """
            SELECT actor_id, chat_id, source, event_type, payload_json, occurred_at
            FROM order_events WHERE business_id = ? AND order_id = ? ORDER BY event_id
            """,
            (str(self._business_id), str(order_id)),
        )
        return tuple(
            OrderEvent(
                order_id=order_id, business_id=self._business_id, actor_id=row["actor_id"],
                chat_id=row["chat_id"], source=row["source"], event_type=row["event_type"],
                payload=json.loads(row["payload_json"]), occurred_at=datetime.fromisoformat(row["occurred_at"]),
            )
            for row in rows
        )

    async def get_active_order(self, chat_id: int) -> OrderDTO | None:
        rows = await self._connection.execute_fetchall(
            """
            SELECT orders.id FROM orders
            JOIN business_chats
              ON business_chats.business_id = orders.business_id
             AND business_chats.telegram_chat_id = orders.chat_id
            WHERE orders.business_id = ? AND orders.chat_id = ?
              AND business_chats.enabled = 1 AND orders.status NOT IN ('paid', 'cancelled')
            """,
            (str(self._business_id), chat_id),
        )
        return await self.get_order(UUID(rows[0]["id"])) if rows else None

    async def get_latest_order(self, chat_id: int) -> OrderDTO | None:
        rows = await self._connection.execute_fetchall(
            """
            SELECT id FROM orders WHERE business_id = ? AND chat_id = ?
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (str(self._business_id), chat_id),
        )
        return await self.get_order(UUID(rows[0]["id"])) if rows else None

    async def get_order(self, order_id: UUID) -> OrderDTO:
        scope = (str(self._business_id), str(order_id))
        rows = await self._connection.execute_fetchall(
            """
            SELECT chat_id, status, version, total_minor, currency
            FROM orders WHERE business_id = ? AND id = ?
            """,
            scope,
        )
        if not rows:
            raise NotFound("Order not found.")
        row = rows[0]
        items = await self._connection.execute_fetchall(
            """
            SELECT id, catalog_item_id, beneficiary_id, name_snapshot,
                   unit_price_minor, currency, quantity, notes
            FROM order_items WHERE business_id = ? AND order_id = ? ORDER BY id
            """,
            scope,
        )
        participants = await self._connection.execute_fetchall(
            """
            SELECT telegram_user_id, display_name, status
            FROM participants WHERE business_id = ? AND order_id = ? ORDER BY telegram_user_id
            """,
            scope,
        )
        return OrderDTO(
            id=order_id,
            business_id=self._business_id,
            chat_id=row["chat_id"],
            status=OrderStatus(row["status"]),
            version=row["version"],
            total=Money(row["total_minor"], row["currency"]),
            items=tuple(
                OrderItemDTO(
                    id=UUID(item["id"]),
                    catalog_item_id=UUID(item["catalog_item_id"]),
                    beneficiary_id=item["beneficiary_id"],
                    name_snapshot=item["name_snapshot"],
                    unit_price_snapshot=Money(item["unit_price_minor"], item["currency"]),
                    quantity=item["quantity"],
                    notes=item["notes"],
                )
                for item in items
            ),
            participants=tuple(
                ParticipantDTO(
                    user_id=participant["telegram_user_id"],
                    display_name=participant["display_name"],
                    status=ParticipantStatus(participant["status"]),
                )
                for participant in participants
            ),
        )

    async def insert_order(self, order: OrderDTO, *, created_by: int) -> None:
        self._check_order_scope(order)
        if order.version != 1:
            raise InvalidInput("A new order must start at version 1.")
        async with self._order_write():
            async with self._connection.execute(
                """
                INSERT INTO orders (business_id, id, chat_id, status, total_minor, currency, created_by, version)
                SELECT chats.business_id, ?, chats.telegram_chat_id, ?, ?, ?, members.telegram_user_id, ?
                FROM business_chats AS chats
                JOIN business_members AS members ON members.business_id = chats.business_id
                WHERE chats.business_id = ? AND chats.telegram_chat_id = ? AND chats.enabled = 1
                  AND members.telegram_user_id = ? AND members.enabled = 1
                """,
                (
                    str(order.id), order.status, order.total.amount_minor, order.total.currency,
                    order.version, str(self._business_id), order.chat_id, created_by,
                ),
            ) as cursor:
                if cursor.rowcount != 1:
                    raise NotFound("Active chat or order creator not found.")
            await self._save_order_children(order)

    async def update_order(self, order: OrderDTO, *, expected_version: int) -> None:
        self._check_order_scope(order)
        if expected_version < 1 or order.version != expected_version + 1:
            raise Conflict("Order version must advance by one.")
        async with self._order_write():
            async with self._connection.execute(
                """
                UPDATE orders SET status = ?, total_minor = ?, version = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE business_id = ? AND id = ? AND version = ? AND chat_id = ? AND currency = ?
                """,
                (
                    order.status, order.total.amount_minor, order.version, str(self._business_id),
                    str(order.id), expected_version, order.chat_id, order.total.currency,
                ),
            ) as cursor:
                updated = cursor.rowcount == 1
            if not updated:
                existing = await self.get_order(order.id)
                if existing.chat_id != order.chat_id or existing.total.currency != order.total.currency:
                    raise InvalidInput("Order chat and currency are immutable.")
                raise Conflict("Order version has changed.")
            await self._save_order_children(order)

    async def append_event(self, event: OrderEvent) -> None:
        if event.business_id != self._business_id:
            raise NotFound("Order not found.")
        if event.source not in ("telegram", "system"):
            raise InvalidInput("Unknown order event source.")
        if event.occurred_at.utcoffset() is None:
            raise InvalidInput("Event timestamp must include a timezone.")
        try:
            payload = json.dumps(event.payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise InvalidInput("Event payload must be valid JSON.") from error
        async with self._connection.execute(
            """
            INSERT INTO order_events
                (business_id, order_id, actor_id, chat_id, source, event_type, payload_json, occurred_at)
            SELECT business_id, id, ?, chat_id, ?, ?, ?, ?
            FROM orders WHERE business_id = ? AND id = ? AND chat_id = ?
            """,
            (
                event.actor_id, event.source, event.event_type, payload,
                event.occurred_at.astimezone(timezone.utc).isoformat(),
                str(self._business_id), str(event.order_id), event.chat_id,
            ),
        ) as cursor:
            if cursor.rowcount != 1:
                raise NotFound("Order not found in this chat.")

    def _check_order_scope(self, order: OrderDTO) -> None:
        if order.business_id != self._business_id:
            raise NotFound("Order not found.")
        if len({item.id for item in order.items}) != len(order.items):
            raise InvalidInput("Duplicate order item ID.")
        if len({participant.user_id for participant in order.participants}) != len(order.participants):
            raise InvalidInput("Duplicate order participant.")

    @asynccontextmanager
    async def _order_write(self) -> AsyncIterator[None]:
        # A caller handling a failed aggregate write may still commit other changes.
        await self._connection.execute("SAVEPOINT order_write")
        try:
            yield
        except BaseException as error:
            await self._connection.execute("ROLLBACK TO order_write")
            await self._connection.execute("RELEASE order_write")
            if isinstance(error, sqlite3.IntegrityError):
                if error.sqlite_errorcode in (sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY, sqlite3.SQLITE_CONSTRAINT_UNIQUE):
                    raise Conflict("Order conflicts with existing data.") from error
                raise InvalidInput("Order contains invalid values or references.") from error
            raise
        else:
            await self._connection.execute("RELEASE order_write")

    async def _save_order_children(self, order: OrderDTO) -> None:
        scope = (str(self._business_id), str(order.id))
        await self._connection.executemany(
            """
            INSERT INTO participants (business_id, order_id, telegram_user_id, display_name, status)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (business_id, order_id, telegram_user_id) DO UPDATE SET
                display_name = excluded.display_name, status = excluded.status
            """,
            ((*scope, member.user_id, member.display_name, member.status) for member in order.participants),
        )
        await self._connection.executemany(
            """
            INSERT INTO order_items
                (business_id, order_id, id, catalog_item_id, beneficiary_id, name_snapshot,
                 unit_price_minor, currency, quantity, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (business_id, order_id, id) DO UPDATE SET
                catalog_item_id = excluded.catalog_item_id,
                beneficiary_id = excluded.beneficiary_id,
                name_snapshot = excluded.name_snapshot,
                unit_price_minor = excluded.unit_price_minor,
                currency = excluded.currency,
                quantity = excluded.quantity,
                notes = excluded.notes
            """,
            (
                (
                    *scope, str(item.id), str(item.catalog_item_id), item.beneficiary_id, item.name_snapshot,
                    item.unit_price_snapshot.amount_minor, item.unit_price_snapshot.currency,
                    item.quantity, item.notes,
                )
                for item in order.items
            ),
        )

        stored_items = await self._connection.execute_fetchall(
            "SELECT id FROM order_items WHERE business_id = ? AND order_id = ?", scope
        )
        current_item_ids = {str(item.id) for item in order.items}
        await self._connection.executemany(
            "DELETE FROM order_items WHERE business_id = ? AND order_id = ? AND id = ?",
            ((*scope, row["id"]) for row in stored_items if row["id"] not in current_item_ids),
        )
        stored_members = await self._connection.execute_fetchall(
            "SELECT telegram_user_id FROM participants WHERE business_id = ? AND order_id = ?", scope
        )
        current_member_ids = {participant.user_id for participant in order.participants}
        await self._connection.executemany(
            "DELETE FROM participants WHERE business_id = ? AND order_id = ? AND telegram_user_id = ?",
            ((*scope, row[0]) for row in stored_members if row[0] not in current_member_ids),
        )
