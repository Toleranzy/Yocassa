import argparse
import asyncio
import logging
import sqlite3
import sys
from contextlib import suppress
from urllib.request import getproxies, proxy_bypass

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand
from aiogram.utils.token import TokenValidationError, validate_token

from app.ai.agent import IntentExtractor, build_intent_extractor
from app.bot.dispatcher import build_dispatcher
from app.config import Settings
from app.contracts import InvalidInput
from app.db.repository import Repository
from app.payments.mock import MockPaymentProvider
from app.payments.base import ProviderUnavailable
from app.payments.connections import build_payment_connections
from app.payments.polling import PaymentStatusPoller
from app.payments.reminders import ReminderService
from app.payments.service import PaymentService


def _telegram_bot(token: str) -> Bot:
    proxy = None if proxy_bypass("api.telegram.org") else getproxies().get("https")
    return Bot(token, session=AiohttpSession(proxy=proxy))


async def _check_telegram(token: str) -> None:
    async with _telegram_bot(token) as bot:
        await bot.get_me(request_timeout=15)


async def _send_reminders(bot: Bot, reminders: ReminderService) -> None:
    async def send(chat_id: int, text: str) -> None:
        try:
            await bot.send_message(chat_id, text)
        except TelegramAPIError:
            logging.getLogger(__name__).info("Не удалось доставить напоминание.")

    while True:
        try:
            await reminders.run_once(send)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Хранилище напоминаний временно недоступно.")
        await asyncio.sleep(60)


async def _poll_payment_statuses(poller: PaymentStatusPoller) -> None:
    while True:
        try:
            await poller.run_once()
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Хранилище статусов платежей временно недоступно.")
        await asyncio.sleep(60)


async def _poll(settings: Settings, token: str, extractor: IntentExtractor) -> None:
    repository = Repository(settings.database_path)
    await repository.initialize()
    provider = MockPaymentProvider()
    connections = build_payment_connections(settings, provider)
    dispatcher = build_dispatcher(
        repository, extractor, provider,
        mcp_connection_refs=settings.mcp_connection_refs, connections=connections,
    )
    payments = PaymentService(repository, connections)
    async with _telegram_bot(token) as bot:
        try:
            await bot.set_my_commands([
                BotCommand(command=command, description=label)
                for command, label in (("my", "Моя корзина"), ("pay", "Оплатить"),
                                       ("status", "Статус заказа"), ("help", "Помощь"))
            ])
        except TelegramAPIError:
            logging.getLogger(__name__).info("Не удалось обновить меню Telegram.")
        workers = (
            asyncio.create_task(_send_reminders(bot, ReminderService(repository, payments))),
            asyncio.create_task(_poll_payment_statuses(PaymentStatusPoller(repository, payments))),
        )
        try:
            await dispatcher.start_polling(
                bot, allowed_updates=dispatcher.resolve_used_update_types(), handle_as_tasks=False, close_bot_session=False,
            )
        finally:
            for worker in workers:
                worker.cancel()
            for worker in workers:
                with suppress(asyncio.CancelledError):
                    await worker


def main() -> int:
    parser = argparse.ArgumentParser(description="Yocassa Telegram agent")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--poll", action="store_true", help="start Telegram polling")
    commands.add_argument("--check-telegram", action="store_true", help="verify the Telegram bot token")
    commands.add_argument("--check-mcp", metavar="ALIAS", help="list MCP capabilities without making payments")
    args = parser.parse_args()
    try:
        settings = Settings()
        if args.check_mcp:
            connections = build_payment_connections(settings, MockPaymentProvider())
            capabilities = asyncio.run(connections.get("mcp", args.check_mcp).capabilities())
            print("Возможности ЮKassa MCP:", ", ".join(sorted(capabilities)) or "нет совместимых инструментов")
            return 0
        if args.poll or args.check_telegram:
            if settings.telegram_bot_token is None:
                raise InvalidInput("Telegram requires YOCASSA_TELEGRAM_BOT_TOKEN.")
            token = settings.telegram_bot_token.get_secret_value()
            validate_token(token)
            if args.check_telegram:
                asyncio.run(_check_telegram(token))
                print("Telegram getMe: OK")
                return 0
            asyncio.run(_poll(settings, token, build_intent_extractor(settings)))
            return 0
        build_intent_extractor(settings)
    except (InvalidInput, TokenValidationError, ValueError, OSError):
        print("Ошибка конфигурации Yocassa. Проверьте .env и переменные YOCASSA_.", file=sys.stderr)
        return 2
    except TelegramAPIError:
        print("Telegram недоступен. Проверьте токен и подключение.", file=sys.stderr)
        return 1
    except ProviderUnavailable:
        print("ЮKassa MCP недоступна. Проверьте настройку подключения, токен и сеть.", file=sys.stderr)
        return 1

    print("Yocassa: конфигурация загружена. Для запуска Telegram используйте --poll.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
