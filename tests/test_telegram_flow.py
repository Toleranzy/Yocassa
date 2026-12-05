import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from uuid import UUID

import aiosqlite
import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.enums import ChatType
from aiogram.methods import AnswerCallbackQuery, GetChat, GetChatMember, GetFile, SendMessage
from aiogram.types import CallbackQuery, Chat, ChatMemberLeft, ChatMemberMember, ChatMemberOwner, Document, File, Message, Update, User

from app.ai.agent import IntentExtractor
from app.ai.mock import MockIntentProvider
from app.bot.demo import seed_demo
from app.bot.dispatcher import build_dispatcher
from app.contracts import Conflict, NotFound
from app.db.models import Money, OrderStatus
from app.db.repository import Repository
from app.orders.service import OrderService
from app.payments.base import Found, OutcomeUnknown, PaymentStatus
from app.payments.connections import PaymentConnections
from app.payments.mock import MockPaymentProvider
from app.payments.reminders import ReminderService
from app.payments.service import PaymentService


GROUP = -1001001
OTHER_GROUP = -1001002
OWNER = User(id=101, is_bot=False, first_name="Owner")
ALICE = User(id=102, is_bot=False, first_name="Alice")
OTHER = User(id=201, is_bot=False, first_name="Other")
SEED = Path(__file__).resolve().parents[1] / "examples" / "office_lunch.csv"


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.members = {}
        self.files = {}

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, GetChat):
            names = {GROUP: "Кофейня", OTHER_GROUP: "Мерч"}
            return Chat(id=method.chat_id, type=ChatType.SUPERGROUP, title=names[method.chat_id])
        if isinstance(method, GetChatMember):
            user = User(id=method.user_id, is_bot=False, first_name=str(method.user_id))
            status = self.members.get((method.chat_id, method.user_id), "left")
            if status == "owner":
                return ChatMemberOwner(user=user, is_anonymous=False)
            if status == "member":
                return ChatMemberMember(user=user)
            return ChatMemberLeft(user=user)
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=method.file_id)
        if isinstance(method, SendMessage):
            return Message(
                message_id=len(self.calls), date=datetime.now(timezone.utc),
                chat=chat(method.chat_id), text=method.text,
            )
        raise AssertionError(f"Unexpected Telegram call: {type(method).__name__}")

    async def stream_content(self, url, *args, **kwargs):
        yield self.files[url.rsplit("/", 1)[-1]]


def chat(chat_id):
    return Chat(id=chat_id, type=ChatType.PRIVATE if chat_id > 0 else ChatType.SUPERGROUP)


def message(update_id, user, chat_id, text):
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id, date=datetime.now(timezone.utc),
            from_user=user, chat=chat(chat_id), text=text,
        ),
    )


def callback(update_id, user, chat_id, data):
    return Update(
        update_id=update_id,
        callback_query=CallbackQuery(
            id=f"callback-{update_id}", from_user=user, chat_instance=str(chat_id), data=data,
            message=Message(message_id=update_id, date=datetime.now(timezone.utc), chat=chat(chat_id)),
        ),
    )


@pytest_asyncio.fixture
async def telegram(tmp_path):
    path = tmp_path / "demo.sqlite3"
    await seed_demo(path, GROUP, OWNER.id, [ALICE.id], SEED)
    await seed_demo(path, OTHER_GROUP, OTHER.id, [OWNER.id], SEED.with_name("merch.md"))
    repository = Repository(path)
    provider = MockPaymentProvider()
    session = RecordingSession()
    dispatcher = build_dispatcher(repository, IntentExtractor(MockIntentProvider()), provider)

    async with Bot("123456:fixture", session=session) as bot:
        async def feed(update):
            start = len(session.calls)
            await dispatcher.feed_update(bot, update)
            return session.calls[start:]

        yield repository, provider, feed


def posted(calls):
    return next(call for call in reversed(calls) if isinstance(call, SendMessage))


def button(call, label=None):
    rows = call.reply_markup.inline_keyboard
    if label is None:
        return rows[0][0].callback_data
    return next(button.callback_data for row in rows for button in row if label in button.text)


