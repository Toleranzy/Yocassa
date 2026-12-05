# Контракты приложения

В T01 согласованы типы и интерфейсы для T02–T10. Реализованы репозиторий SQLite, каталог, заказы, тестовые платежи и извлечение намерений. Все сигнатуры используют Python 3.11. Параметры после `*` передаются по имени, методы с I/O асинхронны. Обозначение `UUID` относится к внутренним ID, а `int` в полях Telegram — к идентификаторам платформы. Время хранится в UTC.

## Контекст и ошибки — `app/contracts.py`

- `TenantContext(business_id: UUID, actor_id: int, chat_id: int)`. Telegram-адаптер получает `actor_id` и `chat_id` из авторизованного update, а бизнес — из активной привязки чата. В личном чате бизнес выбирается из доступных пользователю привязок. Роль и членство сервис проверяет по данным репозитория.
- `RequestKey(value: str)` идентифицирует изменяющую команду в пределах бизнеса и операции. Сервис сверяет автора и нормализованную полезную нагрузку при повторе.
- `NotFound` для отсутствующего или чужого объекта, `Forbidden` для недостаточной роли в доступном бизнесе, `InvalidInput` для некорректных аргументов, `Conflict` для устаревшей версии или несовпадающей нагрузки под тем же ключом и `InvalidTransition` для запрещённого перехода. `ProviderUnavailable` означает, что операция не была отправлена или недоступна, `OutcomeUnknown` — результат отправленной операции нужно сверить. В ответ пользователю идут только безопасные сообщения.
- Тесты T02/T07 проверяют обращение к чужому ID, подмену business_id и смену полномочий между запросами.

## Деньги и заказы — `app/orders/pricing.py`, `app/orders/service.py`

`Money(amount_minor: int, currency: str)` определён в `app/db/models.py`. Он хранит неотрицательную сумму в диапазоне целого SQLite и трёхбуквенный код валюты. Суммы в разных валютах несовместимы. Каталог разбирает десятичные цены без float и отклоняет точность выше числа знаков валюты. Для рублей это два знака. `split_minor(total: int, weights: Mapping[UUID, int]) -> dict[UUID, int]` распределяет копейки по положительным целым весам методом наибольших остатков. При равных остатках приоритет у меньшего UUID. Проверяются сумма долей, порядок при равенстве, нулевой итог и недопустимые аргументы.

DTO заказа:

| Тип | Поля |
| --- | --- |
| `OrderDTO` | `id: UUID`, `business_id: UUID`, `chat_id: int`, `status: OrderStatus`, `version: int`, `total: Money`, `items: tuple[OrderItemDTO, ...]`, `participants: tuple[ParticipantDTO, ...]`. Доли по снимкам доступны в вычисляемом `beneficiary_totals: dict[int, Money]`. |
| `OrderItemDTO` | `id: UUID`, `catalog_item_id: UUID`, `beneficiary_id: int`, `name_snapshot: str`, `unit_price_snapshot: Money`, `quantity: int`, `notes: str` |
| `ParticipantDTO` | `user_id: int`, `display_name: str`, `status: ParticipantStatus` |
| `AllocationDTO` | `id: UUID`, `order_id: UUID`, `order_item_id: UUID`, `beneficiary_id: int`, `payer_id: int`, `amount: Money`, `quantity: int` |
| `AddItem` | `catalog_item_id: UUID`, `beneficiary_id: int`, `quantity: int`, `notes: str` |
| `ChangeItem` | `item_id: UUID`, `quantity: int\|None`, `catalog_item_id: UUID\|None`, `notes: str\|None`, `beneficiary_id: int\|None` |
| `RemoveItem` | `item_id: UUID` |
| `TransferItem` | `item_id: UUID`, `beneficiary_id: int`, `quantity: int` |
| `RemoveParticipant` | `beneficiary_id: int` |

`OrderEdit` из `app/orders/commands.py` включает пять перечисленных команд изменения. `None` в `ChangeItem` означает сохранить поле. Количество положительное. При смене товара или добавлении позиции сервис берёт цену и название активного товара из каталога. При изменении количества или переносе сохраняет снимок. Частичный перенос оставляет исходную строку и создаёт новую для получателя. Удаление последней позиции участника помечает его отменённым, а новое добавление возвращает статус `pending`.

