# Yocassa

Telegram-агент для совместных заказов и раздельной оплаты через ЮKassa. Доступны установка пакета, проверка локальной конфигурации и репозиторий SQLite. Каталог, сервис заказов, Telegram и платёжные адаптеры описаны в очереди задач.

## Быстрый старт

Из корня репозитория, с Python 3.11 или новее:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install ".[test]"
python -m app.main
python -m pytest
```

В Windows PowerShell используйте `py -3.11 -m venv .venv` и `.\.venv\Scripts\Activate.ps1`. Можно запускать те же команды напрямую через `.venv\Scripts\python.exe`.

При необходимости скопируйте `.env.example` в `.env` и задайте `YOCASSA_DATABASE_PATH`. По умолчанию используется `data/yocassa.sqlite3`, переменная процесса имеет приоритет над `.env`. Проверка конфигурации завершается без создания базы и без подключения к внешним сервисам. GitHub Actions выполняет установку и те же проверки на Python 3.11 и 3.12 без секретов.

Для хранилища нужен SQLite 3.38+ с поддержкой JSON. Создать локальную схему из корня репозитория можно командой:

```bash
python -c "import asyncio; from app.config import Settings; from app.db.repository import Repository; asyncio.run(Repository(Settings().database_path).initialize())"
```

Повторная инициализация сохраняет данные. Тесты SQLite создают отдельные базы во временных каталогах.

## Документация

- [Требования к MVP](docs/REQUIREMENTS.md)
- [Контракты приложения](docs/CONTRACTS.md)
- [Очередь разработки](.agents/QUEUE.md)
