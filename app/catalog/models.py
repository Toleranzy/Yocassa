from dataclasses import dataclass
from uuid import UUID

from app.db.models import Money


@dataclass(frozen=True)
class ImportRow:
    sku: str
    name: str
    description: str
    price: Money
    active: bool
    unit: str = ""


@dataclass(frozen=True)
class RowError:
    line: int
    field: str
    message: str


@dataclass(frozen=True)
class ImportPreview:
    id: UUID
    rows: tuple[ImportRow, ...]
    errors: tuple[RowError, ...]


@dataclass(frozen=True)
class ImportResult:
    inserted: int
    updated: int
