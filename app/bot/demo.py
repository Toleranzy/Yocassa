"""Seed a local test group before Telegram onboarding is available."""

import argparse
import asyncio
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import aiosqlite

from app.catalog.importer import parse_price_list
from app.config import Settings
from app.contracts import Conflict, InvalidInput
from app.db.repository import Repository


async def seed_demo(
    path: Path, chat_id: int, owner_id: int, participants: list[int], catalog_path: Path,
) -> None:
    if not -(2**63) <= chat_id < 0 or any(not 0 < user < 2**63 for user in [owner_id, *participants]):
        raise InvalidInput("Use a negative Telegram group ID and positive user IDs.")
    catalog_format = "markdown" if catalog_path.suffix.lower() in (".md", ".markdown") else "csv"
    preview = parse_price_list(catalog_path.read_bytes(), format=catalog_format, currency="RUB")
    if preview.errors:
        raise InvalidInput("Use a valid RUB price list for the demo.")
    await Repository(path).initialize()

    business_id = uuid5(NAMESPACE_URL, f"yocassa-demo:{chat_id}")
    business = str(business_id)
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.execute("BEGIN IMMEDIATE")
        bindings = await connection.execute_fetchall(
            "SELECT business_id, enabled FROM business_chats WHERE telegram_chat_id = ? AND enabled = 1",
            (chat_id,),
        )
        if bindings and bindings[0][0] != business:
            raise Conflict("This chat is already linked to a different business.")
        existing = await connection.execute_fetchall(
            "SELECT 1 FROM businesses WHERE id = ?", (business,),
        )
        if existing:
            owners = await connection.execute_fetchall(
                """
                SELECT 1 FROM business_members
                WHERE business_id = ? AND telegram_user_id = ? AND role = 'owner' AND enabled = 1
                """,
                (business, owner_id),
            )
            if not owners or not bindings:
                raise Conflict("Use the existing demo owner and active chat binding.")

        await connection.execute(
            "INSERT INTO businesses (id, name, currency) VALUES (?, 'Демо Yocassa', 'RUB') ON CONFLICT DO NOTHING",
            (business,),
        )
        await connection.execute(
            "INSERT INTO business_chats (business_id, telegram_chat_id) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (business, chat_id),
        )
        actors = sorted({owner_id, *participants})
        await connection.executemany(
            "INSERT INTO users (telegram_user_id, display_name) VALUES (?, ?) ON CONFLICT DO NOTHING",
            ((user, f"Участник {user}") for user in actors),
        )
        await connection.executemany(
            """
            INSERT INTO business_members (business_id, telegram_user_id, role)
            VALUES (?, ?, ?) ON CONFLICT DO NOTHING
            """,
            ((business, user, "owner" if user == owner_id else "participant") for user in actors),
        )
        await connection.executemany(
            """
            INSERT INTO catalog_items
                (business_id, id, sku, name, description, unit_price_minor, currency, active, unit)
            VALUES (?, ?, ?, ?, ?, ?, 'RUB', ?, ?) ON CONFLICT (business_id, sku) DO NOTHING
            """,
            (
                (
                    business, str(uuid5(business_id, row.sku)), row.sku, row.name,
                    row.description, row.price.amount_minor, row.active, row.unit,
                )
                for row in preview.rows
            ),
        )
        await connection.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chat-id", type=int, required=True)
    parser.add_argument("--owner-id", type=int, required=True)
    parser.add_argument("--participant-id", type=int, action="append", default=[])
    parser.add_argument("--catalog", type=Path, default=Path("examples/office_lunch.csv"))
    args = parser.parse_args()
    try:
        asyncio.run(seed_demo(
            Settings().database_path, args.chat_id, args.owner_id, args.participant_id, args.catalog,
        ))
    except (InvalidInput, Conflict, OSError, ValueError) as error:
        parser.exit(2, f"Ошибка настройки демо: {error}\n")
    print("Тестовая группа и каталог готовы.")


if __name__ == "__main__":
    main()
