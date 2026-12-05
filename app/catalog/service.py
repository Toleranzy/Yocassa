import json
from dataclasses import asdict
from typing import Literal
from uuid import UUID, uuid4

from app.catalog.importer import parse_price_list
from app.catalog.models import ImportPreview, ImportResult, ImportRow
from app.contracts import Conflict, Forbidden, InvalidInput, RequestKey, TenantContext
from app.db.models import CatalogItemDTO, Money, Role
from app.db.repository import Repository, UnitOfWork


_IMPORT_OPERATION = "catalog.confirm_import"


async def _require_manager(transaction: UnitOfWork, actor_id: int) -> None:
    if await transaction.get_role(actor_id) not in (Role.OWNER, Role.MANAGER):
        raise Forbidden("Catalog import requires an owner or manager.")


class CatalogService:
    def __init__(self, repository: Repository) -> None:
        self._repository = repository

    async def preview_import(
        self, ctx: TenantContext, data: bytes, *, format: Literal["csv", "markdown"]
    ) -> ImportPreview:
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            await _require_manager(transaction, ctx.actor_id)
            currency = await transaction.get_business_currency()

        preview = parse_price_list(data, format=format, currency=currency)
        if preview.errors:
            return preview

        payload = json.dumps([asdict(row) for row in preview.rows], ensure_ascii=False)
        async with self._repository.transaction(ctx.business_id) as transaction:
            await _require_manager(transaction, ctx.actor_id)
            if await transaction.get_business_currency() != currency:
                raise Conflict("Business currency changed during preview.")
            await transaction.save_catalog_preview(preview.id, ctx.actor_id, payload)
        return preview

    async def confirm_import(
        self, ctx: TenantContext, preview_id: UUID, *, key: RequestKey
    ) -> ImportResult:
        if not key.value.strip():
            raise InvalidInput("An import request key is required.")

        async with self._repository.transaction(ctx.business_id) as transaction:
            await _require_manager(transaction, ctx.actor_id)
            saved = await transaction.get_command_result(_IMPORT_OPERATION, key.value)
            if saved is not None:
                if saved.actor_id != ctx.actor_id or json.loads(saved.request_json) != str(preview_id):
                    raise Conflict("Request key belongs to a different import.")
                return ImportResult(**json.loads(saved.result_json))

            payload = await transaction.get_catalog_preview(preview_id, ctx.actor_id)
            rows = tuple(
                ImportRow(**{**row, "price": Money(**row["price"])}) for row in json.loads(payload)
            )
            if await transaction.get_business_currency() != rows[0].price.currency:
                raise Conflict("Business currency changed after preview.")

            inserted = 0
            for row in rows:
                created = await transaction.upsert_catalog_item(
                    CatalogItemDTO(
                        id=uuid4(), business_id=ctx.business_id, sku=row.sku, name=row.name,
                        description=row.description, price=row.price, active=row.active, unit=row.unit,
                    )
                )
                inserted += int(created)
            result = ImportResult(inserted=inserted, updated=len(rows) - inserted)
            await transaction.save_command_result(
                _IMPORT_OPERATION,
                key.value,
                actor_id=ctx.actor_id,
                request_json=json.dumps(str(preview_id)),
                result_json=json.dumps(asdict(result)),
            )
            await transaction.delete_catalog_preview(preview_id, ctx.actor_id)
            return result

    async def search(self, ctx: TenantContext, query: str, *, limit: int = 5) -> tuple[CatalogItemDTO, ...]:
        if type(limit) is not int or not 1 <= limit < 2**63:
            raise InvalidInput("Search limit must be a positive SQLite integer.")
        async with self._repository.transaction(ctx.business_id, write=False) as transaction:
            if await transaction.get_role(ctx.actor_id) is None:
                raise Forbidden("Catalog search requires an active membership.")
            return await transaction.search_catalog(query, limit=limit)
