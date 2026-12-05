"""Synthetic MCP schemas and responses. No YooKassa requests leave the process."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.db.models import Money
from app.payments.base import (
    CreatePaymentRequest, CreateRefundRequest, FinancialOperation, Found, OutcomeUnknown,
    PaymentCapability, PaymentStatus, ProviderUnavailable, ReceiptLine, Unresolved,
)
from app.payments.connections import build_payment_connections
from app.payments.mock import MockPaymentProvider
from app.payments.yookassa_mcp import YOOKASSA_MCP_URL, YooKassaMCPProvider


REFERENCE = UUID(int=17)
KEY = f"invoice:{REFERENCE}"
STRING = {"type": "string"}


def tool(name, fields, required):
    return {
        "name": name,
        "inputSchema": {
            "type": "object", "properties": fields, "required": required, "additionalProperties": False,
        },
    }


CREATE_TOOL = tool(
    "create_payment",
    {
        "amount": {"type": "object", "properties": {"value": STRING, "currency": STRING},
                   "required": ["value", "currency"], "additionalProperties": False},
        "description": {**STRING, "maxLength": 128},
        "capture": {"type": "boolean"},
        "idempotency_key": STRING,
    },
    ["amount", "description", "capture", "idempotency_key"],
)
GET_TOOL = tool("get_payment", {"payment_id": STRING}, ["payment_id"])
LIST_TOOL = tool("get_payments_list", {"limit": {"type": "integer"}, "cursor": STRING}, [])
REFUND_STATUS_TOOL = tool("get_refund", {"refund_id": STRING}, ["refund_id"])
LIVE_PAYMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "id": STRING, "description": STRING, "status": STRING, "created_at": STRING,
        "amount": {"type": "object"}, "confirmation_url": STRING,
    },
    "required": ["id", "amount", "created_at", "status"],
}
LIVE_CREATE_TOOL = {**CREATE_TOOL, "outputSchema": LIVE_PAYMENT_SCHEMA}
LIVE_GET_TOOL = {**tool("get_payment", {"id": STRING}, ["id"]), "outputSchema": LIVE_PAYMENT_SCHEMA}
LIVE_LIST_TOOL = tool("get_payments", {"limit": {"type": "integer"}, "next_cursor": STRING}, [])


def request(amount=Money(12345, "RUB")):
    return CreatePaymentRequest(REFERENCE, amount, "Заказ для теста", (ReceiptLine("Товар", amount, 1),))


def payment(*, status="pending", value="123.45", reference=REFERENCE, identifier="fixture-payment", link=True):
    return {
        "id": identifier,
        "description": f"Тест [yocassa:{reference}]",
        "status": status, "paid": status == "succeeded", "amount": {"value": value, "currency": "RUB"},
        "confirmation": {"confirmation_url": "https://yookassa.ru/checkout/fixture"} if link else None,
    }


def live_payment(*, status="pending", reference=REFERENCE, identifier="fixture-payment"):
    result = payment(status=status, reference=reference, identifier=identifier)
    result["created_at"] = "2026-01-02T03:04:05Z"
    confirmation_url = result.pop("confirmation")["confirmation_url"]
    if status == "pending":
        result["confirmation_url"] = confirmation_url
    del result["paid"]
    return result


class SyntheticServer:
    def __init__(self, *, tools=None, response=None):
        self.tools = tools if tools is not None else [CREATE_TOOL, GET_TOOL, LIST_TOOL, REFUND_STATUS_TOOL]
        self.response = response
        self.calls = []
        self.methods = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == YOOKASSA_MCP_URL
        assert request.headers["Authorization"] == "Bearer fixture-token"
        body = json.loads(request.content)
        method = body["method"]
        self.methods.append(method)
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "serverInfo": {"name": "synthetic-yookassa", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            cursor = body.get("params", {}).get("cursor")
            result = (
                {"tools": self.tools[:1], "nextCursor": "schema-page-2"}
                if not cursor and len(self.tools) > 1 else {"tools": self.tools[1:] if cursor else self.tools}
            )
        elif method == "tools/call":
            name, arguments = body["params"]["name"], body["params"]["arguments"]
            self.calls.append((name, arguments))
            if self.response is not None:
                result = self.response(name, arguments)
            elif name == "get_payment":
                assert arguments == {"payment_id": "fixture-payment"}
                result = {"content": [{"type": "text", "text": json.dumps(payment(status="succeeded", link=False))}]}
            else:
                result = {"content": [], "structuredContent": payment()}
        else:
            raise AssertionError(f"Unexpected JSON-RPC method {method}")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    def provider(self):
        return YooKassaMCPProvider("fixture", SecretStr("fixture-token"), transport=httpx.MockTransport(self.handle))


@pytest.mark.asyncio
async def test_sdk_discovers_paginated_tools_and_normalizes_json_payments():
    server = SyntheticServer()
    provider = server.provider()
    capabilities = await provider.capabilities()
    assert capabilities == {
        PaymentCapability.CREATE_PAYMENT, PaymentCapability.GET_PAYMENT,
        PaymentCapability.RECONCILE_PAYMENT, PaymentCapability.GET_REFUND,
    }
    assert server.methods == ["initialize", "notifications/initialized", "tools/list", "tools/list"]
    assert server.calls == []
    invoice = await provider.create_payment(request(), idempotency_key=KEY)
    assert invoice.status == PaymentStatus.PENDING and invoice.merchant_reference == REFERENCE
    assert invoice.amount == Money(12345, "RUB") and invoice.confirmation_url
    assert server.calls == [("create_payment", {
        "amount": {"value": "123.45", "currency": "RUB"},
        "description": f"Заказ для теста [yocassa:{REFERENCE}]",
        "capture": True, "idempotency_key": KEY,
    })]
    settled = await provider.get_payment(invoice.provider_payment_id)
    assert settled.status == PaymentStatus.SUCCEEDED and settled.confirmation_url is None


@pytest.mark.asyncio
async def test_no_write_when_tool_or_required_schema_is_unsupported():
    for tools in (
        [tool("create_invoice", {}, [])],
        [tool("create_payment", {"amount": STRING, "description": STRING}, ["amount", "description"])],
        [tool(
            "create_payment", {"amount": STRING, "currency": STRING, "description": STRING, "extra": STRING},
            ["amount", "currency", "description", "extra"],
        )],
    ):
        server = SyntheticServer(tools=tools)
        with pytest.raises(ProviderUnavailable):
            await server.provider().create_payment(request(), idempotency_key=KEY)
        assert not server.calls


@pytest.mark.asyncio
async def test_flat_amount_schema_uses_currency_and_never_guesses_rounding():
    schema = tool(
        "create_payment", {"amount": {"type": "number"}, "currency": STRING, "description": STRING},
        ["amount", "currency", "description"],
    )
    server = SyntheticServer(tools=[schema])
    invoice = await server.provider().create_payment(request(), idempotency_key=KEY)
    assert invoice.amount == Money(12345, "RUB")
    assert server.calls[0][1]["amount"] == 123.45 and server.calls[0][1]["currency"] == "RUB"
    server.calls.clear()
    with pytest.raises(ProviderUnavailable):
        await server.provider().create_payment(request(Money(2**63 - 1, "RUB")), idempotency_key=KEY)
    assert not server.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"isError": True, "content": [{"type": "text", "text": "unsafe response"}]},
        {"content": [{"type": "text", "text": "Payment succeeded."}]},
        {"content": [], "structuredContent": payment(value="0.01")},
        {"content": [], "structuredContent": payment(reference=UUID(int=18))},
        {"content": [], "structuredContent": payment(link=False)},
        {"content": [], "structuredContent": {**payment(), "confirmation": {"confirmation_url": "https://example.com"}}},
    ],
)
async def test_create_errors_and_unverifiable_results_remain_unknown(response):
    server = SyntheticServer(response=lambda _name, _arguments: response)
    with pytest.raises(OutcomeUnknown) as error:
        await server.provider().create_payment(request(), idempotency_key=KEY)
    assert "unsafe response" not in str(error.value)
    assert [name for name, _ in server.calls] == ["create_payment"]


@pytest.mark.asyncio
async def test_create_success_requires_explicit_status_lookup():
    def respond(name, arguments):
        result = payment(status="succeeded", link=False) if name == "create_payment" else payment()
        return {"content": [], "structuredContent": result}

    server = SyntheticServer(response=respond)
    assert (await server.provider().create_payment(request(), idempotency_key=KEY)).status == PaymentStatus.PENDING
    assert [name for name, _ in server.calls] == ["create_payment", "get_payment"]


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", [None, False, "true", 1])
async def test_lookup_rejects_success_without_a_boolean_paid_confirmation(paid):
    observed = payment(status="succeeded", link=False)
    if paid is None:
        del observed["paid"]
    else:
        observed["paid"] = paid
    server = SyntheticServer(response=lambda _name, _arguments: {"content": [], "structuredContent": observed})

    with pytest.raises(ProviderUnavailable):
        await server.provider().get_payment("fixture-payment")


@pytest.mark.asyncio
async def test_live_schema_uses_flat_confirmation_and_authoritative_status():
    def respond(name, arguments):
        if name == "get_payment":
            assert arguments == {"id": "fixture-payment"}
        result = live_payment(status="succeeded" if name == "get_payment" else "pending")
        return {"content": [], "structuredContent": result}

    server = SyntheticServer(tools=[LIVE_CREATE_TOOL, LIVE_GET_TOOL], response=respond)
    provider = server.provider()
    invoice = await provider.create_payment(request(), idempotency_key=KEY)
    assert invoice.confirmation_url == "https://yookassa.ru/checkout/fixture"
    assert (await provider.get_payment(invoice.provider_payment_id)).status == PaymentStatus.SUCCEEDED

    server.response = lambda name, args: {
        "content": [], "structuredContent": {**live_payment(status="succeeded"), "paid": False},
    }
    with pytest.raises(ProviderUnavailable):
        await provider.get_payment(invoice.provider_payment_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_reference", [REFERENCE, UUID(int=18)])
async def test_live_reconciliation_uses_next_cursor_and_verifies_the_match(lookup_reference):
    def respond(name, arguments):
        if name == "get_payment":
            result = live_payment(status="pending", reference=lookup_reference)
        elif "next_cursor" not in arguments:
            result = {"items": [], "next_cursor": "next"}
        else:
            assert arguments["next_cursor"] == "next"
            result = {"items": [live_payment(status="succeeded")]}
        return {"content": [], "structuredContent": result}

    server = SyntheticServer(tools=[LIVE_LIST_TOOL, LIVE_GET_TOOL], response=respond)
    provider = server.provider()
    assert PaymentCapability.RECONCILE_PAYMENT in await provider.capabilities()
    result = await provider.reconcile(FinancialOperation.CREATE_PAYMENT, idempotency_key=KEY)
    if lookup_reference == REFERENCE:
        assert isinstance(result, Found) and result.result.status == PaymentStatus.PENDING
    else:
        assert isinstance(result, Unresolved)
    assert server.calls == [
        ("get_payments", {"limit": 50}),
        ("get_payments", {"limit": 50, "next_cursor": "next"}),
        ("get_payment", {"id": "fixture-payment"}),
    ]


@pytest.mark.asyncio
async def test_reconciliation_matches_reference_on_later_page_and_absence_stays_unknown():
    def respond(name, arguments):
        if name == "get_payment":
            data = payment(status="pending")
        elif "cursor" not in arguments:
            data = {"items": [payment(reference=UUID(int=18), identifier="other")], "next_cursor": "next"}
        else:
            data = {"items": [payment(status="succeeded", link=False)]}
        return {"content": [], "structuredContent": data}

    server = SyntheticServer(response=respond)
    result = await server.provider().reconcile(FinancialOperation.CREATE_PAYMENT, idempotency_key=KEY)
    assert isinstance(result, Found) and result.result.status == PaymentStatus.PENDING
    unknown = await server.provider().reconcile(
        FinancialOperation.CREATE_PAYMENT, idempotency_key=f"invoice:{UUID(int=19)}",
    )
    assert isinstance(unknown, Unresolved)
    assert [name for name, _ in server.calls] == [
        "get_payments_list", "get_payments_list", "get_payment", "get_payments_list", "get_payments_list",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("list_tool", [LIST_TOOL, LIVE_LIST_TOOL])
async def test_payment_listing_alone_cannot_reconcile(list_tool):
    server = SyntheticServer(tools=[list_tool])
    provider = server.provider()
    assert PaymentCapability.RECONCILE_PAYMENT not in await provider.capabilities()
    assert isinstance(await provider.reconcile(FinancialOperation.CREATE_PAYMENT, idempotency_key=KEY), Unresolved)
    assert not server.calls


@pytest.mark.asyncio
async def test_refund_and_cancellation_mutators_are_unavailable():
    server = SyntheticServer()
    provider = server.provider()
    with pytest.raises(ProviderUnavailable):
        await provider.refund(CreateRefundRequest(REFERENCE, "fixture-payment", Money(100, "RUB"), "test"),
                              idempotency_key="test")
    with pytest.raises(ProviderUnavailable):
        await provider.cancel_payment("fixture-payment")
    assert server.calls == []


def test_server_side_credentials_are_routed_only_by_configured_alias(monkeypatch):
    monkeypatch.setenv("YOOKASSA_MCP_FIRST_TOKEN", "first-fixture")
    monkeypatch.delenv("YOOKASSA_MCP_SECOND_TOKEN", raising=False)
    settings = Settings(
        _env_file=None, mcp_token_vars={"first": "YOOKASSA_MCP_FIRST_TOKEN", "second": "YOOKASSA_MCP_SECOND_TOKEN"},
    )
    registry = build_payment_connections(settings, MockPaymentProvider())
    assert registry.get("mcp", "first").connection_ref == "first"
    assert registry.get("mock", None).mode == "mock"
    with pytest.raises(ProviderUnavailable):
        registry.get("mcp", "second")


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_response", [False, True])
async def test_polling_reconciles_only_mcp_without_reminders(tmp_path, lost_response):
    import aiosqlite

    from pathlib import Path

    from app.bot.demo import seed_demo
    from app.catalog.service import CatalogService
    from app.contracts import RequestKey
    from app.db.models import OrderStatus
    from app.db.repository import Repository
    from app.orders.commands import AddItem
    from app.orders.service import OrderService
    from app.payments.connections import PaymentConnections
    from app.payments.polling import PaymentStatusPoller
    from app.payments.service import PaymentService

    path = tmp_path / "routing.sqlite3"
    catalog = Path(__file__).resolve().parents[1] / "examples" / "office_lunch.csv"
    for group in (-1001, -1002):
        await seed_demo(path, group, 101, [], catalog)
    repository = Repository(path)
    first = await repository.resolve_telegram_context(101, -1001)
    second = await repository.resolve_telegram_context(101, -1002)
    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            "INSERT INTO business_payment_configs VALUES (?, 'mcp', 'fixture')", (str(first.business_id),)
        )
        await connection.commit()

    orders = OrderService(repository)
    first_request = {}
    paid = False

    def respond(name, args):
        if name == "create_payment":
            first_request.update(args)
            if lost_response:
                return {"isError": True, "content": []}
        response = {
            "id": "routing-payment", "description": first_request["description"], "amount": first_request["amount"],
            "status": "succeeded" if paid else "pending",
            "paid": paid,
            "confirmation": {"confirmation_url": "https://yookassa.ru/checkout/fixture"},
        }
        result = {"items": [response]} if name == "get_payments_list" else response
        return {"content": [], "structuredContent": result}

    server = SyntheticServer(response=respond)
    mock = MockPaymentProvider()
    payments = PaymentService(repository, PaymentConnections(mock, {"fixture": server.provider()}))
    invoices = {}
    for ctx, mode in ((first, "mcp"), (second, "mock")):
        latte, = await CatalogService(repository).search(ctx, "L001")
        order = await orders.create(ctx, key=RequestKey("create"))
        order = await orders.edit(
            ctx, order.id, AddItem(latte.id, ctx.actor_id, 1), expected_version=1, key=RequestKey("item")
        )
        order = await orders.request_confirmation(ctx, order.id, expected_version=2, key=RequestKey("ready"))
        order = await orders.confirm(ctx, order.id, expected_version=3, key=RequestKey("confirm"))
        allocation, = await orders.allocations(ctx, order.id)
        async def issue():
            return await payments.issue_invoice(
                ctx, order.id, (allocation.id,), expected_version=4, key=RequestKey("pay")
            )

        if mode == "mcp" and lost_response:
            with pytest.raises(OutcomeUnknown):
                await issue()
        invoice = await issue()
        assert invoice.mode == mode
        assert invoice.status == (
            PaymentStatus.CREATING if mode == "mcp" and lost_response else PaymentStatus.PENDING
        )
        invoices[mode] = invoice

    now = datetime.now(timezone.utc)
    poller = PaymentStatusPoller(repository, payments)
    await asyncio.gather(poller.run_once(now=now), poller.run_once(now=now))
    assert (await payments.get_payment(first, invoices["mcp"].id)).status == PaymentStatus.PENDING
    calls = len(server.calls)
    paid = True
    restarted = PaymentStatusPoller(repository, payments)
    await restarted.run_once(now=now + timedelta(minutes=4))
    assert len(server.calls) == calls
    await restarted.run_once(now=now + timedelta(minutes=5))

    settled = await payments.get_payment(first, invoices["mcp"].id)
    assert settled.status == PaymentStatus.SUCCEEDED and settled.confirmation_url is None
    assert (await orders.get(first, settled.order_id)).status == OrderStatus.PAID
    assert (await payments.get_payment(second, invoices["mock"].id)).status == PaymentStatus.PENDING
    assert (await orders.get(second, invoices["mock"].order_id)).status == OrderStatus.CONFIRMED
    assert [name for name, _ in server.calls] == (
        ["create_payment", "get_payments_list", "get_payment", "get_payment"]
        if lost_response else ["create_payment", "get_payment", "get_payment"]
    )
