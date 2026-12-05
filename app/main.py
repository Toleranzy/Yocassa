import sys

from app.ai.agent import build_intent_extractor
from app.config import Settings
from app.contracts import InvalidInput


def main() -> int:
    """Check local configuration without starting services."""
    try:
        build_intent_extractor(Settings())
    except (InvalidInput, ValueError, OSError):
        print("Ошибка конфигурации Yocassa. Проверьте .env и переменные YOCASSA_.", file=sys.stderr)
        return 2

    print("Yocassa: конфигурация загружена. Запуск бота появится в T07.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
