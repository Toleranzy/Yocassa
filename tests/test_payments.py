import asyncio
from dataclasses import replace
from uuid import UUID

import aiosqlite
import pytest
import pytest_asyncio

from app.contracts import Conflict, Forbidden, InvalidInput, InvalidTransition, NotFound, RequestKey, TenantContext
from app.db.models import Money, OrderStatus, ParticipantStatus
from app.db.repository import Repository
from app.orders.commands import AddItem, ChangeItem
from app.orders.service import OrderService
from app.payments.base import OutcomeUnknown, PaymentStatus, ProviderUnavailable
from app.payments.mock import MockPaymentProvider
from app.payments.service import PaymentService


SHOP = UUID(int=1)
OWNER = TenantContext(SHOP, 101, -1001)
ALICE = replace(OWNER, actor_id=102)
BOB = replace(OWNER, actor_id=103)
OTHER_CHAT = replace(OWNER, chat_id=-1002)
OUTSIDER = TenantContext(UUID(int=2), 201, -2001)
TEA = UUID(int=31)


@pytest_asyncio.fixture
async def checkout(tmp_path):
    path = tmp_path / "checkout.sqlite3"
    repository = Repository(path)
    await repository.initialize()
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.executemany(
            "INSERT INTO users (telegram_user_id, display_name) VALUES (?, ?)",
            [(ctx.actor_id, str(ctx.actor_id)) for ctx in (OWNER, ALICE, BOB, OUTSIDER)],
        )
        await connection.executemany(
            "INSERT INTO businesses (id, name, currency) VALUES (?, ?, 'RUB')",
            [(str(SHOP), "Cafe"), (str(OUTSIDER.business_id), "Other cafe")],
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
        await connection.execute(
            """
            INSERT INTO catalog_items (business_id, id, sku, name, unit_price_minor, currency)
            VALUES (?, ?, 'TEA', 'Tea', 1299, 'RUB')
            """,
            (str(SHOP), str(TEA)),
        )
        await connection.commit()
    return path, repository, OrderService(repository)


async def confirmed_order(orders, *, one_payer=False):
    draft = await orders.create(ALICE, key=RequestKey("create"))
    first = await orders.edit(
        ALICE, draft.id, AddItem(TEA, ALICE.actor_id, 2), expected_version=1, key=RequestKey("alice"),
    )
    collecting = await orders.edit(
        BOB, first.id, AddItem(TEA, BOB.actor_id, 1), expected_version=2, key=RequestKey("bob"),
    )
    ready = await orders.request_confirmation(OWNER, collecting.id, expected_version=3, key=RequestKey("ready"))
    order = await orders.confirm(
        OWNER, ready.id, expected_version=4, key=RequestKey("confirm"),
        payer_by_beneficiary={ALICE.actor_id: BOB.actor_id} if one_payer else None,
    )
    allocations = {a.beneficiary_id: a.id for a in await orders.allocations(OWNER, order.id)}
    return order, allocations


def participant_statuses(order):
    return {participant.user_id: participant.status for participant in order.participants}


@pytest.mark.asyncio
async def test_one_payer_can_settle_multiple_beneficiaries_and_replay(checkout):
    _, repository, orders = checkout
    order, allocations = await confirmed_order(orders, one_payer=True)
    provider = MockPaymentProvider()
    service = PaymentService(repository, provider)
    selection = tuple(allocations.values())
    key = RequestKey("combined")
    with pytest.raises(Forbidden):
        await service.issue_invoice(ALICE, order.id, selection, expected_version=order.version, key=key)
    payment = await service.issue_invoice(BOB, order.id, selection, expected_version=order.version, key=key)
    assert payment.mode == "mock"
    assert payment.status == PaymentStatus.PENDING
    assert payment.amount == Money(3897, "RUB")
    assert payment.confirmation_url.startswith("https://payments.invalid/mock/")
    assert (await service.get_payment(OWNER, payment.id)).confirmation_url is None
    with pytest.raises(Forbidden):
        await service.get_payment(ALICE, payment.id)
    with pytest.raises(NotFound):
        await service.get_payment(OTHER_CHAT, payment.id)
    with pytest.raises(NotFound):
        await service.get_payment(OUTSIDER, payment.id)

    pending = await orders.get(OWNER, order.id)
    assert set(participant_statuses(pending).values()) == {ParticipantStatus.INVOICED}
    assert await service.issue_invoice(
        BOB, order.id, tuple(reversed(selection)), expected_version=order.version, key=key,
    ) == payment
    assert await service.issue_invoice(
        BOB, order.id, selection, expected_version=order.version, key=RequestKey("show-link"),
    ) == payment
    with pytest.raises(Conflict):
        await service.issue_invoice(
            BOB, order.id, selection[:1], expected_version=pending.version, key=RequestKey("overlap"),
        )
    with pytest.raises(InvalidTransition):
        await orders.edit(
            BOB, order.id, ChangeItem(order.items[0].id, quantity=5),
            expected_version=pending.version, key=RequestKey("edit"),
        )
    with pytest.raises(InvalidTransition, match="correction"):
        await orders.cancel_unpaid(OWNER, order.id, expected_version=pending.version, key=RequestKey("cancel"))

    provider.set_status(payment.provider_payment_id, PaymentStatus.SUCCEEDED)
    paid = await service.refresh_payment(BOB, payment.id)
    assert paid.status == PaymentStatus.SUCCEEDED and paid.confirmation_url is None
    closed = await orders.get(OWNER, order.id)
    assert closed.status == OrderStatus.PAID and closed.total == order.total
    assert set(participant_statuses(closed).values()) == {ParticipantStatus.PAID}
    assert await service.refresh_payment(OWNER, payment.id) == paid
    assert await service.issue_invoice(BOB, order.id, selection, expected_version=order.version, key=key) == paid
    events = [event for event in await orders.history(OWNER, order.id) if event.event_type == "payment.status"]
    assert [event.payload["status"] for event in events] == ["pending", "succeeded"]


@pytest.mark.asyncio
async def test_partial_payment_and_expired_invoice_reissue_preserve_history(checkout):
    _, repository, orders = checkout
    order, allocations = await confirmed_order(orders)
    provider = MockPaymentProvider()
    service = PaymentService(repository, provider)

    alice = await service.issue_invoice(
        ALICE, order.id, (allocations[ALICE.actor_id],), expected_version=order.version, key=RequestKey("alice"),
    )
    provider.set_status(alice.provider_payment_id, PaymentStatus.SUCCEEDED)
    await service.refresh_payment(ALICE, alice.id)
    partial = await orders.get(OWNER, order.id)
    assert partial.status == OrderStatus.PARTIALLY_PAID
    assert participant_statuses(partial) == {ALICE.actor_id: ParticipantStatus.PAID, BOB.actor_id: ParticipantStatus.PENDING}

    bob_key = RequestKey("bob-invoice")
    selection = (allocations[BOB.actor_id],)
    bob = await service.issue_invoice(BOB, order.id, selection, expected_version=partial.version, key=bob_key)
    provider.set_status(bob.provider_payment_id, PaymentStatus.EXPIRED)
    expired = await service.refresh_payment(BOB, bob.id)
    assert expired.status == PaymentStatus.EXPIRED
    after_expiry = await orders.get(OWNER, order.id)
    assert after_expiry.status == OrderStatus.PARTIALLY_PAID
    assert participant_statuses(after_expiry)[BOB.actor_id] == ParticipantStatus.PENDING
    assert await service.issue_invoice(
        BOB, order.id, selection, expected_version=partial.version, key=bob_key,
    ) == expired

    replacement = await service.issue_invoice(
        BOB, order.id, selection, expected_version=after_expiry.version, key=RequestKey("new-invoice"),
    )
    assert replacement.id != bob.id and replacement.amount == expired.amount == Money(1299, "RUB")
    assert await service.get_payment(BOB, bob.id) == expired
    provider.set_status(replacement.provider_payment_id, PaymentStatus.SUCCEEDED)
    await service.refresh_payment(BOB, replacement.id)
    assert (await orders.get(OWNER, order.id)).status == OrderStatus.PAID


@pytest.mark.asyncio
async def test_definite_rejection_releases_reservation_and_separate_payer_can_retry(checkout):
    path, repository, orders = checkout
    order, allocations = await confirmed_order(orders)
    chosen = (allocations[ALICE.actor_id],)
    key = RequestKey("unavailable")
    broken = PaymentService(repository, MockPaymentProvider(outcome="unavailable"))
    with pytest.raises(ProviderUnavailable):
        await broken.issue_invoice(ALICE, order.id, chosen, expected_version=order.version, key=key)
    rejected = await broken.issue_invoice(ALICE, order.id, chosen, expected_version=order.version, key=key)
    assert rejected.status == PaymentStatus.CANCELED and rejected.provider_payment_id is None

    healthy = PaymentService(repository, MockPaymentProvider(outcome="succeeded"))
    retried = await healthy.issue_invoice(
        ALICE, order.id, chosen, expected_version=order.version, key=RequestKey("after-rejection"),
    )
    assert retried.status == PaymentStatus.SUCCEEDED and retried.id != rejected.id
    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall(
            "SELECT state FROM financial_attempts WHERE payment_id = ?", (str(rejected.id),),
        ) == [("failed",)]
        assert await connection.execute_fetchall(
            "SELECT count(*) FROM payment_allocations WHERE allocation_id = ? AND released_at IS NULL",
            (str(chosen[0]),),
        ) == [(1,)]


class DelayedProvider(MockPaymentProvider):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = 0

    async def create_payment(self, request, *, idempotency_key):
        self.calls += 1
        self.started.set()
        await self.finish.wait()
        return await super().create_payment(request, idempotency_key=idempotency_key)


@pytest.mark.asyncio
async def test_parallel_requests_claim_once_without_holding_db_lock(checkout):
    _, repository, orders = checkout
    order, allocations = await confirmed_order(orders, one_payer=True)
    provider = DelayedProvider()
    service = PaymentService(repository, provider)
    args = (BOB, order.id, tuple(allocations.values()))
    first = asyncio.create_task(service.issue_invoice(*args, expected_version=order.version, key=RequestKey("first")))
    try:
        await asyncio.wait_for(provider.started.wait(), timeout=3)
        repeated = await asyncio.wait_for(
            service.issue_invoice(*args, expected_version=order.version, key=RequestKey("second")), timeout=2,
        )
        assert repeated.status == PaymentStatus.CREATING
        with pytest.raises(OutcomeUnknown):
            await service.refresh_payment(BOB, repeated.id)
        with pytest.raises(Conflict):
            await service.issue_invoice(
                BOB, order.id, (allocations[ALICE.actor_id],),
                expected_version=order.version, key=RequestKey("overlap"),
            )
    finally:
        provider.finish.set()
        result = await first
    assert result.status == PaymentStatus.PENDING
    assert result.id == repeated.id and provider.calls == 1


class LostResponseProvider(MockPaymentProvider):
    def __init__(self):
        super().__init__(outcome="succeeded")
        self.calls = 0

    async def create_payment(self, request, *, idempotency_key):
        self.calls += 1
        await super().create_payment(request, idempotency_key=idempotency_key)
        raise TimeoutError("simulated lost response")


@pytest.mark.asyncio
async def test_lost_response_reconciles_without_resubmitting(checkout):
    path, repository, orders = checkout
    order, allocations = await confirmed_order(orders)
    provider = LostResponseProvider()
    service = PaymentService(repository, provider)
    chosen = (allocations[ALICE.actor_id],)
    key = RequestKey("timeout")
    with pytest.raises(OutcomeUnknown):
        await service.issue_invoice(ALICE, order.id, chosen, expected_version=order.version, key=key)
    replayed = await service.issue_invoice(ALICE, order.id, chosen, expected_version=order.version, key=key)
    assert replayed.status == PaymentStatus.CREATING
    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall("SELECT state FROM financial_attempts") == [("unknown",)]
    reconciled = await PaymentService(Repository(path), provider).refresh_payment(ALICE, replayed.id)
    assert reconciled.status == PaymentStatus.SUCCEEDED and provider.calls == 1
    assert (await orders.get(OWNER, order.id)).status == OrderStatus.PARTIALLY_PAID


class WrongAmountProvider(MockPaymentProvider):
    async def create_payment(self, request, *, idempotency_key):
        payment = await super().create_payment(request, idempotency_key=idempotency_key)
        return replace(payment, amount=Money(payment.amount.amount_minor + 1, payment.amount.currency))


@pytest.mark.asyncio
async def test_mismatched_response_leaves_amount_and_reservation_intact(checkout):
    _, repository, orders = checkout
    order, allocations = await confirmed_order(orders)
    provider = WrongAmountProvider(outcome="succeeded")
    service = PaymentService(repository, provider)
    selection = (allocations[ALICE.actor_id],)
    key = RequestKey("wrong-amount")
    with pytest.raises(OutcomeUnknown):
        await service.issue_invoice(ALICE, order.id, selection, expected_version=order.version, key=key)
    payment = await service.issue_invoice(ALICE, order.id, selection, expected_version=order.version, key=key)
    assert payment.amount == Money(2598, "RUB") and payment.status == PaymentStatus.CREATING
    assert (await orders.get(OWNER, order.id)).status == OrderStatus.CONFIRMED
    assert (await service.refresh_payment(ALICE, payment.id)).status == PaymentStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_draft_stale_version_and_bad_allocation_selections_are_rejected(checkout):
    _, repository, orders = checkout
    order, allocations = await confirmed_order(orders)
    service = PaymentService(repository, MockPaymentProvider())
    selected = (allocations[ALICE.actor_id],)
    key = RequestKey("bad")
    with pytest.raises(InvalidInput):
        await service.issue_invoice(ALICE, order.id, selected * 2, expected_version=order.version, key=key)
    with pytest.raises(NotFound):
        await service.issue_invoice(ALICE, order.id, (UUID(int=999),), expected_version=order.version, key=key)
    with pytest.raises(Conflict):
        await service.issue_invoice(ALICE, order.id, selected, expected_version=order.version - 1, key=key)
    draft = await orders.create(OTHER_CHAT, key=RequestKey("draft-other"))
    with pytest.raises(InvalidTransition):
        await service.issue_invoice(OTHER_CHAT, draft.id, selected, expected_version=draft.version, key=key)


@pytest.mark.asyncio
async def test_db_failure_after_provider_success_keeps_reservation_until_reconciled(checkout):
    path, repository, orders = checkout
    order, allocations = await confirmed_order(orders)
    provider = MockPaymentProvider(outcome="succeeded")
    service = PaymentService(repository, provider)
    selection = (allocations[ALICE.actor_id],)
    key = RequestKey("provider-succeeded-db-failed")
    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            """
            CREATE TRIGGER reject_payment_event BEFORE INSERT ON order_events
            WHEN NEW.event_type = 'payment.status' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
            """
        )
    with pytest.raises(OutcomeUnknown):
        await service.issue_invoice(ALICE, order.id, selection, expected_version=order.version, key=key)
    payment = await service.issue_invoice(ALICE, order.id, selection, expected_version=order.version, key=key)
    assert payment.status == PaymentStatus.CREATING and payment.provider_payment_id is None
    assert (await orders.get(OWNER, order.id)).status == OrderStatus.CONFIRMED

    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall(
            "SELECT count(*) FROM payment_allocations WHERE released_at IS NULL",
        ) == [(1,)]
        await connection.execute("DROP TRIGGER reject_payment_event")
    assert (await service.refresh_payment(ALICE, payment.id)).status == PaymentStatus.SUCCEEDED