@pytest.mark.asyncio
async def test_group_order_to_mock_payment_and_paid_status(telegram):
    repository, _, feed = telegram
    order_service = OrderService(repository)
    ctx = await repository.resolve_telegram_context(ALICE.id, GROUP)

    add = message(1, ALICE, GROUP, "добавь 2 Латте")
    summary = posted(await feed(add))
    assert "Латте × 2" in summary.text and "501,00 RUB" in summary.text
    assert await feed(add) == []
    draft = await order_service.get_active(ctx)
    assert draft.total.amount_minor == 50100 and draft.version == 2

    review_button = button(posted(await feed(message(2, OWNER, GROUP, "/order"))))
    denied = await feed(callback(3, ALICE, GROUP, review_button))
    assert [call.show_alert for call in denied if isinstance(call, AnswerCallbackQuery)] == [True]
    assert (await order_service.get_active(ctx)).status == OrderStatus.COLLECTING
    wrong_chat = await feed(callback(4, OWNER, OTHER_GROUP, review_button))
    assert any(call.show_alert for call in wrong_chat if isinstance(call, AnswerCallbackQuery))
    assert (await order_service.get_active(ctx)).status == OrderStatus.COLLECTING

    confirmation_button = button(posted(await feed(callback(5, OWNER, GROUP, review_button))))
    await feed(message(6, ALICE, GROUP, "измени Латте на 3"))
    stale = await feed(callback(7, OWNER, GROUP, confirmation_button))
    assert any(call.show_alert for call in stale if isinstance(call, AnswerCallbackQuery))
    review_button = button(posted(await feed(message(8, OWNER, GROUP, "/order"))))
    confirmation_button = button(posted(await feed(callback(9, OWNER, GROUP, review_button))))
    preview = posted(await feed(callback(10, OWNER, GROUP, confirmation_button)))
    assert "Проверьте распределение" in preview.text
    approved = posted(await feed(callback(100, OWNER, GROUP, button(preview, "Подтвердить заказ"))))
    assert "Подтверждён" in approved.text and "751,50 RUB" in approved.text

    group_reply = posted(await feed(message(11, ALICE, GROUP, "/pay")))
    assert "личном" in group_reply.text and "payments.invalid" not in group_reply.text
    invoice = await feed(message(12, ALICE, ALICE.id, "/pay"))
    private_reply = posted(invoice)
    payment_button = button(private_reply)
    assert "Тестовый счёт" in private_reply.text and "Латте × 3" in private_reply.text
    assert button(private_reply, "Симулировать оплату") == payment_button
    assert [call.chat_id for call in invoice if isinstance(call, SendMessage)] == [ALICE.id]

    other = await feed(callback(13, OTHER, OTHER.id, payment_button))
    assert any(call.show_alert for call in other if isinstance(call, AnswerCallbackQuery))
    owner = await feed(callback(14, OWNER, OWNER.id, payment_button))
    assert any(call.show_alert for call in owner if isinstance(call, AnswerCallbackQuery))
    wrong_scope = await feed(callback(15, ALICE, GROUP, payment_button))
    assert any(call.show_alert for call in wrong_scope if isinstance(call, AnswerCallbackQuery))
    assert "Счёт выставлен" in posted(await feed(message(16, ALICE, ALICE.id, "/my"))).text

    fresh_session = RecordingSession()
    restarted = build_dispatcher(repository, IntentExtractor(MockIntentProvider()), MockPaymentProvider())
    async with Bot("123456:fixture", session=fresh_session) as bot:
        await restarted.feed_update(bot, callback(17, ALICE, ALICE.id, payment_button))
    paid = posted(fresh_session.calls)
    assert "Оплачено" in paid.text and "payments.invalid" not in paid.text
    status = posted(await feed(message(18, OWNER, GROUP, "/status")))
    assert "Оплачен" in status.text and "payments.invalid" not in status.text
    assert (await order_service.get_current_or_latest(ctx)).status == OrderStatus.PAID
    payment_id = UUID(hex=payment_button.split(":")[1])
    allocation, = await order_service.allocations(ctx, draft.id)
    instructions = posted(await feed(message(19, ALICE, ALICE.id, f"/refund {GROUP} {payment_id}")))
    assert str(allocation.id) in instructions.text
    requested = posted(await feed(message(
        20, ALICE, ALICE.id, f"/refund {GROUP} {payment_id} {allocation.id}:100 | Часть заказа",
    )))
    refund_id = requested.text.split("ID: ", 1)[1].splitlines()[0]
    denied_refund = posted(await feed(message(21, ALICE, GROUP, f"/approve_refund {refund_id}")))
    assert "нет прав" in denied_refund.text
    approval = button(posted(await feed(message(22, OWNER, GROUP, f"/approve_refund {refund_id}"))))
    refund_session = RecordingSession()
    refund_dispatcher = build_dispatcher(repository, IntentExtractor(MockIntentProvider()), MockPaymentProvider())
    async with Bot("123456:fixture", session=refund_session) as bot:
        await refund_dispatcher.feed_update(bot, callback(23, OWNER, GROUP, approval))
    done = posted(refund_session.calls)
    assert "выполнен" in done.text and "1,00 RUB" in done.text
    assert "Частичный возврат" in posted(await feed(message(24, ALICE, ALICE.id, "/my"))).text


