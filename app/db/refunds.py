from dataclasses import dataclass
from uuid import UUID

import aiosqlite

from app.contracts import NotFound
from app.db.models import Money
from app.payments.base import ProviderRefund, RefundDTO, RefundSplit, RefundStatus


@dataclass(frozen=True)
class RefundRecord:
    refund: RefundDTO
    requested_by: int | None
    reason: str
    key: str | None


class RefundStore:
    def __init__(self, connection: aiosqlite.Connection, business_id: UUID) -> None:
        self._connection = connection
        self._business = str(business_id)

    async def get(self, refund_id: UUID) -> RefundRecord:
        rows = await self._connection.execute_fetchall(
            """
            SELECT refunds.*, payments.currency FROM refunds
            JOIN payments ON payments.business_id = refunds.business_id AND payments.id = refunds.payment_id
            WHERE refunds.business_id = ? AND refunds.id = ?
            """,
            (self._business, str(refund_id)),
        )
        if not rows:
            raise NotFound("Refund not found.")
        row = rows[0]
        return RefundRecord(
            RefundDTO(
                refund_id, UUID(row["payment_id"]), Money(row["amount_minor"], row["currency"]),
                RefundStatus(row["status"]), row["approved_by"], row["provider_refund_id"],
            ),
            row["requested_by"], row["reason"], row["idempotency_key"],
        )

    async def request(
        self, refund_id: UUID, payment_id: UUID, order_id: UUID, actor_id: int,
        reason: str, splits: tuple[RefundSplit, ...],
    ) -> None:
        await self._connection.execute(
            """
            INSERT INTO refunds
                (business_id, id, order_id, payment_id, amount_minor, status, reason, requested_by)
            VALUES (?, ?, ?, ?, ?, 'awaiting_approval', ?, ?)
            """,
            (
                self._business, str(refund_id), str(order_id), str(payment_id),
                sum(split.amount.amount_minor for split in splits), reason, actor_id,
            ),
        )
        await self._connection.executemany(
            """
            INSERT INTO refund_splits (business_id, refund_id, payment_id, allocation_id, amount_minor)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                (self._business, str(refund_id), str(payment_id), str(split.allocation_id), split.amount.amount_minor)
                for split in splits
            ),
        )

    async def requested_amounts(self, refund_id: UUID) -> dict[UUID, int]:
        rows = await self._connection.execute_fetchall(
            "SELECT allocation_id, amount_minor FROM refund_splits WHERE business_id = ? AND refund_id = ?",
            (self._business, str(refund_id)),
        )
        return {UUID(row["allocation_id"]): row["amount_minor"] for row in rows}

    async def pending_in_chat(self, chat_id: int) -> tuple[UUID, ...]:
        rows = await self._connection.execute_fetchall(
            """
            SELECT refunds.id FROM refunds
            JOIN orders ON orders.business_id = refunds.business_id AND orders.id = refunds.order_id
            WHERE refunds.business_id = ? AND orders.chat_id = ?
              AND refunds.status IN ('awaiting_approval', 'submitting', 'pending')
            ORDER BY refunds.id
            """,
            (self._business, chat_id),
        )
        return tuple(UUID(row["id"]) for row in rows)

    async def decline(self, refund_id: UUID) -> None:
        await self._connection.execute(
            "UPDATE refunds SET status = 'failed' WHERE business_id = ? AND id = ? AND status = 'awaiting_approval'",
            (self._business, str(refund_id)),
        )

    async def reserved_amounts(self, payment_id: UUID) -> dict[UUID, int]:
        rows = await self._connection.execute_fetchall(
            """
            SELECT splits.allocation_id, sum(splits.amount_minor) AS reserved
            FROM refund_splits AS splits JOIN refunds
              ON refunds.business_id = splits.business_id AND refunds.id = splits.refund_id
            WHERE splits.business_id = ? AND splits.payment_id = ?
              AND refunds.status IN ('submitting', 'pending', 'succeeded')
            GROUP BY splits.allocation_id
            """,
            (self._business, str(payment_id)),
        )
        return {UUID(row["allocation_id"]): row["reserved"] for row in rows}

    async def reserve(self, refund_id: UUID, actor_id: int, key: str, request_json: str) -> None:
        await self._connection.execute(
            """
            UPDATE refunds SET status = 'submitting', approved_by = ?, idempotency_key = ?
            WHERE business_id = ? AND id = ?
            """,
            (actor_id, key, self._business, str(refund_id)),
        )
        await self._connection.execute(
            """
            INSERT INTO financial_attempts (business_id, refund_id, idempotency_key, state, request_json)
            VALUES (?, ?, ?, 'in_flight', ?)
            """,
            (self._business, str(refund_id), key, request_json),
        )

    async def mark_unknown(self, refund_id: UUID) -> None:
        await self._set_attempt_state(refund_id, "unknown")

    async def _set_attempt_state(self, refund_id: UUID, value: str) -> None:
        await self._connection.execute(
            """
            UPDATE financial_attempts SET state = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE business_id = ? AND refund_id = ? AND state IN ('in_flight', 'unknown')
            """,
            (value, self._business, str(refund_id)),
        )

    async def record_response(self, refund_id: UUID, observed: ProviderRefund | None) -> None:
        status = observed.status if observed is not None else RefundStatus.FAILED
        await self._connection.execute(
            """
            UPDATE refunds SET status = ?, provider_refund_id = coalesce(?, provider_refund_id)
            WHERE business_id = ? AND id = ?
            """,
            (status, observed.provider_refund_id if observed else None, self._business, str(refund_id)),
        )
        await self._set_attempt_state(refund_id, "failed" if status == RefundStatus.FAILED else "resolved")

    async def update_payment_total(self, payment_id: UUID) -> None:
        await self._connection.execute(
            """
            UPDATE payments
            SET status = CASE WHEN amount_minor = (
                SELECT sum(amount_minor) FROM refunds
                WHERE business_id = payments.business_id AND payment_id = payments.id AND status = 'succeeded'
            ) THEN 'refunded' ELSE 'partially_refunded' END
            WHERE business_id = ? AND id = ?
            """,
            (self._business, str(payment_id)),
        )

    async def order_requires_correction(self, order_id: UUID) -> bool:
        rows = await self._connection.execute_fetchall(
            """
            SELECT 1 FROM payments WHERE business_id = ? AND order_id = ?
              AND status NOT IN ('canceled', 'expired', 'refunded') LIMIT 1
            """,
            (self._business, str(order_id)),
        )
        return bool(rows)