```python
async def create(ctx: TenantContext, *, key: RequestKey) -> OrderDTO: ...
async def get(ctx: TenantContext, order_id: UUID) -> OrderDTO: ...
async def get_active(ctx: TenantContext) -> OrderDTO | None: ...
async def history(ctx: TenantContext, order_id: UUID) -> tuple[OrderEvent, ...]: ...
async def allocations(ctx: TenantContext, order_id: UUID) -> tuple[AllocationDTO, ...]: ...
async def edit(ctx: TenantContext, order_id: UUID, edit: OrderEdit,
               *, expected_version: int, key: RequestKey) -> OrderDTO: ...
async def request_confirmation(ctx: TenantContext, order_id: UUID,
                               *, expected_version: int, key: RequestKey) -> OrderDTO: ...
async def confirm(ctx: TenantContext, order_id: UUID,
                  *, expected_version: int, key: RequestKey,
                  payer_by_beneficiary: Mapping[int, int] | None = None) -> OrderDTO: ...
async def cancel_unpaid(ctx: TenantContext, order_id: UUID,
                        *, expected_version: int, key: RequestKey) -> OrderDTO: ...
```

- `OrderService(repository)` сверяет активное членство, привязку чата и принадлежность заказа чату при каждом вызове, включая повтор команды. Один активный заказ на привязанный чат, повтор создания с новым ключом даёт `Conflict`. Участник меняет свою долю, менеджер или владелец — любые доли. Перенос к другому получателю, запрос подтверждения, подтверждение и отмена общего заказа требуют роли менеджера или владельца.
- `draft → collecting → awaiting_confirmation → confirmed → partially_paid → paid`. Из `confirmed` возможен переход сразу в `paid`. Правка в `awaiting_confirmation` возвращает заказ в `collecting` и делает старое подтверждение недействительным. Пустой заказ нельзя передать на подтверждение.
- До выставления счёта неоплаченный заказ можно перевести в терминальный `cancelled`. При выставленном счёте T09 использует отдельное событие корректировки, отменяет или сверяет старый счёт и, при необходимости, инициирует явно подтверждённый возврат. Непогашенные обязательства выделяются в новую ревизию со ссылкой на предыдущую. Старая сумма, снимки, получатель и плательщик сохраняются. Переход в `cancelled` разрешён после устранения неопределённости по открытым счетам и фиксации обязательств по возврату.
- Статусы участника: `pending → invoiced → partially_paid → paid` с возможностью сразу перейти в `paid`. Отмена без платежа даёт `cancelled`. При возврате статус `refund_pending`, затем `refunded` для полного возврата доли либо `partially_refunded` для частичного. Статус вычисляется по allocations и их подтверждённым платежам/возвратам.
- При подтверждении T04 записывает одну allocation на позицию по точному снимку цены и количества. По умолчанию плательщик — получатель. `payer_by_beneficiary` позволяет менеджеру указать другого активного участника бизнеса, в том числе одного плательщика за несколько человек. Само подтверждение фиксирует распределение, выставление счёта относится к T05. Сумма allocations равна сумме позиций. Счёт закрепляет выбранные allocations за одним плательщиком и равен их сумме. Одну allocation нельзя включить в два действующих счета или оплатить дважды. Истёкший/отменённый счёт освобождает закрепление только после окончательного статуса провайдера.
- Тесты T04–T05: чужая доля, гонка подтверждений, повтор команды, фиксация цены, оплата за коллегу и отказ в повторном закреплении копеек.

## Хранение — `app/db/repository.py`