@pytest.mark.asyncio
async def test_duplicate_updates_and_private_group_selection(telegram):
    repository, _, feed = telegram
    cmd = message(21, ALICE, GROUP, "добавь 1 Латте")
    await asyncio.gather(feed(cmd), feed(cmd))
    ctx = await repository.resolve_telegram_context(ALICE.id, GROUP)
    received = await OrderService(repository).get_active(ctx)
    assert received.version == 2 and received.total.amount_minor == 25050

    outsider = await feed(message(22, OTHER, GROUP, "добавь 1 Латте"))
    assert not outsider
    chooser = posted(await feed(message(23, OWNER, OWNER.id, "/my")))
    assert "Выберите группу по названию" in chooser.text
    assert button(chooser, "Кофейня") and button(chooser, "Мерч")
    selected = posted(await feed(message(24, OWNER, OWNER.id, f"/my {GROUP}")))
    assert "у вас нет позиций" in selected.text
    unknown = posted(await feed(message(25, ALICE, ALICE.id, f"/my {OTHER_GROUP}")))
    assert "не найдены" in unknown.text


@pytest.mark.asyncio
async def test_member_selects_one_of_two_identical_lines_by_id(telegram):
    repository, _, feed = telegram
    await feed(message(61, ALICE, GROUP, "добавь 1 Латте"))
    await feed(message(62, ALICE, GROUP, "добавь 2 Латте"))
    await feed(message(63, OWNER, GROUP, "добавь 5 Латте"))
    ctx = await repository.resolve_telegram_context(ALICE.id, GROUP)
    orders = OrderService(repository)
    order = await orders.get_active(ctx)
    line_ids = {line.quantity: line.id for line in order.items}

    clarification = posted(await feed(message(64, ALICE, GROUP, "измени Латте на 3")))
    assert "Моя корзина" in clarification.text and button(clarification, "Моя корзина")
    listing = posted(await feed(message(65, ALICE, GROUP, "/items")))
    assert f"#{line_ids[1]}" in listing.text
    assert f"#{line_ids[2]}" in listing.text
    assert f"#{line_ids[5]}" not in listing.text

    await feed(message(66, ALICE, GROUP, f"убери #{line_ids[5]}"))
    await feed(message(67, ALICE, GROUP, f"измени #{line_ids[2]} на 3"))
    await feed(message(68, ALICE, GROUP, f"убери #{line_ids[1]}"))
    edited = await orders.get_active(ctx)
    assert {line.id: line.quantity for line in edited.items} == {line_ids[2]: 3, line_ids[5]: 5}


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["Подтвердить возврат", "Отклонить"])
async def test_button_flow_from_group_setup_to_refund(tmp_path, decision):
    repository = Repository(tmp_path / "buttons.sqlite3")
    await repository.initialize()
    session = RecordingSession()
    session.members.update({(GROUP, OWNER.id): "owner", (GROUP, ALICE.id): "member"})
    session.files.update({"invalid": b"sku,name,price,currency\nX,Tea,-1,RUB\n", "lunch": SEED.read_bytes()})
    provider = MockPaymentProvider()
    dispatcher = build_dispatcher(repository, IntentExtractor(MockIntentProvider()), provider)
    ids = count(200)
    await seed_demo(tmp_path / "buttons.sqlite3", OTHER_GROUP, OTHER.id, [OWNER.id], SEED.with_name("merch.md"))

    async with Bot("123456:fixture", session=session) as bot:
        async def feed(update):
            start = len(session.calls)
            await dispatcher.feed_update(bot, update)
            return session.calls[start:]

        async def say(user, text, destination=GROUP):
            return posted(await feed(message(next(ids), user, destination, text)))

        async def click(user, reply, label=None, destination=GROUP):
            return await feed(callback(next(ids), user, destination, button(reply, label)))

        async def press(user, reply, label=None, destination=GROUP):
            return posted(await click(user, reply, label, destination))

        async def upload(file_id):
            update_id = next(ids)
            return posted(await feed(Update(update_id=update_id, message=Message(
                message_id=update_id, date=datetime.now(timezone.utc), from_user=OWNER, chat=chat(GROUP),
                document=Document(file_id=file_id, file_unique_id=file_id, file_name=f"{file_id}.csv"),
            ))))

        assert "Шаг 1" in (await say(OWNER, "/setup")).text
        currency = await say(OWNER, "Кофейня")
        assert "Шаг 2" in currency.text
        assert "Шаг 1" in (await press(OWNER, currency, "Назад")).text
        expired = await click(OWNER, currency, "RUB")
        assert any(call.show_alert and "устарела" in call.text for call in expired if isinstance(call, AnswerCallbackQuery))
        currency = await say(OWNER, "Кофейня")
        assert "Шаг 3" in (await press(OWNER, currency, "RUB")).text
        bad = await upload("invalid")
        assert "Строка 2" in bad.text and button(bad, "Загрузить другой файл")
        await press(OWNER, bad, "Загрузить другой файл")
        preview = await upload("lunch")
        assert "Шаг 4" in preview.text and "Латте" in preview.text
        mode = await press(OWNER, preview, "ЮKassa MCP")
        assert "настроить подключение" in mode.text
        setup_review = await press(OWNER, mode, "Тестовый режим")
        assert "Кофейня" in (await press(OWNER, setup_review, "Сохранить")).text
        await say(ALICE, "/join")

        await say(ALICE, "добавь 1 Латте")
        summary = await say(ALICE, "добавь 2 Латте")
        assert "Ваша доля: 751,50 RUB" in summary.text
        cart = await press(ALICE, summary, "Моя корзина")
        row = await press(ALICE, cart, "× 2")
        denied = await click(OWNER, row, "+1")
        assert any(call.show_alert for call in denied if isinstance(call, AnswerCallbackQuery))
        edited = await press(ALICE, row, "+1")
        assert "1002,00 RUB" in edited.text
        repeated = await click(ALICE, row, "+1")
        assert any(call.show_alert for call in repeated if isinstance(call, AnswerCallbackQuery))
        added = await say(ALICE, "добавь 4 Латте")
        cart = await press(ALICE, added, "Моя корзина")
        extra = await press(ALICE, cart, "× 4")
        assert "1002,00 RUB" in (await press(ALICE, extra, "Удалить позицию")).text

        await say(OWNER, "добавь 1 Латте")
        review = await say(OWNER, "/order")
        allocation_menu = await press(OWNER, review, "Отправить на подтверждение")
        reopened = await press(OWNER, allocation_menu, "Изменить заказ")
        assert "снова открыт" in reopened.text
        allocation_menu = await press(OWNER, await say(OWNER, "/order"), "Отправить на подтверждение")
        denied = await click(ALICE, allocation_menu, "Назначить плательщика")
        assert any(call.show_alert for call in denied if isinstance(call, AnswerCallbackQuery))
        beneficiaries = await press(OWNER, allocation_menu, "Назначить плательщика")
        payers = await press(OWNER, beneficiaries, "Alice")
        assignments = await press(OWNER, payers, "Owner")
        assert "Owner за Alice" in assignments.text
        await press(OWNER, assignments, "Подтвердить заказ")
        manager_status = await say(OWNER, "/status")
        assert "Ожидает оплаты" in manager_status.text and "Alice" in manager_status.text
        assert "Alice" not in (await say(ALICE, "/status")).text

        menu = await say(OWNER, "/start", OWNER.id)
        chooser = await press(OWNER, menu, "Оплатить", OWNER.id)
        assert button(chooser, "Мерч")
        empty = await press(OWNER, chooser, "Мерч", OWNER.id)
        assert "после подтверждения" in empty.text
        invoice = await press(OWNER, chooser, "Кофейня", OWNER.id)
        assert invoice.chat_id == OWNER.id and "1252,50 RUB" in invoice.text
        assert "Кофейня" in invoice.text and "ID:" not in invoice.text
        reopened_invoice = await press(OWNER, chooser, "Кофейня", OWNER.id)
        assert button(reopened_invoice, "Симулировать") == button(invoice, "Симулировать")
        latest = await press(OWNER, invoice, "Обновить статус", OWNER.id)
        assert "Ожидает оплаты" in latest.text
        paid = await press(OWNER, invoice, "Симулировать", OWNER.id)
        assert "Оплачено" in paid.text

        shares = await press(OWNER, paid, "Запросить возврат", OWNER.id)
        await press(OWNER, shares, "Alice", OWNER.id)
        assert "положительную сумму" in (await say(OWNER, "9999", OWNER.id)).text
        assert "причину" in (await say(OWNER, "1,50", OWNER.id)).text
        reason = "Отмена части заказа"
        request = await say(OWNER, reason, OWNER.id)
        outgoing = await click(OWNER, request, "Отправить менеджеру", OWNER.id)
        notification = next(call for call in outgoing if isinstance(call, SendMessage) and call.chat_id == GROUP)
        assert reason not in notification.text
        repeat = await click(OWNER, request, "Отправить менеджеру", OWNER.id)
        assert not any(isinstance(call, SendMessage) and call.chat_id == GROUP for call in repeat)

        denied = await click(ALICE, notification, "Открыть запрос")
        assert any(call.show_alert for call in denied if isinstance(call, AnswerCallbackQuery))
        manager_notice = await press(OWNER, notification, "Открыть запрос")
        assert manager_notice.chat_id == OWNER.id and reason in manager_notice.text
        queue = await say(OWNER, "/refunds")
        details = await press(OWNER, queue, "Запрос 1")
        assert details.chat_id == OWNER.id and reason in details.text and "1,50 RUB" in details.text
        denied = await click(ALICE, details, decision, ALICE.id)
        assert any(call.show_alert for call in denied if isinstance(call, AnswerCallbackQuery))
        done = await press(OWNER, details, decision, OWNER.id)
        expected = "Выполнен" if decision.startswith("Подтвердить") else "Отклонён"
        assert expected in done.text
        assert expected in (await press(OWNER, details, decision, OWNER.id)).text
        async with repository.administrative_transaction(write=False) as connection:
            assert (await connection.execute_fetchall("SELECT count(*) FROM payments"))[0][0] == 1
            assert (await connection.execute_fetchall("SELECT count(*) FROM refunds"))[0][0] == 1


