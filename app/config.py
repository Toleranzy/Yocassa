from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict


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
        Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")],
    ] = Field(default_factory=dict)
