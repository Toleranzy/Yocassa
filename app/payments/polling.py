from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.contracts import NotFound
from app.db.repository import Repository
from app.payments.base import OutcomeUnknown, ProviderUnavailable
from app.payments.service import PaymentService


_INTERVAL = timedelta(minutes=5)
_IN_FLIGHT_GRACE = timedelta(minutes=1)
_BATCH_SIZE = 20


class PaymentStatusPoller:
    def __init__(self, repository: Repository, payments: PaymentService) -> None:
        self._repository = repository
        self._payments = payments

    async def run_once(self, *, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        async with self._repository.administrative_transaction() as connection:
            rows = await connection.execute_fetchall(
                """
                SELECT payments.business_id, payments.id
                FROM payments
                JOIN financial_attempts AS attempt
                  ON attempt.business_id = payments.business_id AND attempt.payment_id = payments.id
                LEFT JOIN payment_status_checks AS checks
                  ON checks.business_id = payments.business_id AND checks.payment_id = payments.id
                WHERE payments.mode = 'mcp' AND payments.status IN ('creating', 'pending')
                  AND (
                    attempt.state IN ('resolved', 'unknown')
                    OR (attempt.state = 'in_flight' AND julianday(attempt.updated_at) <= julianday(:cutoff))
                  )
                  AND (checks.next_check_at IS NULL OR julianday(checks.next_check_at) <= julianday(:now))
                ORDER BY coalesce(julianday(checks.next_check_at), julianday(attempt.updated_at)),
                         payments.business_id, payments.id
                LIMIT :batch
                """,
                {"now": now.isoformat(), "cutoff": (now - _IN_FLIGHT_GRACE).isoformat(), "batch": _BATCH_SIZE},
            )
            next_check = (now + _INTERVAL).isoformat()
            await connection.executemany(
                """
                INSERT INTO payment_status_checks (business_id, payment_id, next_check_at)
                VALUES (?, ?, ?)
                ON CONFLICT (business_id, payment_id) DO UPDATE SET next_check_at = excluded.next_check_at
                """,
                ((row["business_id"], row["id"], next_check) for row in rows),
            )

        for row in rows:
            try:
                await self._payments.reconcile_mcp_payment(UUID(row["business_id"]), UUID(row["id"]))
            except (NotFound, OutcomeUnknown, ProviderUnavailable):
                continue