@pytest.mark.asyncio
async def test_payment_card_reconciles_original_attempt_and_opens_provider_url(tmp_path):
    class LostResponseProvider(MockPaymentProvider):
        mode = "mcp"
        connection_ref = "test"
        creations = 0

        async def create_payment(self, request, *, idempotency_key):
            self.creations += 1
            await super().create_payment(request, idempotency_key=idempotency_key)
            raise OutcomeUnknown("The simulated provider response is lost.")

        async def reconcile(self, operation, *, idempotency_key):
            result = await super().reconcile(operation, idempotency_key=idempotency_key)
            return Found(replace(result.result, confirmation_url="https://yookassa.ru/test-checkout"))

    path = tmp_path / "lost-response.sqlite3"
    await seed_demo(path, GROUP, OWNER.id, [], SEED)
    repository = Repository(path)
    ctx = await repository.resolve_telegram_context(OWNER.id, GROUP)
    async with repository.administrative_transaction() as connection:
        await connection.execute(
            "INSERT INTO business_payment_configs VALUES (?, 'mcp', 'test')", (str(ctx.business_id),),
        )
    mock, mcp = MockPaymentProvider(), LostResponseProvider()
    session = RecordingSession()
    dispatcher = build_dispatcher(
        repository, IntentExtractor(MockIntentProvider()), mock, connections=PaymentConnections(mock, {"test": mcp}),
    )
    async with Bot("123456:fixture", session=session) as bot:
        await dispatcher.feed_update(bot, message(1, OWNER, GROUP, "добавь 1 Латте"))
        await dispatcher.feed_update(bot, message(2, OWNER, GROUP, "/order"))
        for update_id in (3, 4, 5):
            await dispatcher.feed_update(bot, callback(update_id, OWNER, GROUP, button(posted(session.calls))))
        await dispatcher.feed_update(bot, message(6, OWNER, OWNER.id, "/pay"))
        unknown = posted(session.calls)
        assert "ожидает сверки" in unknown.text
        await dispatcher.feed_update(bot, callback(7, OWNER, OWNER.id, button(unknown, "Обновить статус")))
        resolved = posted(session.calls)
        link = resolved.reply_markup.inline_keyboard[0][0]
        assert link.text == "Оплатить" and link.url == "https://yookassa.ru/test-checkout"
        assert "https://" not in resolved.text and mcp.creations == 1


