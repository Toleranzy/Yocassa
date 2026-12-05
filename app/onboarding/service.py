import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Literal
from uuid import UUID, uuid4, uuid5

import aiosqlite
from iso4217 import Currency

from app.catalog.importer import parse_price_list
from app.catalog.models import ImportPreview
from app.contracts import Conflict, Forbidden, InvalidInput, NotFound
from app.db.models import CatalogItemDTO, Money
from app.db.repository import Repository, UnitOfWork
from app.onboarding.models import BusinessDTO, SetupDraft, SetupRequest, VerifiedMember
from app.payments.base import ProviderUnavailable


async def _binding(connection: aiosqlite.Connection, chat_id: int):
    rows = await connection.execute_fetchall(
        """
        SELECT chats.business_id, chats.enabled, businesses.currency
        FROM business_chats AS chats JOIN businesses ON businesses.id = chats.business_id
        WHERE chats.telegram_chat_id = ? ORDER BY chats.enabled DESC LIMIT 1
        """,
        (chat_id,),
    )
    if rows and not rows[0]["enabled"]:
        raise Conflict("The group binding was disabled.")
    return rows[0] if rows else None


async def _owner_binding(connection: aiosqlite.Connection, member: VerifiedMember):
    if not member.administrator:
        raise Forbidden("Setup requires a current Telegram administrator.")
    binding = await _binding(connection, member.chat_id)
    if binding is not None:
        owners = await connection.execute_fetchall(
            """
            SELECT 1 FROM business_members
            WHERE business_id = ? AND telegram_user_id = ? AND role = 'owner' AND enabled = 1
            """,
            (binding["business_id"], member.actor_id),
        )
        if not owners:
            raise Forbidden("Only the linked business owner can run setup for this group.")
    return binding


async def _save_user(connection: aiosqlite.Connection, member: VerifiedMember) -> None:
    await connection.execute(
        """
        INSERT INTO users (telegram_user_id, display_name) VALUES (?, ?)
        ON CONFLICT (telegram_user_id) DO UPDATE SET display_name = excluded.display_name
        """,
        (member.actor_id, member.display_name),
    )


async def _draft(connection: aiosqlite.Connection, member: VerifiedMember):
    rows = await connection.execute_fetchall(
        "SELECT * FROM business_setup_drafts WHERE chat_id = ? AND actor_id = ?",
        (member.chat_id, member.actor_id),
    )
    return rows[0] if rows else None


def _setup_request(draft) -> SetupRequest:
    return SetupRequest(draft["name"], draft["currency"], draft["payment_mode"], draft["connection_ref"])


async def _save_catalog(
    connection: aiosqlite.Connection, business_id: UUID, request: SetupRequest, rows: list[dict],
) -> None:
    transaction = UnitOfWork(connection, business_id)
    for row in rows:
        await transaction.upsert_catalog_item(CatalogItemDTO(
            id=uuid5(business_id, row["sku"]), business_id=business_id, sku=row["sku"],
            name=row["name"], description=row["description"],
            price=Money(row["price"]["amount_minor"], request.currency),
            active=row["active"], unit=row["unit"],
        ))


