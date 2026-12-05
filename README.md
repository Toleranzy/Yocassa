# Yocassa

Telegram-агент для совместных заказов и раздельной оплаты через ЮKassa. В T01 доступны установка пакета и проверка локальной конфигурации. Каталог, хранение заказов, Telegram и платёжные адаптеры описаны в очереди задач.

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

## Документация

- [Требования к MVP](docs/REQUIREMENTS.md)
- [Контракты приложения](docs/CONTRACTS.md)
- [Очередь разработки](.agents/QUEUE.md)