```python
# Методы Repository(path: str | Path)
async def initialize() -> None: ...
def transaction(business_id: UUID, *, write: bool = True) -> AbstractAsyncContextManager[UnitOfWork]: ...

# Методы UnitOfWork, бизнес закреплён за транзакцией
async def get_order(order_id: UUID) -> OrderDTO: ...
async def insert_order(order: OrderDTO, *, created_by: int) -> None: ...
async def update_order(order: OrderDTO, *, expected_version: int) -> None: ...
async def get_catalog_item(item_id: UUID) -> CatalogItemDTO: ...
async def get_active_order(chat_id: int) -> OrderDTO | None: ...
async def get_role(actor_id: int) -> Role | None: ...
async def get_member_display_name(user_id: int) -> str: ...
async def has_active_chat(chat_id: int) -> bool: ...
async def has_order_payments(order_id: UUID) -> bool: ...
async def insert_allocations(order: OrderDTO, allocations: tuple[AllocationDTO, ...]) -> None: ...
async def get_allocations(order_id: UUID) -> tuple[AllocationDTO, ...]: ...
async def append_event(event: OrderEvent) -> None: ...
async def get_order_events(order_id: UUID) -> tuple[OrderEvent, ...]: ...
```

`OrderEvent(order_id: UUID, business_id: UUID, actor_id: int, chat_id: int, source: Literal["telegram", "system"], event_type: str, payload: dict[str, JsonValue], occurred_at: datetime)`. Для системных событий используется actor_id бота. `JsonValue` — JSON-совместимое значение. `Role`: `owner`, `manager`, `participant`.

Репозиторий принимает путь к файлу SQLite 3.38 или новее с поддержкой JSON. `initialize()` атомарно применяет миграции до версии 6. Миграции сохраняют текущий каталог, счета, журнал Telegram updates и настройки бизнеса. Версия 6 добавляет расписание сверки платежей MCP. Неизвестная версия требует явной миграции. Режим `write=False` открывает транзакцию только для чтения.

SQLite FK включены на каждом соединении. Составные ключи связывают дочерние сущности с родителями внутри одного бизнеса и заказа. Репозиторий получает уже проверенный `business_id` от сервиса. `get_role` учитывает отключение членства, `get_active_order` учитывает отключение чата. История остаётся доступна через scoped-выборку после проверки прав в сервисе. `insert_order` принимает Telegram ID активного создателя и требует версию 1 и активную привязку чата.

Изменение агрегата, проверка версии, журнал событий и запись идемпотентности входят в одну write-транзакцию. `update_order` требует новую версию `expected_version + 1` и возвращает `Conflict` при несовпадении версии. Он сохраняет переданный снимок позиций и участников, запрещает смену чата и валюты и откатывает собственные изменения при ошибке ограничения. Проверку бизнес-переходов выполняет сервис заказа. Позиции выдаются по ID, участники по Telegram ID. Контекст освобождает соединение после commit или rollback, включая отмену coroutine в теле транзакции. Вызовы LLM, Telegram и MCP выполняются вне write-транзакций. Тесты T02 покрывают параллельную инициализацию и редактирование, rollback, FK и чтение/запись с чужим ID.

## Каталог и извлечение намерения — `app/catalog/service.py`, `app/ai/schemas.py`

```python
async def preview_import(ctx: TenantContext, data: bytes, *,
                         format: Literal["csv", "markdown"]) -> ImportPreview: ...
async def confirm_import(ctx: TenantContext, preview_id: UUID, *,
                         key: RequestKey) -> ImportResult: ...
async def search(ctx: TenantContext, query: str, *, limit: int = 5) -> tuple[CatalogItemDTO, ...]: ...
async def extract(text: str, *, locale: str) -> IntentResult: ...
async def resolve(ctx: TenantContext, intent: IntentResult, *, locale: str,
                  order_id: UUID | None = None) -> ProposedEdit | Clarify | NoIntent: ...
```

