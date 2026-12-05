from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.contracts import Forbidden, NotFound, TenantContext
from app.db.repository import Repository
from app.orders.access import get_chat_order, require_chat_member
from app.payments.base import OutcomeUnknown, PaymentStatus, ProviderUnavailable
from app.payments.service import PaymentService


_INTERVAL = timedelta(minutes=30)
_LIMIT = 3
_BATCH_SIZE = 20

_DUE = """
    SELECT payments.business_id, payments.id, payments.payer_id, orders.chat_id
    FROM payments
    JOIN orders ON orders.business_id = payments.business_id AND orders.id = payments.order_id
    JOIN reminder_orders AS schedule ON schedule.business_id = orders.business_id AND schedule.order_id = orders.id
    JOIN business_chats AS chats ON chats.business_id = orders.business_id AND chats.telegram_chat_id = orders.chat_id
    JOIN business_members AS members
      ON members.business_id = payments.business_id AND members.telegram_user_id = payments.payer_id
    LEFT JOIN financial_attempts AS financial
      ON financial.business_id = payments.business_id AND financial.payment_id = payments.id
    LEFT JOIN reminder_attempts AS reminder
      ON reminder.business_id = payments.business_id AND reminder.payment_id = payments.id
    WHERE payments.status = 'pending' AND schedule.enabled = 1 AND chats.enabled = 1 AND members.enabled = 1
"""


class ReminderService:
    def __init__(self, repository: Repository, payments: PaymentService) -> None:
        self._repository = repository
        self._payments = payments

    async def set_enabled(self, ctx: TenantContext, order_id: UUID, enabled: bool) -> None:
        async with self._repository.transaction(ctx.business_id) as transaction:
            await require_chat_member(transaction, ctx, manager=True)
            await get_chat_order(transaction, ctx, order_id)
            await transaction.set_reminders(order_id, enabled)

    async def run_once(
        self, send: Callable[[int, str], Awaitable[None]], *, now: datetime | None = None,
    ) -> int:
        now = now or datetime.now(timezone.utc)
        async with self._repository.administrative_transaction() as connection:
            rows = await connection.execute_fetchall(
                _DUE + """
                AND coalesce(reminder.attempts, 0) < :limit
                AND (
                    (reminder.next_check_at IS NOT NULL AND julianday(reminder.next_check_at) <= julianday(:now))
                    OR (reminder.next_check_at IS NULL
                        AND julianday(coalesce(financial.updated_at, orders.updated_at)) <= julianday(:cutoff))
                )
                ORDER BY coalesce(julianday(reminder.next_check_at), julianday(financial.updated_at),
                                  julianday(orders.updated_at)), payments.id
                LIMIT :batch
                """,
                {
                    "limit": _LIMIT, "now": now.isoformat(), "cutoff": (now - _INTERVAL).isoformat(),
                    "batch": _BATCH_SIZE,
                },
            )
            await connection.executemany(
                """
                INSERT INTO reminder_attempts (business_id, payment_id, attempts, next_check_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT (business_id, payment_id) DO UPDATE SET
                    attempts = attempts + 1, next_check_at = excluded.next_check_at
                """,
                ((row["business_id"], row["id"], (now + _INTERVAL).isoformat()) for row in rows),
            )

        delivered = 0
        for row in rows:
            ctx = TenantContext(UUID(row["business_id"]), row["payer_id"], row["chat_id"])
            try:
                payment = await self._payments.refresh_payment(ctx, UUID(row["id"]))
            except (Forbidden, NotFound, OutcomeUnknown, ProviderUnavailable):
                continue
            if payment.status != PaymentStatus.PENDING:
                continue
            async with self._repository.administrative_transaction(write=False) as connection:
                current = await connection.execute_fetchall(
                    _DUE + " AND payments.business_id = ? AND payments.id = ?",
                    (row["business_id"], row["id"]),
                )
            if current:
                await send(ctx.actor_id, f"Напоминание о счёте из группы {ctx.chat_id}. Откройте /pay {ctx.chat_id}.")
                delivered += 1
        return delivered
