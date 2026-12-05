import sys

from pydantic import ValidationError

from app.config import Settings


def main() -> int:
    """Check local configuration without starting services."""
    try:
        Settings()
    except (ValidationError, ValueError, OSError):
        print("Ошибка конфигурации Yocassa. Проверьте .env и переменные YOCASSA_.", file=sys.stderr)
        return 2

    print("Yocassa: конфигурация загружена. Запуск бота появится в T07.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
