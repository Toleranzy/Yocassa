from dataclasses import dataclass
from typing import Literal
from uuid import UUID


@dataclass(frozen=True)
class VerifiedMember:
    """Identity and current group permissions verified by the Telegram adapter."""

    chat_id: int
    actor_id: int
    display_name: str
    administrator: bool


@dataclass(frozen=True)
class SetupRequest:
    name: str
    currency: str
    payment_mode: Literal["mock", "mcp"]
    payment_connection_ref: str | None = None


@dataclass(frozen=True)
class SetupDraft:
    id: UUID
    request: SetupRequest


@dataclass(frozen=True)
class BusinessDTO:
    id: UUID
    name: str
    currency: str
    payment_mode: Literal["mock", "mcp"]