- `CatalogItemDTO(id: UUID, business_id: UUID, sku: str, name: str, description: str, price: Money, active: bool, unit: str = "")`, SKU уникален внутри бизнеса. `ImportPreview(id: UUID, rows: tuple[ImportRow, ...], errors: tuple[RowError, ...])`. `ImportRow(sku: str, name: str, description: str, price: Money, active: bool, unit: str = "")`. `RowError(line: int, field: str, message: str)`. `ImportResult(inserted: int, updated: int)`.
- UTF-8 с необязательным BOM, максимум 1 МиБ. CSV разделён запятыми, Markdown содержит одну таблицу. Обязательны SKU, название, цена и валюта. Дубли SKU в одном файле, неизвестная точность и несовпадение валюты дают ошибки. Для цены применяются минимальные единицы ISO 4217. Пустое значение активности означает активную позицию.
- Владелец или менеджер получает предпросмотр. Только предпросмотр без ошибок сохраняется в SQLite и доступен тому же автору в том же бизнесе. Подтверждение атомарно обновляет товары по SKU, сохраняя их ID, записывает результат команды и удаляет предпросмотр. Повтор подтверждения с тем же ключом и автором возвращает сохранённый результат. Устаревшая валюта или новая нагрузка под тем же ключом дают `Conflict`. Чужой, отклонённый или уже использованный с другим ключом предпросмотр даёт `NotFound`. Сервис проверяет действующую роль при каждом запросе.
- Поиск доступен активным участникам бизнеса и возвращает активных кандидатов. Порядок стабилен: точный SKU с учётом регистра, точное нормализованное название, затем вхождение в название. Нормализация применяет NFKC, Unicode casefold и свёртку пробельных символов. При равном ранге сортировка по SKU. Не найдено — пустой кортеж. Несколько подходящих товаров требуют выбора пользователя.
- `IntentResult` — строго валидируемое объединение `AddIntent(query: str, quantity: int, notes: str)`, `ChangeIntent(item_query: str, quantity: int)`, `RemoveIntent(item_query: str)`, `Clarify(question: str)` и `NoIntent`. Дискриминатор `kind`: `add\|change\|remove\|clarify\|none`, дополнительные поля запрещены. Неизвестный SKU, невалидные аргументы и конфликт намерений ведут к уточнению или `NoIntent` без мутации. Цены, получатель, права, состояния и финансовые действия определяются приложением после проверки. При недоступном LLM возвращается ошибка доступности, а не синтетическая операция.
- `IntentExtractor` из `app/ai/agent.py` принимает один вызов инструмента. Его аргументы проверяются локально без приведения типов. Название или SKU и непустые примечания должны встречаться в исходном сообщении. Для неполных или нескольких вызовов приложение формулирует собственный вопрос. `IntentProviderUnavailable` означает сбой HTTP, таймаут или повреждённый ответ. Настройки `YOCASSA_LLM_PROVIDER`, `YOCASSA_LLM_MODEL` и `YOCASSA_LLM_API_KEY` читаются из окружения и `.env`. В OpenAI передаются текст сообщения и локаль в роли пользователя, а список функций и системные правила передаются отдельно.
- `OrderIntentResolver` из `app/ai/resolver.py` проверяет активный чат и членство через сервис заказа. `add` выбирает точный SKU или единственное точное нормализованное название в активном каталоге. `change` и `remove` выбирают единственный точный снимок названия среди позиций вызывающего участника. Результат `ProposedEdit(edit: AddItem | ChangeItem | RemoveItem, order_id: UUID | None, expected_version: int | None)` содержит серверные идентификаторы и ожидаемую версию. При отсутствии активного заказа добавление возвращает пустые ID и версию. Применение команды остаётся за вызывающим приложением и повторно проверяется сервисом заказов.
- Тесты T03/T06: изолированные каталоги, дубли SKU, неверная цена, неоднозначность, неизвестные поля схемы, попытка навязать цену или платёж, сбой провайдера и отсутствие записи в SQLite при распознавании.

## Платёжный сервис и адаптер — `app/payments/service.py`, `app/payments/base.py`

