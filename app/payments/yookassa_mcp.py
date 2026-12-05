"""YooKassa Streamable HTTP adapter. Capabilities come from the server session."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from iso4217 import Currency
from jsonschema.validators import validator_for
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import SecretStr
from referencing import Registry

from app.db.models import Money
from app.payments.base import (
    CreatePaymentRequest, CreateRefundRequest, FinancialOperation, Found, OutcomeUnknown,
    PaymentCapability, PaymentStatus, ProviderPayment, ProviderRefund, ProviderUnavailable,
    ReconciliationResult, RefundStatus, Unresolved,
)


YOOKASSA_MCP_URL = "https://mcp.yookassa.ru"
_REFERENCE = re.compile(r"\[yocassa:([0-9a-f-]{36})\]$")
_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _validator(schema: dict):
    selected = validator_for(schema)
    selected.check_schema(schema)
    # Tool schemas are remote data. References may resolve within the supplied schema only.
    return selected(schema, registry=Registry())


def _arguments(tool: Tool, candidates: tuple[dict, ...]) -> dict:
    try:
        validator = _validator(tool.inputSchema)
        for arguments in candidates:
            if validator.is_valid(arguments):
                return arguments
    except Exception:
        raise ProviderUnavailable("The MCP tool has an unsupported input schema.") from None
    raise ProviderUnavailable("The MCP tool cannot express the requested operation.")


def _object(result: CallToolResult) -> dict:
    if result.isError:
        raise ValueError("MCP tool reported an error.")
    if result.structuredContent is not None:
        payload = result.structuredContent
    elif len(result.content) == 1 and isinstance(result.content[0], TextContent):
        payload = json.loads(result.content[0].text)
    else:
        raise ValueError("MCP result needs a JSON object.")
    if not isinstance(payload, dict):
        raise ValueError("Unexpected JSON result.")
    return payload


def _unwrap(payload: dict, key: str) -> dict:
    wrapped = payload.get(key, payload.get("result", payload))
    if not isinstance(wrapped, dict):
        raise ValueError("Unexpected provider object.")
    return wrapped


def _amount(raw: dict) -> Money:
    exponent = Currency(raw["currency"]).exponent
    text = raw["value"]
    if exponent is None or not isinstance(text, str) or not _AMOUNT.fullmatch(text):
        raise ValueError("Invalid provider amount.")
    whole, _, fraction = text.partition(".")
    if len(fraction) > exponent or len(whole.lstrip("0")) + exponent > 19:
        raise ValueError("Invalid provider precision.")
    return Money(int(whole.lstrip("0") or "0") * 10**exponent + int(fraction.ljust(exponent, "0") or "0"), raw["currency"])


def _reference(payload: dict) -> UUID:
    metadata = payload.get("metadata") or {}
    explicit = metadata.get("yocassa_reference")
    description = payload.get("description") or ""
    suffix = _REFERENCE.search(description)
    if explicit and suffix and UUID(explicit) != UUID(suffix[1]):
        raise ValueError("Conflicting merchant references.")
    return UUID(explicit or (suffix[1] if suffix else ""))


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("Invalid provider identifier.")
    return value


def _confirmation_url(value: str | None) -> str | None:
    if value is None:
        return None
    parsed = urlsplit(value)
    hostname = parsed.hostname or ""
    if parsed.scheme != "https" or parsed.username or parsed.password or not any(
        hostname == domain or hostname.endswith("." + domain) for domain in ("yookassa.ru", "yoomoney.ru")
    ):
        raise ValueError("Invalid payment confirmation URL.")
    return value


def _payment(payload: dict, tool: Tool | None = None) -> ProviderPayment:
    payload = _unwrap(payload, "payment")
    status = PaymentStatus(payload["status"])
    if status not in {PaymentStatus.PENDING, PaymentStatus.SUCCEEDED, PaymentStatus.CANCELED}:
        raise ValueError("Unsupported payment state.")
    schema = tool.outputSchema if tool else None
    status_only = (
        schema is not None
        and {"id", "amount", "created_at", "status"}.issubset(schema.get("required", ()))
        and "confirmation_url" in schema.get("properties", {})
        and "paid" not in schema.get("properties", {})
    )
    if status == PaymentStatus.SUCCEEDED and payload.get("paid") is not True and ("paid" in payload or not status_only):
        raise ValueError("A successful payment must have paid=true.")
    confirmation = payload.get("confirmation") or {}
    nested_url = confirmation.get("confirmation_url")
    flat_url = payload.get("confirmation_url")
    if nested_url is not None and flat_url is not None and nested_url != flat_url:
        raise ValueError("Conflicting payment confirmation URLs.")
    expiry = payload.get("expires_at")
    expires_at = datetime.fromisoformat(expiry) if expiry is not None else None
    if expires_at is not None and expires_at.utcoffset() is None:
        raise ValueError("Payment expiry must include a timezone.")
    return ProviderPayment(
        _identifier(payload["id"]), _reference(payload), _amount(payload["amount"]), status,
        _confirmation_url(flat_url if flat_url is not None else nested_url) if status == PaymentStatus.PENDING else None,
        expires_at,
    )


def _refund(payload: dict) -> ProviderRefund:
    payload = _unwrap(payload, "refund")
    status = RefundStatus.FAILED if payload["status"] == "canceled" else RefundStatus(payload["status"])
    if status not in (RefundStatus.PENDING, RefundStatus.SUCCEEDED, RefundStatus.FAILED):
        raise ValueError("Unsupported refund state.")
    return ProviderRefund(
        _identifier(payload["id"]), _reference(payload), _identifier(payload["payment_id"]),
        _amount(payload["amount"]), status,
    )


def _payment_arguments(
    tool: Tool, request: CreatePaymentRequest, key: str, return_url: str | None,
) -> dict:
    properties = tool.inputSchema.get("properties", {})
    if not ("description" in properties or "metadata" in properties):
        raise ProviderUnavailable("The MCP tool cannot associate a payment with an order.")
    if request.expires_at is not None and "expires_at" not in properties:
        raise ProviderUnavailable("The MCP tool cannot set the requested expiry.")
    exponent = Currency(request.amount.currency).exponent
    if exponent is None or request.amount.amount_minor <= 0:
        raise ProviderUnavailable("The MCP tool needs a positive amount in a supported currency.")
    if not request.lines or any(
        line.quantity <= 0 or line.unit_price.currency != request.amount.currency for line in request.lines
    ) or sum(line.quantity * line.unit_price.amount_minor for line in request.lines) != request.amount.amount_minor:
        raise ProviderUnavailable("Order lines do not match the payment amount.")
    marker = f"[yocassa:{request.merchant_reference}]"
    whole, fraction = divmod(request.amount.amount_minor, 10**exponent)
    value = f"{whole}.{fraction:0{exponent}d}" if exponent else str(whole)
    common = {}
    if "description" in properties:
        maximum = properties["description"].get("maxLength", 128)
        if maximum < len(marker):
            raise ProviderUnavailable("The MCP description cannot carry the order reference.")
        prefix = request.description[:max(0, maximum - len(marker) - 1)].strip()
        common["description"] = f"{prefix} {marker}" if prefix else marker
    if "metadata" in properties:
        common["metadata"] = {"yocassa_reference": str(request.merchant_reference)}
    if "idempotency_key" in properties:
        common["idempotency_key"] = key
    if "capture" in properties:
        common["capture"] = True
    if "expires_at" in properties and request.expires_at is not None:
        common["expires_at"] = request.expires_at.isoformat()
    if return_url and "confirmation" in properties:
        common["confirmation"] = {"type": "redirect", "return_url": return_url}
    if return_url and "return_url" in properties:
        common["return_url"] = return_url
    if "confirmation_type" in properties:
        common["confirmation_type"] = "redirect"

    candidates = []
    if "amount" in properties:
        candidates.append({**common, "amount": {"value": value, "currency": request.amount.currency}})
    if "currency" in properties:
        for field in ("amount", "value"):
            if field not in properties:
                continue
            candidates.append({**common, field: value, "currency": request.amount.currency})
            if properties[field].get("type") == "number" and Decimal(str(float(value))) == Decimal(value):
                candidates.append({**common, field: float(value), "currency": request.amount.currency})
    return _arguments(tool, tuple(candidates))


class YooKassaMCPProvider:
    mode: Literal["mcp"] = "mcp"

    def __init__(
        self, connection_ref: str, token: SecretStr, *, return_url: str | None = None,
        timeout: float = 10, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.connection_ref = connection_ref
        self._token = token
        self._return_url = return_url
        self._timeout = timeout
        self._transport = transport

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        async with asyncio.timeout(self._timeout):
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self._token.get_secret_value()}"},
                timeout=self._timeout, follow_redirects=False, transport=self._transport,
            ) as http_client:
                async with streamable_http_client(YOOKASSA_MCP_URL, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=self._timeout)) as session:
                        await session.initialize()
                        yield session

    @staticmethod
    async def _discover(session: ClientSession) -> dict[str, Tool]:
        tools = {}
        cursor = None
        seen = set()
        for _ in range(10):
            page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                if tool.name in tools:
                    raise ProviderUnavailable("The MCP server advertised duplicate tool names.")
                tools[tool.name] = tool
            cursor = page.nextCursor
            if cursor is None:
                return tools
            if cursor in seen:
                break
            seen.add(cursor)
        raise ProviderUnavailable("MCP tool discovery did not complete.")

    async def capabilities(self) -> frozenset[PaymentCapability]:
        try:
            async with self._session() as session:
                tools = await self._discover(session)
        except Exception:
            raise ProviderUnavailable("YooKassa MCP discovery is unavailable.") from None
        lookup = {
            "create_payment": PaymentCapability.CREATE_PAYMENT,
            "get_payment": PaymentCapability.GET_PAYMENT,
            "get_refund": PaymentCapability.GET_REFUND,
        }
        capabilities = {capability for name, capability in lookup.items() if name in tools}
        if self._payment_list_tool(tools) is not None:
            capabilities.add(PaymentCapability.RECONCILE_PAYMENT)
        return frozenset(capabilities)

    @staticmethod
    def _payment_list_tool(tools: dict[str, Tool]) -> Tool | None:
        if "get_payment" in tools and "get_payments" in tools:
            return tools["get_payments"]
        return tools.get("get_payments_list")

    async def create_payment(
        self, request: CreatePaymentRequest, *, idempotency_key: str,
    ) -> ProviderPayment:
        submitted = False
        try:
            async with self._session() as session:
                tools = await self._discover(session)
                tool = tools.get("create_payment")
                if tool is None:
                    raise ProviderUnavailable("YooKassa MCP has no create_payment tool.")
                arguments = _payment_arguments(tool, request, idempotency_key, self._return_url)
                submitted = True
                payment = _payment(_object(await session.call_tool(tool.name, arguments)), tool)
                if payment.status == PaymentStatus.SUCCEEDED:
                    check = tools.get("get_payment")
                    if check is None:
                        raise ValueError("The provider cannot confirm a payment status.")
                    observed = _payment(
                        await self._call_read(session, check, "payment_id", payment.provider_payment_id), check,
                    )
                    if observed.provider_payment_id != payment.provider_payment_id:
                        raise ValueError("Unexpected payment ID.")
                    payment = observed
                if payment.merchant_reference != request.merchant_reference or payment.amount != request.amount:
                    raise ValueError("Unexpected payment identity or amount.")
                if payment.status == PaymentStatus.PENDING and not payment.confirmation_url:
                    raise ValueError("The provider omitted the payment link.")
                return payment
        except Exception:
            if submitted:
                raise OutcomeUnknown("YooKassa MCP payment submission requires reconciliation.") from None
            raise ProviderUnavailable("YooKassa MCP could not prepare the payment.") from None

    async def _read(self, tool_name: str, field: str, identifier: str) -> tuple[dict, Tool]:
        try:
            async with self._session() as session:
                tool = (await self._discover(session)).get(tool_name)
                if tool is None:
                    raise ProviderUnavailable("This YooKassa MCP lookup is unavailable.")
                return await self._call_read(session, tool, field, identifier), tool
        except Exception:
            raise ProviderUnavailable("YooKassa MCP lookup did not return valid data.") from None

    @staticmethod
    async def _call_read(session: ClientSession, tool: Tool, field: str, identifier: str) -> dict:
        properties = tool.inputSchema.get("properties", {})
        candidates = tuple({name: identifier} for name in (field, "id") if name in properties)
        return _object(await session.call_tool(tool.name, _arguments(tool, candidates)))

    async def get_payment(self, provider_payment_id: str) -> ProviderPayment:
        try:
            payment = _payment(*await self._read("get_payment", "payment_id", provider_payment_id))
            if payment.provider_payment_id != provider_payment_id:
                raise ValueError("Unexpected payment ID.")
            return payment
        except Exception:
            raise ProviderUnavailable("YooKassa MCP returned an unverifiable payment.") from None

    async def get_refund(self, provider_refund_id: str) -> ProviderRefund:
        try:
            payload, _ = await self._read("get_refund", "refund_id", provider_refund_id)
            refund = _refund(payload)
            if refund.provider_refund_id != provider_refund_id:
                raise ValueError("Unexpected refund ID.")
            return refund
        except Exception:
            raise ProviderUnavailable("YooKassa MCP returned an unverifiable refund.") from None

    async def reconcile(
        self, operation: FinancialOperation, *, idempotency_key: str,
    ) -> ReconciliationResult:
        if operation != FinancialOperation.CREATE_PAYMENT or not idempotency_key.startswith("invoice:"):
            return Unresolved()
        try:
            reference = UUID(idempotency_key.removeprefix("invoice:"))
            async with self._session() as session:
                tools = await self._discover(session)
                tool = self._payment_list_tool(tools)
                if tool is None:
                    return Unresolved()
                return await self._scan_payments(session, tool, reference, tools.get("get_payment"))
        except Exception:
            return Unresolved()

    @staticmethod
    async def _scan_payments(
        session: ClientSession, tool: Tool, reference: UUID, get_payment: Tool | None,
    ) -> ReconciliationResult:
        properties = tool.inputSchema.get("properties", {})
        cursor_field = next((name for name in ("next_cursor", "cursor") if name in properties), None)
        matches: dict[str, dict] = {}
        cursor = None
        seen = set()
        for _ in range(3):
            if cursor is not None and cursor_field is None:
                return Unresolved()
            paging = {cursor_field: cursor} if cursor is not None else {}
            candidates = ({**paging, "limit": 50}, paging) if "limit" in properties else (paging,)
            payload = _unwrap(_object(await session.call_tool(tool.name, _arguments(tool, candidates))), "payments")
            for item in payload["items"]:
                try:
                    candidate = _reference(item)
                except (AttributeError, TypeError, ValueError):
                    continue
                if candidate == reference:
                    identifier = _identifier(item["id"])
                    if identifier in matches and matches[identifier] != item:
                        return Unresolved()
                    matches[identifier] = item
            cursor = payload.get("next_cursor")
            if cursor is None:
                if len(matches) != 1:
                    return Unresolved()
                identifier, item = next(iter(matches.items()))
                if tool.name == "get_payments":
                    if get_payment is None:
                        return Unresolved()
                    payload = await YooKassaMCPProvider._call_read(session, get_payment, "payment_id", identifier)
                    payment = _payment(payload, get_payment)
                    if payment.provider_payment_id != identifier or payment.merchant_reference != reference:
                        return Unresolved()
                else:
                    payment = _payment(item)
                return Found(payment)
            if not isinstance(cursor, str) or cursor in seen:
                return Unresolved()
            seen.add(cursor)
        return Unresolved()

    async def cancel_payment(self, provider_payment_id: str) -> ProviderPayment:
        raise ProviderUnavailable("YooKassa MCP does not support cancelling a payment.")

    async def refund(self, request: CreateRefundRequest, *, idempotency_key: str) -> ProviderRefund:
        raise ProviderUnavailable("YooKassa MCP does not support creating a refund.")