@pytest.mark.asyncio
async def test_demo_seed_preserves_existing_binding_and_members(tmp_path):
    path = tmp_path / "demo.sqlite3"
    await seed_demo(path, GROUP, OWNER.id, [], SEED)
    await seed_demo(path, GROUP, OWNER.id, [ALICE.id], SEED)
    repository = Repository(path)
    assert (await repository.resolve_telegram_context(ALICE.id, GROUP)).actor_id == ALICE.id
    with pytest.raises(Conflict):
        await seed_demo(path, GROUP, OTHER.id, [], SEED)


@pytest.mark.asyncio
async def test_two_business_mock_demo_through_corrections_and_refund(telegram):
    repository, provider, feed = telegram
    orders = OrderService(repository)
    payments = PaymentService(repository, provider)
    reminders = ReminderService(repository, payments)
    cafe = await repository.resolve_telegram_context(OWNER.id, GROUP)
    shop = await repository.resolve_telegram_context(OTHER.id, OTHER_GROUP)
    update_ids = count(1)

    async def say(user, chat_id, text):
        return posted(await feed(message(next(update_ids), user, chat_id, text)))

    async def press(user, chat_id, reply):
        return posted(await feed(callback(next(update_ids), user, chat_id, button(reply))))

    await say(ALICE, GROUP, "добавь 1 Латте")
    assert "501,00 RUB" in (await say(ALICE, GROUP, "измени Латте на 2")).text
    await say(OWNER, GROUP, "добавь 1 Латте")
    await press(OWNER, GROUP, await say(OWNER, GROUP, "/order"))
    cafe_draft = await orders.get_active(cafe)
    assert str(ALICE.id) in (await say(ALICE, ALICE.id, "/id")).text
    preview = await say(OWNER, GROUP, "/confirm")
    assert f"/confirm {cafe_draft.id} {cafe_draft.version}" in preview.text
    confirmation = f"/confirm {cafe_draft.id} {cafe_draft.version} {ALICE.id}:{OWNER.id}"
    assert "нет прав" in (await say(ALICE, GROUP, confirmation)).text
    assert "не найдены" in (await say(OTHER, OTHER_GROUP, confirmation)).text
    assert "Проверьте параметры" in (await say(OWNER, GROUP, f"{confirmation} {ALICE.id}:{OTHER.id}")).text
    stale = f"/confirm {cafe_draft.id} {cafe_draft.version - 1} {ALICE.id}:{OWNER.id}"
    assert "Данные изменились" in (await say(OWNER, GROUP, stale)).text
    assert "Подтверждён" in (await say(OWNER, GROUP, confirmation)).text
    cafe_order = await orders.get_active(cafe)
    cafe_shares = {share.beneficiary_id: share for share in await orders.allocations(cafe, cafe_order.id)}
    assert cafe_shares[ALICE.id].payer_id == OWNER.id
    assert "нет назначенных долей" in (await say(ALICE, ALICE.id, f"/pay {GROUP}")).text
    cafe_invoice = await say(OWNER, OWNER.id, f"/pay {GROUP}")
    assert "Тестовый счёт на 751,50 RUB" in cafe_invoice.text
    cafe_payment_id = UUID(hex=button(cafe_invoice).split(":")[1])
    assert "Оплачено" in (await press(OWNER, OWNER.id, cafe_invoice)).text

    assert "Кружка × 1" in (await say(OTHER, OTHER_GROUP, "добавь 1 Кружка")).text
    shop_review = await press(OTHER, OTHER_GROUP, await say(OTHER, OTHER_GROUP, "/order"))
    await press(OTHER, OTHER_GROUP, await press(OTHER, OTHER_GROUP, shop_review))
    shop_order = await orders.get_active(shop)
    shop_invoice = await say(OTHER, OTHER.id, f"/pay {OTHER_GROUP}")
    assert "Тестовый счёт на 590,00 RUB" in shop_invoice.text and "Ожидает оплаты" in shop_invoice.text
    shop_payment_id = UUID(hex=button(shop_invoice).split(":")[1])
    with pytest.raises(NotFound):
        await payments.get_payment(shop, cafe_payment_id)

    await say(OWNER, GROUP, "/remind on")
    await say(OTHER, OTHER_GROUP, "/remind on")
    sent = []

    async def record_reminder(user_id, text):
        sent.append((user_id, text))

    now = datetime.now(timezone.utc)
    assert await reminders.run_once(record_reminder, now=now) == 0
    assert await reminders.run_once(record_reminder, now=now + timedelta(hours=1)) == 1
    assert sent == [(OTHER.id, f"Напоминание о счёте из группы {OTHER_GROUP}. Откройте /pay {OTHER_GROUP}.")]
    assert (await payments.get_payment(shop, shop_payment_id)).status == PaymentStatus.PENDING

    assert "Счёт отменён" in (await say(OTHER, OTHER_GROUP, f"/void_invoice {shop_payment_id}")).text
    await say(OTHER, OTHER_GROUP, f"/close_order {shop_order.id}")
    await say(OTHER, OTHER_GROUP, f"/revise_order {shop_order.id}")
    assert "1180,00 RUB" in (await say(OTHER, OTHER_GROUP, "измени Кружка на 2")).text
    revised = await orders.get_active(shop)
    assert revised.id != shop_order.id
    assert (await orders.get(shop, shop_order.id)).total == Money(59000, "RUB")
    assert (await payments.get_payment(shop, shop_payment_id)).status == PaymentStatus.CANCELED
    assert await reminders.run_once(record_reminder, now=now + timedelta(hours=2)) == 0

    request = await say(
        OWNER, OWNER.id, f"/refund {GROUP} {cafe_payment_id} {cafe_shares[ALICE.id].id}:100 | Часть заказа",
    )
    refund_id = request.text.split("ID: ", 1)[1].splitlines()[0]
    approval = await say(OWNER, GROUP, f"/approve_refund {refund_id}")
    assert "Возврат 1,00 RUB: выполнен" in (await press(OWNER, GROUP, approval)).text
    assert "Частичный возврат" in (await say(ALICE, ALICE.id, f"/my {GROUP}")).text
    assert (await payments.get_payment(cafe, cafe_payment_id)).status == PaymentStatus.PARTIALLY_REFUNDED


