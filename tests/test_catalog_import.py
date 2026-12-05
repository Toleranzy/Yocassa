import asyncio
import sqlite3
from decimal import localcontext
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import aiosqlite
import pytest
import pytest_asyncio

from app.catalog.importer import parse_price_list
from app.catalog.models import ImportResult
from app.catalog.service import CatalogService
from app.contracts import Conflict, Forbidden, NotFound, RequestKey, TenantContext
from app.db.models import Money
from app.db.repository import Repository


FIRST = TenantContext(UUID(int=1), actor_id=101, chat_id=-1001)
SECOND = TenantContext(UUID(int=2), actor_id=102, chat_id=-1002)
MANAGER = TenantContext(FIRST.business_id, actor_id=103, chat_id=FIRST.chat_id)
PARTICIPANT = TenantContext(FIRST.business_id, actor_id=104, chat_id=FIRST.chat_id)
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
HEADER = "sku,name,price,currency\n"


@pytest_asyncio.fixture
async def catalog(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    repository = Repository(path)
    await repository.initialize()
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.executemany(
            "INSERT INTO users (telegram_user_id, display_name) VALUES (?, ?)",
            [(ctx.actor_id, str(ctx.actor_id)) for ctx in (FIRST, SECOND, MANAGER, PARTICIPANT)],
        )
        await connection.executemany(
            "INSERT INTO businesses (id, name, currency) VALUES (?, ?, 'RUB')",
            [(str(FIRST.business_id), "Office"), (str(SECOND.business_id), "Merch")],
        )
        await connection.executemany(
            "INSERT INTO business_members (business_id, telegram_user_id, role) VALUES (?, ?, ?)",
            [
                (str(ctx.business_id), ctx.actor_id, role)
                for ctx, role in (
                    (FIRST, "owner"), (SECOND, "owner"), (MANAGER, "manager"), (PARTICIPANT, "participant")
                )
            ],
        )
        await connection.commit()
    return path, CatalogService(repository)


def test_csv_handles_bom_and_quoted_description():
    data = (
        '\ufeffsku,name,description,price,currency,unit,active,note\r\n'
        'A,Чай,"лимон, мёд\r\nна выбор","10,05",rub,шт,0,ignored\r\n'
    ).encode()
    preview = parse_price_list(data, format="csv", currency="RUB")
    assert not preview.errors
    row, = preview.rows
    assert row.description == "лимон, мёд\r\nна выбор"
    assert row.price == Money(1005, "RUB")
    assert row.unit == "шт"
    assert not row.active


def test_markdown_supports_missing_outer_pipes_and_escaped_pipe():
    data = "SKU | Название | Описание | Цена | Валюта\n--- | --- | --- | ---: | ---\nA | Чай | с мёдом \\| с лимоном | 0 | RUB\n"
    preview = parse_price_list(data.encode(), format="markdown", currency="RUB")
    assert not preview.errors
    row, = preview.rows
    assert row.description == "с мёдом | с лимоном"
    assert row.price == Money(0, "RUB")
    assert row.active


@pytest.mark.parametrize(("currency", "text", "minor"), [("JPY", "120", 120), ("KWD", "1.005", 1005)])
def test_price_precision_matches_iso_currency(currency, text, minor):
    with localcontext(prec=2):
        data = (HEADER + f"A,Tea,{text},{currency}\n").encode()
        preview = parse_price_list(data, format="csv", currency=currency)
    assert not preview.errors
    assert preview.rows[0].price == Money(minor, currency)


@pytest.mark.parametrize("price", ["-10", "0.001", "1e2", "NaN", "92233720368547758.08"])
def test_invalid_prices_report_the_row_and_field(price):
    preview = parse_price_list((HEADER + f"A,Tea,{price},RUB\n").encode(), format="csv", currency="RUB")
    assert preview.rows == ()
    assert [(error.line, error.field) for error in preview.errors] == [(2, "price")]


@pytest.mark.parametrize(
    ("format", "data", "line", "field"),
    [
        ("csv", b"sku,name,price\n", 1, "currency"),
        ("csv", b"sku,name,price,currency\nA,Tea,10\n", 2, "row"),
        ("csv", b'sku,name,price,currency\nA,"unterminated\n', 2, "file"),
        ("csv", b"\xff", 1, "file"),
        ("markdown", b"| SKU | name | price | currency |\n| not a divider |", 2, "file"),
    ],
)
def test_invalid_format_reports_the_source_line(format, data, line, field):
    preview = parse_price_list(data, format=format, currency="RUB")
    assert (preview.errors[0].line, preview.errors[0].field) == (line, field)


def test_duplicate_sku_and_currency_mismatch_are_reported():
    preview = parse_price_list(
        (HEADER + "A,Tea,10,RUB\nA,Coffee,20,USD\n").encode(), format="csv", currency="RUB"
    )
    assert [row.sku for row in preview.rows] == ["A"]
    assert {(error.line, error.field) for error in preview.errors} == {(3, "sku"), (3, "currency")}


@pytest.mark.asyncio
async def test_import_examples_remains_isolated_and_persists_preview(catalog):
    path, service = catalog
    first = await service.preview_import(FIRST, (EXAMPLES / "office_lunch.csv").read_bytes(), format="csv")
    second = await service.preview_import(SECOND, (EXAMPLES / "merch.md").read_bytes(), format="markdown")
    assert not first.errors and not second.errors
    assert await service.search(FIRST, "Латте") == ()

    service = CatalogService(Repository(path))
    with pytest.raises(NotFound):
        await service.confirm_import(SECOND, first.id, key=RequestKey("same"))
    with pytest.raises(NotFound):
        await service.confirm_import(MANAGER, first.id, key=RequestKey("same"))
    assert await service.confirm_import(FIRST, first.id, key=RequestKey("same")) == ImportResult(2, 0)
    assert await service.confirm_import(SECOND, second.id, key=RequestKey("same")) == ImportResult(2, 0)

    latte, = await service.search(PARTICIPANT, "  ЛАТТЕ ")
    assert (latte.sku, latte.price, latte.unit) == ("L001", Money(25050, "RUB"), "шт")
    shirt, = await service.search(SECOND, "футболка")
    assert (shirt.sku, shirt.price) == ("M002", Money(149050, "RUB"))
    assert await service.search(SECOND, "Латте") == ()
    assert await service.search(FIRST, "футболка") == ()


@pytest.mark.asyncio
async def test_search_ranks_matches_preserves_ambiguity_and_filters_inactive(catalog):
    _, service = catalog
    csv = (
        "sku,name,price,currency,active\n"
        "Чай,Подарок,5,RUB,1\n"
        "A2,  ЧАЙ,10,RUB,true\n"
        "A1,Чай,11,RUB,true\n"
        "A0,Иван-чай,9,RUB,true\n"
        "A3,Чай,7,RUB,false\n"
    ).encode()
    first = await service.preview_import(FIRST, csv, format="csv")
    second = await service.preview_import(SECOND, (HEADER + "A1,Чай,99,RUB\n").encode(), format="csv")
    await service.confirm_import(FIRST, first.id, key=RequestKey("search-1"))
    await service.confirm_import(SECOND, second.id, key=RequestKey("search-2"))

    assert [item.sku for item in await service.search(FIRST, "Чай")] == ["Чай", "A1", "A2", "A0"]
    assert [item.sku for item in await service.search(FIRST, "Чай", limit=2)] == ["Чай", "A1"]
    assert await service.search(FIRST, "%") == ()
    assert await service.search(FIRST, "неизвестный товар") == ()
    other, = await service.search(SECOND, "Чай")
    assert other.price == Money(9900, "RUB")


@pytest.mark.asyncio
async def test_confirm_retries_preserve_identity_and_do_not_reapply(catalog):
    _, service = catalog
    first = await service.preview_import(FIRST, (HEADER + "A,Tea,10,RUB\n").encode(), format="csv")
    attempt = RequestKey("update-1")
    assert await asyncio.gather(
        service.confirm_import(FIRST, first.id, key=attempt),
        service.confirm_import(FIRST, first.id, key=attempt),
    ) == [ImportResult(1, 0), ImportResult(1, 0)]
    original, = await service.search(FIRST, "A")

    second = await service.preview_import(FIRST, (HEADER + "A,Чай,12.25,RUB\n").encode(), format="csv")
    with pytest.raises(Conflict):
        await service.confirm_import(FIRST, second.id, key=attempt)
    assert await service.confirm_import(FIRST, second.id, key=RequestKey("update-2")) == ImportResult(0, 1)
    assert await service.confirm_import(FIRST, first.id, key=attempt) == ImportResult(1, 0)
    updated, = await service.search(FIRST, "A")
    assert updated.id == original.id
    assert updated.price == Money(1225, "RUB")
    with pytest.raises(NotFound):
        await service.confirm_import(FIRST, first.id, key=RequestKey("new-key"))


@pytest.mark.asyncio
async def test_invalid_preview_and_unauthorized_import_leave_catalog_unchanged(catalog):
    path, service = catalog
    with pytest.raises(Forbidden):
        await service.preview_import(PARTICIPANT, HEADER.encode(), format="csv")
    preview = await service.preview_import(
        FIRST, (HEADER + "A,Tea,10,RUB\nB,Coffee,-20,RUB\n").encode(), format="csv"
    )
    assert preview.errors
    with pytest.raises(NotFound):
        await service.confirm_import(FIRST, preview.id, key=RequestKey("invalid"))
    assert await service.search(FIRST, "A") == ()

    pending = await service.preview_import(MANAGER, (HEADER + "A,Tea,10,RUB\n").encode(), format="csv")
    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            "UPDATE business_members SET enabled = 0 WHERE business_id = ? AND telegram_user_id = ?",
            (str(MANAGER.business_id), MANAGER.actor_id),
        )
        await connection.commit()
    with pytest.raises(Forbidden):
        await service.confirm_import(MANAGER, pending.id, key=RequestKey("revoked"))
    with pytest.raises(Forbidden):
        await service.search(MANAGER, "Tea")
    assert await service.search(FIRST, "Tea") == ()