```python
# Сервис
async def issue_invoice(ctx: TenantContext, order_id: UUID, allocation_ids: tuple[UUID, ...],
                        *, expected_version: int, key: RequestKey) -> PaymentDTO: ...
async def get_payment(ctx: TenantContext, payment_id: UUID) -> PaymentDTO: ...
async def refresh_payment(ctx: TenantContext, payment_id: UUID) -> PaymentDTO: ...
# RefundService
async def request_refund(ctx: TenantContext, payment_id: UUID, splits: tuple[RefundSplit, ...],
                         *, reason: str, key: RequestKey) -> RefundDTO: ...
async def approve_refund(ctx: TenantContext, refund_id: UUID, *, key: RequestKey) -> RefundDTO: ...
async def refresh_refund(ctx: TenantContext, refund_id: UUID) -> RefundDTO: ...

# Адаптер уже выбран для конкретного бизнеса
async def capabilities() -> frozenset[PaymentCapability]: ...
async def create_payment(request: CreatePaymentRequest,
                         *, idempotency_key: str) -> ProviderPayment: ...
async def get_payment(provider_payment_id: str) -> ProviderPayment: ...
async def refund(request: CreateRefundRequest, *, idempotency_key: str) -> ProviderRefund: ...
async def get_refund(provider_refund_id: str) -> ProviderRefund: ...
async def reconcile(operation: FinancialOperation,
                    *, idempotency_key: str) -> ReconciliationResult: ...
```

| Тип | Поля |
| --- | --- |
| `CreatePaymentRequest` | `merchant_reference: UUID`, `amount: Money`, `description: str`, `lines: tuple[ReceiptLine, ...]`, `expires_at: datetime\|None` |
| `ReceiptLine` | `name: str`, `unit_price: Money`, `quantity: int` |
| `ProviderPayment` | `provider_payment_id: str`, `merchant_reference: UUID`, `amount: Money`, `status: PaymentStatus`, `confirmation_url: str\|None`, `expires_at: datetime\|None` |
| `CreateRefundRequest` | `merchant_reference: UUID`, `provider_payment_id: str`, `amount: Money`, `reason: str` |
| `ProviderRefund` | `provider_refund_id: str`, `merchant_reference: UUID`, `provider_payment_id: str`, `amount: Money`, `status: RefundStatus` |
| `PaymentDTO` | `id: UUID`, `order_id: UUID`, `payer_id: int`, `allocation_ids: tuple[UUID, ...]`, `mode: Literal["mock", "mcp"]`, `status: PaymentStatus`, `amount: Money`, `provider_payment_id: str\|None`, `confirmation_url: str\|None`, `expires_at: datetime\|None` |
| `RefundDTO` | `id: UUID`, `payment_id: UUID`, `amount: Money`, `status: RefundStatus`, `approved_by: int\|None`, `provider_refund_id: str\|None` |
| `RefundSplit` | `allocation_id: UUID`, `amount: Money` |
| `ReconciliationResult` | `Found(result: ProviderPayment\|ProviderRefund)\|DefinitelyAbsent\|Unresolved` |

- Счёт создаётся после подтверждения. Плательщик запрашивает свою ссылку, в том числе на согласованные доли других участников. Его ID берётся из контекста. Менеджер видит сводные статусы в своём чате, ссылки показываются только плательщику. В возврате плательщик следует из исходного платежа. T09 сохраняет подтверждаемую заявку с allocations, причиной и суммой. Подтверждение менеджера атомарно резервирует остаток: сумма успешных и незавершённых возвратов плюс новый возврат не может превысить оплаченную сумму выбранных allocations.
- Платёж: `creating → pending → succeeded\|canceled\|expired`, возможен сразу конечный ответ провайдера. `succeeded → partially_refunded → refunded` или сразу `refunded`. Возврат: `awaiting_approval → submitting → pending → succeeded\|failed`, возможен терминальный результат сразу после отправки. Отказ до вызова или окончательная ошибка провайдера освобождают резерв. Неопределённый ответ переводит попытку в `unknown` и сохраняет резерв до сверки.
- `PaymentCapability` и `FinancialOperation` — перечисления операций. Первая отражает поддерживаемые `create_payment`, `get_payment`, `refund`, `get_refund`, `reconcile_payment`, `reconcile_refund`, вторая — изменяющие `create_payment` и `refund`. Реальный MCP-адаптер сверяет их с `list_tools` и `inputSchema`. Если сверка недоступна, возвращается `Unresolved`. Если обязательные для запроса поля невозможно выразить в схеме, возвращается `ProviderUnavailable`.
- Mock использует предсказуемые локальные идентификаторы и отдельный набор статусов/ссылок с явным признаком тестового режима. Успех, ожидание и отказ задаются в тесте. Проверки T05/T09/T10 включают повторы, неизвестный результат, частичный возврат, гонки за остаток, отсутствующий MCP tool и несовпадающую сумму ответа.
- Команда менеджера `/confirm ID_заказа ВЕРСИЯ ID_участника:ID_плательщика ...` передаёт пары в `OrderService.confirm`. Группа, роль, версия и состав участников проверяются до записи распределений.
- Для объявленной схемы с полем `confirmation_url` и без `paid` адаптер принимает `succeeded` после проверки ответа `get_payment`, метки заказа, ID, суммы и валюты. Явное `paid`, отличное от `true`, отклоняется. Сверка через `get_payments` или `get_payments_list` требует однозначного результата и отдельного `get_payment`. Неоднозначный или пустой результат сохраняет резерв.

