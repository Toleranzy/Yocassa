from dataclasses import dataclass
from typing import TypeAlias
from uuid import UUID


JsonValue: TypeAlias = (
    "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"
)


@dataclass(frozen=True)
class TenantContext:
    business_id: UUID
    actor_id: int
    chat_id: int


@dataclass(frozen=True)
class RequestKey:
    value: str


class NotFound(Exception):
    """The object is absent from the caller's scope."""


class InvalidInput(Exception):
    """A value does not satisfy the storage or domain contract."""


class Forbidden(Exception):
    """The actor lacks permission in the current scope."""


class Conflict(Exception):
    """A write conflicts with the current state."""


class InvalidTransition(Exception):
    """The operation is unavailable in the current state."""
