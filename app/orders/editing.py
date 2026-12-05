from dataclasses import replace
from uuid import UUID, uuid4

from app.contracts import Forbidden, InvalidInput, NotFound
from app.db.models import CatalogItemDTO, OrderDTO, OrderItemDTO, ParticipantDTO, ParticipantStatus, Role
from app.db.repository import UnitOfWork
from app.orders.commands import AddItem, ChangeItem, OrderEdit, RemoveItem, RemoveParticipant, TransferItem
from app.orders.pricing import order_total


def _check_beneficiary(actor_id: int, role: Role, beneficiary_id: int) -> None:
    if actor_id != beneficiary_id and role == Role.PARTICIPANT:
        raise Forbidden("A participant can edit only their own share.")


def _find_item(order: OrderDTO, item_id: UUID) -> OrderItemDTO:
    for item in order.items:
        if item.id == item_id:
            return item
    raise NotFound("Order item not found.")


async def _catalog_item(transaction: UnitOfWork, item_id: UUID) -> CatalogItemDTO:
    item = await transaction.get_catalog_item(item_id)
    if not item.active:
        raise NotFound("Active catalog item not found.")
    return item


async def apply_edit(
    transaction: UnitOfWork, order: OrderDTO, command: OrderEdit, *, actor_id: int, role: Role
) -> OrderDTO:
    items = {item.id: item for item in order.items}
    if isinstance(command, AddItem):
        _check_beneficiary(actor_id, role, command.beneficiary_id)
        catalog = await _catalog_item(transaction, command.catalog_item_id)
        item_id = uuid4()
        items[item_id] = OrderItemDTO(
            id=item_id, catalog_item_id=catalog.id, beneficiary_id=command.beneficiary_id,
            name_snapshot=catalog.name, unit_price_snapshot=catalog.price, quantity=command.quantity,
            notes=command.notes,
        )
    elif isinstance(command, RemoveParticipant):
        _check_beneficiary(actor_id, role, command.beneficiary_id)
        items = {key: item for key, item in items.items() if item.beneficiary_id != command.beneficiary_id}
        if len(items) == len(order.items):
            raise NotFound("Participant has no items in the order.")
    elif isinstance(command, (ChangeItem, RemoveItem, TransferItem)):
        item = _find_item(order, command.item_id)
        _check_beneficiary(actor_id, role, item.beneficiary_id)
        if isinstance(command, RemoveItem):
            del items[item.id]
        elif isinstance(command, TransferItem):
            _check_beneficiary(actor_id, role, command.beneficiary_id)
            if command.beneficiary_id == item.beneficiary_id:
                raise InvalidInput("Transfer requires a different beneficiary.")
            if type(command.quantity) is not int or not 1 <= command.quantity <= item.quantity:
                raise InvalidInput("Transfer quantity must be within the current line quantity.")
            if command.quantity == item.quantity:
                items[item.id] = replace(item, beneficiary_id=command.beneficiary_id)
            else:
                items[item.id] = replace(item, quantity=item.quantity - command.quantity)
                new_id = uuid4()
                items[new_id] = replace(
                    item, id=new_id, beneficiary_id=command.beneficiary_id, quantity=command.quantity
                )
        else:
            beneficiary = item.beneficiary_id if command.beneficiary_id is None else command.beneficiary_id
            _check_beneficiary(actor_id, role, beneficiary)
            revised = replace(
                item, beneficiary_id=beneficiary,
                quantity=item.quantity if command.quantity is None else command.quantity,
                notes=item.notes if command.notes is None else command.notes,
            )
            if command.catalog_item_id is not None and command.catalog_item_id != item.catalog_item_id:
                catalog = await _catalog_item(transaction, command.catalog_item_id)
                revised = replace(
                    revised, catalog_item_id=catalog.id, name_snapshot=catalog.name,
                    unit_price_snapshot=catalog.price,
                )
            items[item.id] = revised
    else:
        raise InvalidInput("Unsupported order edit.")

    current_items = tuple(items[key] for key in sorted(items))
    current_beneficiaries = {item.beneficiary_id for item in current_items}
    participants = {participant.user_id: participant for participant in order.participants}
    for beneficiary_id in sorted(current_beneficiaries):
        if beneficiary_id not in participants:
            participants[beneficiary_id] = ParticipantDTO(
                beneficiary_id, await transaction.get_member_display_name(beneficiary_id), ParticipantStatus.PENDING
            )
        elif participants[beneficiary_id].status == ParticipantStatus.CANCELLED:
            await transaction.get_member_display_name(beneficiary_id)
            participants[beneficiary_id] = replace(participants[beneficiary_id], status=ParticipantStatus.PENDING)
    current_participants = tuple(
        participant if user_id in current_beneficiaries else replace(participant, status=ParticipantStatus.CANCELLED)
        for user_id, participant in sorted(participants.items())
    )
    return replace(
        order, items=current_items, participants=current_participants,
        total=order_total(current_items, order.total.currency),
    )
