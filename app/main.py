import argparse
import asyncio
import sys

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError, validate_token

from app.ai.agent import IntentExtractor, build_intent_extractor
from app.bot.dispatcher import build_dispatcher
from app.config import Settings
from app.contracts import InvalidInput
from app.db.repository import Repository
from app.payments.mock import MockPaymentProvider


async def _poll(settings: Settings, token: str, extractor: IntentExtractor) -> None:
    repository = Repository(settings.database_path)
    await repository.initialize()
    dispatcher = build_dispatcher(
        repository, extractor, MockPaymentProvider(), mcp_connection_refs=settings.mcp_connection_refs,
    )
    async with Bot(token) as bot:
        await dispatcher.start_polling(
            bot, allowed_updates=dispatcher.resolve_used_update_types(), handle_as_tasks=False, close_bot_session=False,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Yocassa Telegram agent")
    parser.add_argument("--poll", action="store_true", help="start Telegram polling")
    args = parser.parse_args()
    try:
        settings = Settings()
        extractor = build_intent_extractor(settings)
        if args.poll:
            if settings.telegram_bot_token is None:
                raise InvalidInput("Polling requires YOCASSA_TELEGRAM_BOT_TOKEN.")
            token = settings.telegram_bot_token.get_secret_value()
            validate_token(token)
            asyncio.run(_poll(settings, token, extractor))
            return 0
    except (InvalidInput, TokenValidationError, ValueError, OSError):
        print("Ошибка конфигурации Yocassa. Проверьте .env и переменные YOCASSA_.", file=sys.stderr)
        return 2
    except TelegramAPIError:
        print("Telegram недоступен. Проверьте токен и подключение.", file=sys.stderr)
        return 1

    print("Yocassa: конфигурация загружена. Для запуска Telegram используйте --poll.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