@pytest.mark.asyncio
async def test_failed_confirm_rolls_back_all_rows_and_can_retry(catalog):
    path, service = catalog
    preview = await service.preview_import(
        FIRST, (HEADER + "A,Tea,10,RUB\nB,Coffee,20,RUB\n").encode(), format="csv"
    )
    key = RequestKey("retry")
    async with aiosqlite.connect(path) as connection:
        await connection.execute(
            """
            CREATE TRIGGER reject_b BEFORE INSERT ON catalog_items
            WHEN NEW.sku = 'B' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
        await service.confirm_import(FIRST, preview.id, key=key)
    assert await service.search(FIRST, "A") == ()

    async with aiosqlite.connect(path) as connection:
        await connection.execute("DROP TRIGGER reject_b")
    assert await service.confirm_import(FIRST, preview.id, key=key) == ImportResult(2, 0)


@pytest.mark.asyncio
async def test_migration_from_v1_preserves_catalog(tmp_path):
    path = tmp_path / "v1.sqlite3"
    item_id = UUID(int=7)
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.executescript(files("app.db").joinpath("schema.sql").read_text(encoding="utf-8"))
        await connection.execute("PRAGMA user_version = 1")
        await connection.execute(
            "INSERT INTO businesses (id, name, currency) VALUES (?, 'Office', 'RUB')",
            (str(FIRST.business_id),),
        )
        await connection.execute(
            """
            INSERT INTO catalog_items (business_id, id, sku, name, unit_price_minor, currency)
            VALUES (?, ?, 'A', 'Tea', 1500, 'RUB')
            """,
            (str(FIRST.business_id), str(item_id)),
        )
        await connection.commit()

    repository = Repository(path)
    await repository.initialize()
    await repository.initialize()
    async with repository.transaction(FIRST.business_id, write=False) as transaction:
        item = await transaction.get_catalog_item(item_id)
    assert (item.name, item.price, item.unit) == ("Tea", Money(1500, "RUB"), "")
    async with aiosqlite.connect(path) as connection:
        assert await connection.execute_fetchall("PRAGMA user_version") == [(5,)]
        assert await connection.execute_fetchall("PRAGMA foreign_key_check") == []
