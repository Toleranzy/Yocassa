import os
from collections.abc import Mapping

from pydantic import SecretStr

from app.config import Settings
from app.payments.base import PaymentProvider, ProviderUnavailable
from app.payments.mock import MockPaymentProvider
from app.payments.yookassa_mcp import YooKassaMCPProvider


class PaymentConnections:
    def __init__(
        self, mock: MockPaymentProvider, mcp: Mapping[str, PaymentProvider] | None = None,
    ) -> None:
        self._mock = mock
        self._mcp = dict(mcp or {})

    def get(self, mode: str, reference: str | None) -> PaymentProvider:
        if mode == "mock" and reference in (None, self._mock.connection_ref):
            return self._mock
        if mode == "mcp" and reference in self._mcp:
            provider = self._mcp[reference]
            if provider.mode == mode and provider.connection_ref == reference:
                return provider
        raise ProviderUnavailable("The configured payment connection is unavailable.")


def select_provider(
    configured: PaymentProvider | PaymentConnections, mode: str, reference: str | None,
) -> PaymentProvider:
    if isinstance(configured, PaymentConnections):
        return configured.get(mode, reference)
    if configured.mode == mode and reference in (None, configured.connection_ref):
        return configured
    raise ProviderUnavailable("The configured payment connection is unavailable.")


def build_payment_connections(settings: Settings, mock: MockPaymentProvider) -> PaymentConnections:
    providers = {}
    for alias, variable in settings.mcp_token_vars.items():
        token = os.environ.get(variable, "").strip()
        if token:
            providers[alias] = YooKassaMCPProvider(
                alias, SecretStr(token), return_url=settings.mcp_return_urls.get(alias),
            )
    return PaymentConnections(mock, providers)
