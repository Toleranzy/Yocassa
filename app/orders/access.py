from uuid import UUID

from app.contracts import Forbidden, NotFound, TenantContext
from app.db.models import OrderDTO, Role
from app.db.repository import UnitOfWork


async def require_chat_member(transaction: UnitOfWork, ctx: TenantContext, *, manager: bool = False) -> Role:
    if not await transaction.has_active_chat(ctx.chat_id):
        raise NotFound("Active business chat not found.")
    role = await transaction.get_role(ctx.actor_id)
    if role is None or (manager and role == Role.PARTICIPANT):
        raise Forbidden("The actor lacks permission to access this order operation.")
    return role


async def get_chat_order(transaction: UnitOfWork, ctx: TenantContext, order_id: UUID) -> OrderDTO:
    order = await transaction.get_order(order_id)
    if order.chat_id != ctx.chat_id:
        raise NotFound("Order not found in this chat.")
    return order
