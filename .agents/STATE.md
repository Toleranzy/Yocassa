# Текущий checkpoint

Task: T01
Branch: task/T01-bootstrap
Owner: Codex
Status: REVIEW
Base: 45fea8115a3c1f200842f6c9c53693d685a4c63f
Updated UTC: 2026-12-05

## Done
- Python-пакет, проверка конфигурации, .env.example, .gitignore и README.
- CI без секретов с матрицей Python 3.11 и 3.12.
- Контракты DTO, изоляции, каталога, заказов, платежей, транзакций и сверки в docs/CONTRACTS.md.

## Remaining / acceptance
- Ревью изменений и приёмка в main. DONE в очереди вступает в силу после merge.

## Decisions / contracts
- Конфигурация читается из окружения и необязательного .env. Точка входа проверяет её без внешних сервисов и файловых изменений.

## Verification
- На Python 3.11.18 и 3.12.14 прошли установка .[test], pip check, python -m app.main и pytest (по 4 теста).
- git check-ignore подтвердил исключение .env, .env.local, SQLite и WAL. .env.example включён в коммит.
- Проверены только каркас и конфигурация T01.

## Blockers / unknowns
- Права GitHub-интеграции на открытие PR в Toleranzy/Yocassa требуют проверки.

## Next step
- Принять T01 в main. После принятия начинается T02: схема SQLite, транзакции и тесты изоляции бизнесов.
