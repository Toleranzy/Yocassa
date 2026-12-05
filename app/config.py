from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, SecretStr, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict


ConnectionAlias = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")]
MCPTokenVariable = Annotated[str, StringConstraints(pattern=r"^YOOKASSA_MCP_[A-Z0-9_]*TOKEN$")]


def _https_return_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Payment return URL must be an HTTPS URL.")
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="YOCASSA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_path: Path = Path("data/yocassa.sqlite3")
    llm_provider: Literal["mock", "openai"] = "mock"
    llm_model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = "gpt-4.1-mini"
    llm_api_key: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    mcp_connection_refs: dict[
        Annotated[int, Field(ge=-(2**63), lt=0)],
        ConnectionAlias,
    ] = Field(default_factory=dict)
    mcp_token_vars: dict[ConnectionAlias, MCPTokenVariable] = Field(default_factory=dict)
    mcp_return_urls: dict[ConnectionAlias, Annotated[str, AfterValidator(_https_return_url)]] = Field(default_factory=dict)
