from dataclasses import replace

import aiosqlite
import pytest

from app.catalog.service import CatalogService
from app.contracts import Conflict, Forbidden, InvalidInput, NotFound, RequestKey
from app.db.models import Money
from app.db.repository import Repository
from app.onboarding.models import SetupRequest, VerifiedMember
from app.onboarding.service import OnboardingService
from app.orders.commands import AddItem
from app.orders.service import OrderService
from app.payments.base import ProviderUnavailable
from app.payments.mock import MockPaymentProvider
from app.payments.service import PaymentService


OWNER = VerifiedMember(-1001001, 101, "Owner", True)
MEMBER = VerifiedMember(OWNER.chat_id, 102, "Member", False)


async def preview(service, request, amount):
    draft = await service.begin(OWNER, request)
    result = await service.prepare_catalog(
        OWNER, draft, f"sku,name,price,currency\nTEA,Чай,{amount},RUB\n".encode(), format="csv",
    )
    assert not result.errors
    return result.id


@pytest.mark.asyncio
async def test_owner_catalog_update_preserves_identity_and_existing_order(tmp_path):
    repository = Repository(tmp_path / "setup.sqlite3")
    await repository.initialize()
    service = OnboardingService(repository)
    first = await service.confirm(OWNER, await preview(service, SetupRequest("Tea", "RUB", "mock"), 100))
    await service.join(MEMBER)
    context = await repository.resolve_telegram_context(MEMBER.actor_id, OWNER.chat_id)
    catalog = CatalogService(repository)
    item, = await catalog.search(context, "TEA")
    orders = OrderService(repository)
    order = await orders.create(context, key=RequestKey("create"))
    order = await orders.edit(
        context, order.id, AddItem(item.id, MEMBER.actor_id, 1), expected_version=1, key=RequestKey("tea"),
    )

    second = await service.confirm(OWNER, await preview(service, SetupRequest("New Tea", "RUB", "mock"), 125))
    repriced, = await catalog.search(context, "TEA")
    assert second.id == first.id and second.name == "New Tea"
    assert repriced.id == item.id and repriced.price == Money(12500, "RUB")
    assert await orders.get(context, order.id) == order
    assert order.total == Money(10000, "RUB")
    with pytest.raises(Conflict):
        await service.begin(OWNER, SetupRequest("New Tea", "EUR", "mock"))


@pytest.mark.asyncio
async def test_payment_mode_change_rolls_back_with_unfinished_invoice(tmp_path):
    repository = Repository(tmp_path / "setup.sqlite3")
    await repository.initialize()
    service = OnboardingService(repository, mcp_connection_refs={OWNER.chat_id: "tea_mcp"})
    first = await service.confirm(OWNER, await preview(service, SetupRequest("Tea", "RUB", "mock"), 100))
    context = await repository.resolve_telegram_context(OWNER.actor_id, OWNER.chat_id)
    catalog = CatalogService(repository)
    item, = await catalog.search(context, "TEA")
    orders = OrderService(repository)
    order = await orders.create(context, key=RequestKey("create"))
    order = await orders.edit(
        context, order.id, AddItem(item.id, OWNER.actor_id, 1), expected_version=1, key=RequestKey("tea"),
    )
    order = await orders.request_confirmation(context, order.id, expected_version=order.version, key=RequestKey("ready"))
    order = await orders.confirm(context, order.id, expected_version=order.version, key=RequestKey("confirm"))
    payment = PaymentService(repository, MockPaymentProvider())
    allocations = await orders.allocations(context, order.id)
    await payment.issue_invoice(
        context, order.id, tuple(row.id for row in allocations), expected_version=order.version, key=RequestKey("bill"),
    )

    update = await preview(service, SetupRequest("Changed Tea", "RUB", "mcp"), 150)
    with pytest.raises(Conflict, match="outstanding"):
        await service.confirm(OWNER, update)
    unchanged, = await catalog.search(context, "TEA")
    assert unchanged == item
    async with repository.transaction(first.id, write=False) as transaction:
        assert await transaction.get_payment_configuration() == ("mock", None)
    assert (await service.pending(OWNER)).id == update


@pytest.mark.asyncio
async def test_connection_reference_is_server_scoped_and_join_does_not_restore_revoked_access(tmp_path):
    path = tmp_path / "setup.sqlite3"
    repository = Repository(path)
    await repository.initialize()
    service = OnboardingService(repository, mcp_connection_refs={-1002002: "other_mcp"})
    with pytest.raises(ProviderUnavailable):
        await service.begin(OWNER, SetupRequest("Tea", "RUB", "mcp"))
    with pytest.raises(InvalidInput):
        await service.begin(OWNER, SetupRequest("Tea", "RUB", "mcp", "other_mcp"))

    business = await service.confirm(OWNER, await preview(service, SetupRequest("Tea", "RUB", "mock"), 100))
    await service.join(MEMBER)
    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            "UPDATE business_members SET enabled = 0 WHERE business_id = ? AND telegram_user_id = ?",
            (str(business.id), MEMBER.actor_id),
        )
        await connection.commit()
    with pytest.raises(Forbidden):
        await service.join(replace(MEMBER, administrator=True))
    with pytest.raises(NotFound):
        await repository.resolve_telegram_context(MEMBER.actor_id, MEMBER.chat_id)