class OnboardingService:
    def __init__(self, repository: Repository, *, mcp_connection_refs: Mapping[int, str] | None = None) -> None:
        self._repository = repository
        self._mcp_connection_refs = dict(mcp_connection_refs or {})

    async def require_setup_owner(self, member: VerifiedMember) -> None:
        async with self._repository.administrative_transaction(write=False) as connection:
            await _owner_binding(connection, member)

    async def select_payment_mode(self, member: VerifiedMember, preview_id: UUID, mode: Literal["mock", "mcp"]) -> UUID:
        if mode not in ("mock", "mcp"):
            raise InvalidInput("Unsupported payment mode.")
        reference = self._mcp_connection_refs.get(member.chat_id) if mode == "mcp" else None
        if mode == "mcp" and not reference:
            raise ProviderUnavailable("An MCP connection alias has not been configured.")
        async with self._repository.administrative_transaction() as connection:
            await _owner_binding(connection, member)
            draft = await _draft(connection, member)
            if draft is None or draft["id"] != str(preview_id) or draft["catalog_json"] is None:
                raise NotFound("This preview is no longer active.")
            new_id = uuid4()
            await connection.execute(
                """
                UPDATE business_setup_drafts SET id = ?, payment_mode = ?, connection_ref = ?
                WHERE chat_id = ? AND actor_id = ?
                """,
                (str(new_id), mode, reference, member.chat_id, member.actor_id),
            )
        return new_id

    async def begin(self, member: VerifiedMember, request: SetupRequest) -> SetupDraft:
        name, currency = request.name.strip(), request.currency.strip().upper()
        if not 1 <= len(name) <= 120 or request.payment_mode not in ("mock", "mcp"):
            raise InvalidInput("Provide a business name and payment mode.")
        try:
            if Currency(currency).exponent is None:
                raise ValueError
        except ValueError as error:
            raise InvalidInput("Use a supported ISO 4217 currency.") from error
        if request.payment_connection_ref is not None:
            raise InvalidInput("Payment connection references come from server settings.")
        reference = self._mcp_connection_refs.get(member.chat_id) if request.payment_mode == "mcp" else None
        if request.payment_mode == "mcp" and not reference:
            raise ProviderUnavailable("An MCP connection alias has not been configured.")
        draft = SetupDraft(uuid4(), replace(request, name=name, currency=currency, payment_connection_ref=reference))

        async with self._repository.administrative_transaction() as connection:
            binding = await _owner_binding(connection, member)
            if binding is not None and binding["currency"] != currency:
                raise Conflict("The currency of an existing business cannot change.")
            await connection.execute(
                """
                INSERT INTO business_setup_drafts
                    (chat_id, actor_id, id, name, currency, payment_mode, connection_ref, catalog_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT (chat_id, actor_id) DO UPDATE SET
                    id = excluded.id, name = excluded.name, currency = excluded.currency,
                    payment_mode = excluded.payment_mode, connection_ref = excluded.connection_ref, catalog_json = NULL
                """,
                (member.chat_id, member.actor_id, str(draft.id), name, currency, request.payment_mode, reference),
            )
        return draft

    async def pending(self, member: VerifiedMember) -> SetupDraft | None:
        async with self._repository.administrative_transaction(write=False) as connection:
            draft = await _draft(connection, member)
            if draft is None:
                return None
            await _owner_binding(connection, member)
            return SetupDraft(UUID(draft["id"]), _setup_request(draft))

    async def has_draft(self, chat_id: int, actor_id: int) -> bool:
        async with self._repository.administrative_transaction(write=False) as connection:
            rows = await connection.execute_fetchall(
                "SELECT 1 FROM business_setup_drafts WHERE chat_id = ? AND actor_id = ?",
                (chat_id, actor_id),
            )
        return bool(rows)

    async def prepare_catalog(
        self, member: VerifiedMember, draft: SetupDraft, data: bytes, *, format: Literal["csv", "markdown"],
    ) -> ImportPreview:
        preview = parse_price_list(data, format=format, currency=draft.request.currency)
        catalog = None if preview.errors else json.dumps([asdict(row) for row in preview.rows], ensure_ascii=False)
        async with self._repository.administrative_transaction() as connection:
            await _owner_binding(connection, member)
            stored = await _draft(connection, member)
            if stored is None or stored["id"] != str(draft.id) or _setup_request(stored) != draft.request:
                raise NotFound("This setup draft is no longer active.")
            await connection.execute(
                """
                UPDATE business_setup_drafts SET id = ?, catalog_json = ?
                WHERE chat_id = ? AND actor_id = ?
                """,
                (str(preview.id), catalog, member.chat_id, member.actor_id),
            )
        return preview

    async def confirm(self, member: VerifiedMember, preview_id: UUID) -> BusinessDTO:
        async with self._repository.administrative_transaction() as connection:
            binding = await _owner_binding(connection, member)
            draft = await _draft(connection, member)
            if draft is None or draft["id"] != str(preview_id) or draft["catalog_json"] is None:
                raise NotFound("This setup preview is no longer active.")
            request = _setup_request(draft)
            if request.payment_mode == "mcp" and request.payment_connection_ref != self._mcp_connection_refs.get(member.chat_id):
                raise Conflict("The configured MCP connection alias changed.")
            if binding is None:
                business_id = await self._create_business(connection, member, request)
            else:
                business_id = UUID(binding["business_id"])
                if binding["currency"] != request.currency:
                    raise Conflict("The currency of an existing business cannot change.")
                await connection.execute(
                    "UPDATE businesses SET name = ? WHERE id = ?", (request.name, str(business_id)),
                )

            await self._save_payment_mode(connection, business_id, request)
            await _save_catalog(connection, business_id, request, json.loads(draft["catalog_json"]))
            await connection.execute(
                "DELETE FROM business_setup_drafts WHERE chat_id = ?", (member.chat_id,),
            )
        return BusinessDTO(business_id, request.name, request.currency, request.payment_mode)

    async def _create_business(
        self, connection: aiosqlite.Connection, member: VerifiedMember, request: SetupRequest,
    ) -> UUID:
        business_id = uuid4()
        await _save_user(connection, member)
        await connection.execute(
            "INSERT INTO businesses (id, name, currency) VALUES (?, ?, ?)",
            (str(business_id), request.name, request.currency),
        )
        await connection.execute(
            "INSERT INTO business_chats (business_id, telegram_chat_id) VALUES (?, ?)",
            (str(business_id), member.chat_id),
        )
        await connection.execute(
            "INSERT INTO business_members (business_id, telegram_user_id, role) VALUES (?, ?, 'owner')",
            (str(business_id), member.actor_id),
        )
        return business_id

    async def _save_payment_mode(
        self, connection: aiosqlite.Connection, business_id: UUID, request: SetupRequest,
    ) -> None:
        business = str(business_id)
        configs = await connection.execute_fetchall(
            "SELECT payment_mode, connection_ref FROM business_payment_configs WHERE business_id = ?", (business,),
        )
        old = tuple(configs[0]) if configs else ("mock", None)
        new = (request.payment_mode, request.payment_connection_ref)
        if old != new:
            outstanding = await connection.execute_fetchall(
                """
                SELECT 1 FROM payments WHERE business_id = ? AND status IN ('creating', 'pending')
                UNION ALL
                SELECT 1 FROM refunds WHERE business_id = ? AND status IN ('submitting', 'pending')
                LIMIT 1
                """,
                (business, business),
            )
            if outstanding:
                raise Conflict("Settle outstanding invoices and refunds before changing the payment connection.")
        await connection.execute(
            """
            INSERT INTO business_payment_configs (business_id, payment_mode, connection_ref)
            VALUES (?, ?, ?) ON CONFLICT (business_id) DO UPDATE SET
                payment_mode = excluded.payment_mode, connection_ref = excluded.connection_ref
            """,
            (business, *new),
        )

    async def join(self, member: VerifiedMember) -> None:
        async with self._repository.administrative_transaction() as connection:
            binding = await _binding(connection, member.chat_id)
            if binding is None:
                raise NotFound("This group has no business yet.")
            await _save_user(connection, member)
            await connection.execute(
                """
                INSERT INTO business_members (business_id, telegram_user_id, role)
                VALUES (?, ?, 'participant') ON CONFLICT DO NOTHING
                """,
                (binding["business_id"], member.actor_id),
            )
            rows = await connection.execute_fetchall(
                "SELECT enabled FROM business_members WHERE business_id = ? AND telegram_user_id = ?",
                (binding["business_id"], member.actor_id),
            )
            if not rows[0]["enabled"]:
                raise Forbidden("This business membership is disabled.")
