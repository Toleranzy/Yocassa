from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class AddItem:
    catalog_item_id: UUID
    beneficiary_id: int
    quantity: int
    notes: str = ""


@dataclass(frozen=True)
class ChangeItem:
    item_id: UUID
    quantity: int | None = None
    catalog_item_id: UUID | None = None
    notes: str | None = None
    beneficiary_id: int | None = None


@dataclass(frozen=True)
class RemoveItem:
    item_id: UUID


@dataclass(frozen=True)
class TransferItem:
    item_id: UUID
    beneficiary_id: int
    quantity: int


@dataclass(frozen=True)
class RemoveParticipant:
    beneficiary_id: int


OrderEdit = AddItem | ChangeItem | RemoveItem | TransferItem | RemoveParticipant
