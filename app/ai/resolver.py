from dataclasses import dataclass
from uuid import UUID

from app.ai.schemas import AddIntent, ChangeIntent, Clarify, IntentResult, NoIntent, clarification
from app.catalog.search import normalize_catalog_name
from app.catalog.service import CatalogService
from app.contracts import InvalidTransition, TenantContext
from app.db.models import OrderStatus
from app.orders.commands import AddItem, ChangeItem, RemoveItem
from app.orders.service import OrderService
from app.orders.state_machine import require_transition


@dataclass(frozen=True)
class ProposedEdit:
    edit: AddItem | ChangeItem | RemoveItem
    order_id: UUID | None
    expected_version: int | None


class OrderIntentResolver:
    def __init__(self, catalog: CatalogService, orders: OrderService) -> None:
        self._catalog = catalog
        self._orders = orders

    async def resolve(
        self, ctx: TenantContext, intent: IntentResult, *, locale: str, order_id: UUID | None = None,
    ) -> ProposedEdit | Clarify | NoIntent:
        if isinstance(intent, (NoIntent, Clarify)):
            return intent

        order = (
            await self._orders.get(ctx, order_id)
            if order_id is not None
            else await self._orders.get_active(ctx)
        )
        if order is not None:
            try:
                require_transition(order.status, OrderStatus.COLLECTING)
            except InvalidTransition:
                return clarification(
                    locale, ru="Текущий заказ закрыт для правок.", en="The current order is closed for edits.",
                )

        if isinstance(intent, AddIntent):
            matches = await self._catalog.search(ctx, intent.query)
            sku = intent.query.strip()
            name = normalize_catalog_name(intent.query)
            exact_sku = [item for item in matches if item.sku == sku]
            exact = exact_sku or [item for item in matches if normalize_catalog_name(item.name) == name]
            if len(exact) != 1:
                return clarification(
                    locale,
                    ru="Уточните точное название или SKU товара из каталога.",
                    en="Specify the exact catalog name or SKU.",
                )
            return ProposedEdit(
                AddItem(exact[0].id, ctx.actor_id, intent.quantity, intent.notes),
                order.id if order else None, order.version if order else None,
            )
        if order is None:
            return clarification(
                locale, ru="Сначала добавьте позицию в заказ.", en="Add an item to an order first.",
            )

        query = normalize_catalog_name(intent.item_query)
        line_id = None
        if query.startswith("#"):
            try:
                line_id = UUID(query[1:])
            except ValueError:
                pass
        matches = [
            line for line in order.items
            if line.beneficiary_id == ctx.actor_id
            and (line.id == line_id if line_id is not None else normalize_catalog_name(line.name_snapshot) == query)
        ]
        if len(matches) != 1:
            return clarification(
                locale,
                ru="Уточните, какую позицию из вашей части заказа нужно изменить. "
                   "Команда /items покажет номера строк. Например, «измени #ID на 3» или «убери #ID».",
                en="Specify a line from your own share. Use /items to see line IDs, "
                   "then say “change #ID to 3” or “remove #ID”.",
            )
        item_id = matches[0].id
        edit = ChangeItem(item_id=item_id, quantity=intent.quantity) if isinstance(intent, ChangeIntent) else RemoveItem(item_id)
        return ProposedEdit(edit, order.id, order.version)