В T05:

- `PaymentService(repository, provider, *, timeout=10)` использует переданный адаптер и сохраняет пару `mode` / `connection_ref` вместе со счётом. Mock-ссылки имеют вид `https://payments.invalid/mock/…`. Реестр mock существует в памяти экземпляра провайдера. Отсутствие записи после перезапуска даёт `Unresolved`.
- `issue_invoice` проверяет версию для нового счёта. Выбранные allocations должны принадлежать заказу и быть назначены вызывающему плательщику. Сервис сверяет цены и количества из сохранённых снимков. Нулевые суммы обходятся без счёта. Повтор с прежним ключом возвращает текущий статус старого счёта. Новый ключ с точно таким же набором занятых allocations возвращает тот же действующий счёт, а частичное пересечение даёт `Conflict`.
- Только плательщик получает ссылку. Менеджер или владелец видит статус счёта в его чате, включая возможность сверки. Отправка `prepared`-операции требует полномочий плательщика.
- При подтверждённом отказе или истечении резерв освобождается. Повторное выставление создаёт новую запись с новым ключом, сохраняя исходную сумму и историю. Таймаут, несовпадение ID/суммы/валюты и сбой записи после ответа сохраняют резерв до сверки. `DefinitelyAbsent` означает, что операция уже не сможет появиться под этим ключом.
- Переходы платежа и производные статусы заказа и участников фиксируются одной транзакцией. Повторный или запоздалый статус ожидания сохраняет уже полученный конечный результат.

В T09:

- `RefundService` сохраняет заявку без вызова провайдера. Участник может запросить возврат своей доли, плательщик — долей своего платежа, менеджер — долей заказа в своём чате. Подтверждение менеджера атомарно резервирует остаток по каждой оплаченной allocation и отправляет возврат на исходный provider payment ID. Успешные и незавершённые операции уменьшают доступный остаток. Повтор подтверждения возвращает сохранённое состояние. Неопределённый ответ требует сверки, окончательный отказ освобождает остаток.
- `cancel_invoice(ctx, payment_id)` требует роль менеджера, сверяет статус и вызывает отмену только для открытого счёта. Освобождение оплачиваемых долей происходит после подтверждённой отмены или истечения. `cancel_after_correction` закрывает выставленный заказ после отмены открытых счетов и полного возврата успешных оплат. `revise_corrected` связывает новый черновик с закрытым заказом, копирует снимки его позиций и оставляет историю счетов в прежней версии.
- `ReminderService.set_enabled` требует управленческую роль для заказа, а `run_once` разбирает до 20 неоплаченных счетов за проход. Включение, счётчик и время следующей попытки хранятся в SQLite. Провайдер сверяется перед личной отправкой плательщику. Максимум три попытки на счёт с интервалом 30 минут, включая ошибки доставки или сверки. Остановка и повторное включение счётчик не сбрасывают.
- `PaymentStatusPoller.run_once` независимо от напоминаний выбирает до 20 неоплаченных и неопределённых счетов MCP. Время следующей попытки фиксируется в SQLite до сетевого запроса с интервалом пять минут. Фоновая сверка использует только чтение у провайдера. Сохранённые счета mock с известным provider ID можно восстановить по SQLite после перезапуска.

В T10:

- `PaymentConnections` выбирает адаптер по режиму и псевдониму бизнеса для нового счёта либо по сохранённому подключению для существующего. Отсутствующий токен или конфигурация MCP до резервирования дают `ProviderUnavailable`.
- `YooKassaMCPProvider` через Python MCP SDK подключается к `https://mcp.yookassa.ru` по Streamable HTTP с Bearer-токеном. После `initialize` он читает все страницы `list_tools`. Аргументы финансового вызова проходят проверку по объявленной `inputSchema`. Несовместимая схема отклоняется до отправки. Данные в ответе проходят проверку ID, ссылки на заказ, суммы и статуса.
- Используется `create_payment` и корреляция по метаданным или метке в описании. Ключ идемпотентности передаётся, если его принимает схема. Можно читать платежи и возвраты с сохранённой корреляцией. Создание возврата и отмена платежа через этот адаптер недоступны. Отсутствие результата в ограниченной выдаче списка не освобождает резерв. После отправки ошибочный или непроверяемый ответ даёт `OutcomeUnknown`.
- Тесты T10 используют синтетические MCP JSON-RPC ответы и схемы. Официальный адрес, транспорт и перечень операций сверены с [инструкцией ЮKassa](https://github.com/yookassa/yookassa-mcp/tree/b2723620ac9b12871f109f9b31136210fb7da07e). Живой контракт инструментов и тестовые операции требуют доступа к серверу и токена тестового магазина.

## Идемпотентность и сверка

1. Сервис записывает результат команды или ссылку на платёжное намерение вместе с мутацией в SQLite. Уникальность — `(business_id, operation, request_key)`. Повтор той же нагрузки от того же автора возвращает записанный результат или текущее состояние намерения. Повтор с изменённой нагрузкой даёт `Conflict` после проверки доступа. Telegram формирует ключ из идентификатора бота и `update_id`, а обработчик использует отдельный суффикс для каждого изменяющего действия внутри update.
2. Для создания счёта/возврата первая транзакция фиксирует локальный ID операции, неизменяемую нагрузку, резервы и уникальный ключ провайдера. Операция перед отправкой атомарно переводится из `prepared` в `in_flight`. Второй обработчик не отправляет её повторно. Нормализованный ответ, provider ID и состояния сохраняются в следующей транзакции. Уникальность provider ID проверяется в пределах платёжного подключения и типа операции.
3. При таймауте, несогласованном ответе или аварии после `in_flight` попытка восстанавливается как неопределённая. Сначала сверка по provider ID, merchant reference или ключу. Резерв освобождается только после подтверждения отсутствия операции либо её окончательного отказа. Повторная отправка возможна только после подтверждения отсутствия и с тем же payload/ключом. Если адаптер не умеет получить достоверный результат, операция остаётся на ручной сверке. При восстановлении после сбоя проверяется также `prepared`, где отправка ещё не началась.
4. Повторный или запоздалый статус обновляется условно по допустимым переходам. Финансовая сумма, валюта и принадлежность результата проверяются перед применением. Тестируются авария после вызова до commit, параллельный claim и устаревший статус.

## Telegram и настройка бизнеса — `app/bot/`, `app/onboarding/service.py`

- В T07 aiogram получает `actor_id` из сообщения или callback. `Repository.resolve_telegram_context(actor_id, group_chat_id)` выбирает бизнес по активной привязке и проверяет членство. В личном чате при нескольких доступных группах пользователь указывает ID группы для `/my` или `/pay`. Платёжная ссылка и кнопка симуляции отправляются только в личный чат плательщика.
- `build_dispatcher(repository, extractor, provider)` связывает обработчики с сервисами. Callback заказа содержит тип действия, UUID и ожидаемую версию. Сервис повторно проверяет чат, роль и версию перед изменением. Ключ Telegram update состоит из ID бота и `update_id`. Диспетчер сохраняет его до обработки и пропускает повторы, в том числе после перезапуска. При прерывании после регистрации повторный update автоматически не выполняется; следующая команда проверяет сохранённое состояние.
- Тестовую привязку можно создать через `python -m app.bot.demo`, где полномочия задаются локальным оператором. Polling включается `python -m app.main --poll` с `YOCASSA_TELEGRAM_BOT_TOKEN`. Тесты прогоняют Telegram updates через aiogram и записывают исходящие методы локальным транспортом.

- `resolve_context(actor_id: int, chat_id: int, *, selected_business_id: UUID | None) -> TenantContext` проверяет привязку и доступ по Telegram-идентичности. Для callback дополнительно проверяются действие, автор или роль, принадлежность объекта и версия заказа. В ответах группы показываются только разрешённые сводки.
- `/start` и `/help` объясняют доступные действия, `/order` показывает текущий заказ, `/my` — свою долю, `/pay` — ссылку плательщика, `/status` — разрешённую сводку. `/cancel` запрашивает отмену своей доли или общего заказа у менеджера, а финансовый результат требует отдельного подтверждения. Сообщения группы идут через извлечение намерений и каталог.
- `/items [страница]` показывает номера строк активного заказа, принадлежащих участнику. При изменении или удалении можно передать `#UUID` как `item_query`. Поиск такого номера ограничен строками этого участника в текущем заказе.
- В T08 `/setup Название | RUB | mock` вызывает `begin(member, request) -> SetupDraft`. Telegram-адаптер проверяет актуальное членство и роль через `getChatMember` для начала, загрузки и подтверждения. `prepare_catalog(member, draft, data, *, format) -> ImportPreview` проверяет файл и заменяет ID предпросмотра. `confirm(member, preview_id) -> BusinessDTO` атомарно сохраняет группу, владельца, платёжный режим и прайс. ID бизнеса определяется на сервере. Предпросмотр привязан к автору и группе и погашается после успешного подтверждения.
- `SetupRequest(name: str, currency: str, payment_mode: Literal["mock", "mcp"], payment_connection_ref: str\|None = None)`. `BusinessDTO(id: UUID, name: str, currency: str, payment_mode: Literal["mock", "mcp"])`. Существующую привязку может менять только её владелец с действующими правами администратора. Валюта существующего бизнеса сохраняется. Обновление цены по SKU сохраняет ID позиции и снимки ранее созданных заказов.
- `join(member)` добавляет проверенного участника подключённой группы с ролью participant, сохраняя существующие роли и запрет для отключённых участников. MCP-псевдоним берётся из серверных настроек для данного чата, значения ключей через бота не принимаются. Смена платёжных параметров блокируется при незавершённых счетах. Выставление нового счёта требует совпадения режима и ссылки подключения с активным адаптером. Реальный адаптер запланирован в T10.
- Главное меню Telegram и кнопки в карточках используют короткоживущие ссылки на действия. Обработчик привязывает кнопку к чату и, для персонального действия, к автору. Изменение корзины, выбор плательщиков и возврат заказа к редактированию проверяют идентификатор бизнеса, версию заказа и роль. Платёжная карточка хранит ссылку на существующий счёт для сверки.
- `OrderService.reopen_for_edit` с ожидаемой версией и ключом запроса переводит заказ из `awaiting_confirmation` в `collecting` по действию менеджера. В мастере настройки `OnboardingService.select_payment_mode` проверяет владельца, выдаёт новый ID проверенного прайса и сохраняет выбранный режим. Финальное подтверждение использует этот ID.
- Кнопка возврата доступна исходному плательщику по счёту mock. `RefundService.refundable_splits` возвращает остатки по его долям с учётом уже зарезервированных и исполненных возвратов. Менеджер получает сумму, имя и причину в личном чате. `RefundService.decline_refund` завершает ожидающий запрос статусом `failed` и записывает событие `refund.declined`. Отклонение сохраняется локально.

## Проверка T01

Из корня репозитория: `python -m pip install ".[test]"`, `python -m pip check`, `python -m app.main`, `python -m pytest`. CI выполняет эти команды на Python 3.11 и 3.12. Smoke-тесты проверяют импорт зависимостей, приоритет переменных среды, запуск установленного пакета без ключей и безопасный вывод при ошибке конфигурации. Примеры CSV и Markdown проверяются в `tests/test_catalog_import.py`, сквозной сценарий с тестовой оплатой — в `tests/test_telegram_flow.py`.
