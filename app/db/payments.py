from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

import aiosqlite

from app.contracts import NotFound
from app.db.models import Money
from app.payments.base import PaymentDTO, PaymentStatus, ProviderPayment


@dataclass(frozen=True)
class PaymentRecord:
    payment: PaymentDTO
    connection_ref: str
    idempotency_key: str
    attempt_state: str | None
    request_json: str | None


@dataclass(frozen=True)
class BeneficiaryPayment:
    beneficiary_id: int
    due_minor: int
    paid_minor: int
    has_invoice: bool
    refunded_minor: int
    refund_pending: bool


class PaymentStore:
    """Payment persistence inside the enclosing business transaction."""

    def __init__(self, connection: aiosqlite.Connection, business_id: UUID) -> None:
        self._connection = connection
        self._business = str(business_id)

    async def get(self, payment_id: UUID) -> PaymentRecord:
        scope = (self._business, str(payment_id))
        rows = await self._connection.execute_fetchall(
            """
            SELECT payments.*, financial_attempts.state, financial_attempts.request_json
            FROM payments LEFT JOIN financial_attempts
              ON financial_attempts.business_id = payments.business_id
             AND financial_attempts.payment_id = payments.id
            WHERE payments.business_id = ? AND payments.id = ?
            """,
            scope,
        )
        if not rows:
            raise NotFound("Payment not found.")
        row = rows[0]
        allocations = await self._connection.execute_fetchall(
            """
            SELECT allocation_id FROM payment_allocations
            WHERE business_id = ? AND payment_id = ? ORDER BY allocation_id
            """,
            scope,
        )
        expires_at = row["expires_at"]
        return PaymentRecord(
            payment=PaymentDTO(
                id=payment_id, order_id=UUID(row["order_id"]), payer_id=row["payer_id"],
                allocation_ids=tuple(UUID(allocation["allocation_id"]) for allocation in allocations),
                mode=row["mode"], status=PaymentStatus(row["status"]), amount=Money(row["amount_minor"], row["currency"]),
                provider_payment_id=row["provider_payment_id"],
                confirmation_url=row["confirmation_url"] if row["status"] == PaymentStatus.PENDING else None,
                expires_at=datetime.fromisoformat(expires_at) if expires_at else None,
            ),
            connection_ref=row["connection_ref"], idempotency_key=row["idempotency_key"],
            attempt_state=row["state"], request_json=row["request_json"],
        )

    async def live_allocations(self, order_id: UUID) -> dict[UUID, UUID]:
        rows = await self._connection.execute_fetchall(
            """
            SELECT allocation_id, payment_id FROM payment_allocations
            WHERE business_id = ? AND order_id = ? AND released_at IS NULL
            """,
            (self._business, str(order_id)),
        )
        return {UUID(row["allocation_id"]): UUID(row["payment_id"]) for row in rows}

    async def prepare(
        self, payment: PaymentDTO, *, connection_ref: str, idempotency_key: str, request_json: str
    ) -> None:
        await self._connection.execute(
            """
            INSERT INTO payments
                (business_id, id, order_id, payer_id, mode, connection_ref, amount_minor, currency, status, idempotency_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'creating', ?)
            """,
            (
                self._business, str(payment.id), str(payment.order_id), payment.payer_id,
                payment.mode, connection_ref, payment.amount.amount_minor, payment.amount.currency, idempotency_key,
            ),
        )
        await self._connection.executemany(
            """
            INSERT INTO payment_allocations (business_id, order_id, payment_id, allocation_id)
            VALUES (?, ?, ?, ?)
            """,
            ((self._business, str(payment.order_id), str(payment.id), str(aid)) for aid in payment.allocation_ids),
        )
        await self._connection.execute(
            """
            INSERT INTO financial_attempts (business_id, idempotency_key, payment_id, state, request_json)
            VALUES (?, ?, ?, 'prepared', ?)
            """,
            (self._business, idempotency_key, str(payment.id), request_json),
        )

    async def claim(self, payment_id: UUID) -> bool:
        async with self._connection.execute(
            """
            UPDATE financial_attempts SET state = 'in_flight', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE business_id = ? AND payment_id = ? AND state = 'prepared'
            """,
            (self._business, str(payment_id)),
        ) as cursor:
            return cursor.rowcount == 1

    async def mark_unknown(self, payment_id: UUID) -> None:
        await self._connection.execute(
            """
            UPDATE financial_attempts SET state = 'unknown', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE business_id = ? AND payment_id = ? AND state = 'in_flight'
            """,
            (self._business, str(payment_id)),
        )

    async def record_response(self, payment_id: UUID, observed: ProviderPayment) -> None:
        expires_at = observed.expires_at
        await self._connection.execute(
            """
            UPDATE payments SET status = ?, provider_payment_id = ?, confirmation_url = ?, expires_at = ?
            WHERE business_id = ? AND id = ?
            """,
            (
                observed.status, observed.provider_payment_id,
                observed.confirmation_url if observed.status == PaymentStatus.PENDING else None,
                expires_at.astimezone(timezone.utc).isoformat() if expires_at is not None else None,
                self._business, str(payment_id),
            ),
        )
        await self._resolve_attempt(payment_id, "resolved")
        if observed.status in (PaymentStatus.CANCELED, PaymentStatus.EXPIRED):
            await self._release(payment_id)

    async def record_rejection(self, payment_id: UUID) -> None:
        await self._connection.execute(
            """
            UPDATE payments SET status = 'canceled', confirmation_url = NULL
            WHERE business_id = ? AND id = ? AND status = 'creating'
            """,
            (self._business, str(payment_id)),
        )
        await self._resolve_attempt(payment_id, "failed")
        await self._release(payment_id)

    async def _resolve_attempt(self, payment_id: UUID, state: str) -> None:
        await self._connection.execute(
            """
            UPDATE financial_attempts SET state = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE business_id = ? AND payment_id = ? AND state IN ('in_flight', 'unknown')
            """,
            (state, self._business, str(payment_id)),
        )

    async def _release(self, payment_id: UUID) -> None:
        await self._connection.execute(
            """
            UPDATE payment_allocations SET released_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE business_id = ? AND payment_id = ? AND released_at IS NULL
            """,
            (self._business, str(payment_id)),
        )

    async def beneficiary_totals(self, order_id: UUID) -> tuple[BeneficiaryPayment, ...]:
        rows = await self._connection.execute_fetchall(
            """
            WITH allocation_refunds AS (
                SELECT splits.payment_id, splits.allocation_id,
                    sum(CASE WHEN refunds.status = 'succeeded' THEN splits.amount_minor ELSE 0 END) AS refunded_minor,
                    max(CASE WHEN refunds.status IN ('submitting', 'pending') THEN 1 ELSE 0 END) AS refund_pending
                FROM refund_splits AS splits JOIN refunds
                  ON refunds.business_id = splits.business_id AND refunds.id = splits.refund_id
                WHERE splits.business_id = :business_id AND refunds.order_id = :order_id
                GROUP BY splits.payment_id, splits.allocation_id
            )
            SELECT allocations.beneficiary_id, sum(allocations.amount_minor) AS due_minor,
                sum(CASE WHEN payments.status IN ('succeeded', 'partially_refunded', 'refunded')
                    THEN allocations.amount_minor ELSE 0 END) AS paid_minor,
                max(CASE WHEN payments.status = 'pending' THEN 1 ELSE 0 END) AS has_invoice,
                sum(coalesce(allocation_refunds.refunded_minor, 0)) AS refunded_minor,
                max(coalesce(allocation_refunds.refund_pending, 0)) AS refund_pending
            FROM allocations
            LEFT JOIN payment_allocations AS reservations
              ON reservations.business_id = allocations.business_id AND reservations.order_id = allocations.order_id
             AND reservations.allocation_id = allocations.id AND reservations.released_at IS NULL
            LEFT JOIN payments ON payments.business_id = reservations.business_id AND payments.id = reservations.payment_id
            LEFT JOIN allocation_refunds ON allocation_refunds.payment_id = reservations.payment_id
                                        AND allocation_refunds.allocation_id = reservations.allocation_id
            WHERE allocations.business_id = :business_id AND allocations.order_id = :order_id
            GROUP BY allocations.beneficiary_id ORDER BY allocations.beneficiary_id
            """,
            {"business_id": self._business, "order_id": str(order_id)},
        )
        return tuple(
            BeneficiaryPayment(
                row["beneficiary_id"], row["due_minor"], row["paid_minor"], bool(row["has_invoice"]),
                row["refunded_minor"], bool(row["refund_pending"]),
            )
            for row in rows
        )