@pytest.mark.asyncio
async def test_setup_two_businesses_isolates_catalogs_and_checks_administration(tmp_path):
    path = tmp_path / "wizard.sqlite3"
    repository = Repository(path)
    await repository.initialize()
    session = RecordingSession()
    session.members.update({
        (GROUP, OWNER.id): "owner",
        (GROUP, ALICE.id): "member",
        (GROUP, OTHER.id): "owner",
        (OTHER_GROUP, OTHER.id): "owner",
    })
    session.files.update({
        "lunch": SEED.read_bytes(),
        "merch": SEED.with_name("merch.md").read_bytes(),
        "invalid": b"sku,name,price,currency\nX,Tea,-1,RUB\n",
    })
    dispatcher = build_dispatcher(
        repository, IntentExtractor(MockIntentProvider()), MockPaymentProvider(),
        mcp_connection_refs={OTHER_GROUP: "demo_mcp"},
    )
    order_service = OrderService(repository)

    async with Bot("123456:fixture", session=session) as bot:
        async def feed(update):
            start = len(session.calls)
            await dispatcher.feed_update(bot, update)
            return session.calls[start:]

        async def upload(update_id, user, group, file_id, name):
            return await feed(Update(
                update_id=update_id,
                message=Message(
                    message_id=update_id, date=datetime.now(timezone.utc), from_user=user,
                    chat=chat(group), document=Document(
                        file_id=file_id, file_unique_id=file_id, file_name=name, file_size=len(session.files[file_id]),
                    ),
                ),
            ))

        denied = await feed(message(101, ALICE, GROUP, "/setup Чужой | RUB | mock"))
        assert "нет прав" in posted(denied).text
        await feed(message(102, OWNER, GROUP, "/setup Кофейня | RUB | mock"))
        assert "Исправьте прайс" in posted(await upload(103, OWNER, GROUP, "invalid", "invalid.csv")).text
        first = button(posted(await upload(104, OWNER, GROUP, "lunch", "lunch.csv")))
        fresh = button(posted(await upload(105, OWNER, GROUP, "lunch", "lunch.csv")))
        for update in (
            callback(106, OWNER, GROUP, first),
            callback(107, OTHER, GROUP, fresh),
            callback(108, OTHER, OTHER_GROUP, fresh),
        ):
            assert any(call.show_alert for call in await feed(update) if isinstance(call, AnswerCallbackQuery))
        with pytest.raises(NotFound):
            await repository.resolve_telegram_context(OWNER.id, GROUP)

        session.members[(GROUP, OWNER.id)] = "member"
        revoked = await feed(callback(109, OWNER, GROUP, fresh))
        assert any(call.show_alert for call in revoked if isinstance(call, AnswerCallbackQuery))
        session.members[(GROUP, OWNER.id)] = "owner"
        assert "Кофейня" in posted(await feed(callback(110, OWNER, GROUP, fresh))).text
        takeover = await feed(message(111, OTHER, GROUP, "/setup Новый владелец | RUB | mock"))
        assert "нет прав" in posted(takeover).text

        out_of_group = await feed(message(112, ALICE, OTHER_GROUP, "/join"))
        assert "нет прав" in posted(out_of_group).text
        assert "Участие" in posted(await feed(message(113, ALICE, GROUP, "/join"))).text
        await feed(message(114, OTHER, OTHER_GROUP, "/setup Мерч | RUB | mcp"))
        second = button(posted(await upload(115, OTHER, OTHER_GROUP, "merch", "merch.md")))
        saved = posted(await feed(callback(116, OTHER, OTHER_GROUP, second)))
        assert "MCP сохранена" in saved.text and "demo_mcp" not in saved.text

        first_ctx = await repository.resolve_telegram_context(ALICE.id, GROUP)
        other_ctx = await repository.resolve_telegram_context(OTHER.id, OTHER_GROUP)
        assert first_ctx.business_id != other_ctx.business_id
        for n, user, group, name in ((117, ALICE, GROUP, "Кружка"), (118, OTHER, OTHER_GROUP, "Латте")):
            clarification = posted(await feed(message(n, user, group, f"добавь 1 {name}")))
            assert "название или SKU" in clarification.text
        assert await order_service.get_active(first_ctx) is None
        assert await order_service.get_active(other_ctx) is None

        await feed(message(119, ALICE, GROUP, "добавь 1 Латте"))
        await feed(message(120, OTHER, OTHER_GROUP, "добавь 1 Кружка"))
        first_order = await order_service.get_active(first_ctx)
        second_order = await order_service.get_active(other_ctx)
        assert first_order.total.amount_minor == 25050
        assert second_order.total.amount_minor == 59000
        assert first_order.id != second_order.id

        review = button(posted(await feed(message(121, OTHER, OTHER_GROUP, "/order"))))
        confirm = button(posted(await feed(callback(122, OTHER, OTHER_GROUP, review))))
        preview = posted(await feed(callback(123, OTHER, OTHER_GROUP, confirm)))
        await feed(callback(125, OTHER, OTHER_GROUP, button(preview, "Подтвердить заказ")))
        payment = posted(await feed(message(124, OTHER, OTHER.id, "/pay")))
        assert "недоступно" in payment.text and "payments.invalid" not in payment.text

        async with aiosqlite.connect(path) as connection:
            assert await connection.execute_fetchall(
                "SELECT payment_mode, connection_ref FROM business_payment_configs WHERE business_id = ?",
                (str(other_ctx.business_id),),
            ) == [("mcp", "demo_mcp")]
            assert await connection.execute_fetchall("SELECT count(*) FROM payments") == [(0,)]