class DelayedStatusProvider(MockPaymentProvider):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.finish = asyncio.Event()

    async def get_payment(self, provider_payment_id):
        observed = await super().get_payment(provider_payment_id)
        if observed.status == PaymentStatus.PENDING:
            self.started.set()
            await self.finish.wait()
        return observed


@pytest.mark.asyncio
async def test_late_pending_observation_cannot_regress_succeeded_payment(checkout):
    _, repository, orders = checkout
    order, allocations = await confirmed_order(orders, one_payer=True)
    provider = DelayedStatusProvider()
    service = PaymentService(repository, provider)
    invoice = await service.issue_invoice(
        BOB, order.id, tuple(allocations.values()), expected_version=order.version, key=RequestKey("late-status"),
    )
    delayed = asyncio.create_task(service.refresh_payment(BOB, invoice.id))
    try:
        await asyncio.wait_for(provider.started.wait(), timeout=3)
        provider.set_status(invoice.provider_payment_id, PaymentStatus.SUCCEEDED)
        succeeded = await service.refresh_payment(BOB, invoice.id)
    finally:
        provider.finish.set()
        late = await delayed
    assert late == succeeded and late.status == PaymentStatus.SUCCEEDED
    assert (await orders.get(OWNER, order.id)).status == OrderStatus.PAID
