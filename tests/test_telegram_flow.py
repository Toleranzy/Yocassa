import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.enums import ChatType
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.ai.agent import IntentExtractor
from app.ai.mock import MockIntentProvider
from app.bot.demo import seed_demo
from app.bot.dispatcher import build_dispatcher
from app.contracts import Conflict
from app.db.models import OrderStatus
from app.db.repository import Repository
from app.orders.service import OrderService
from app.payments.mock import MockPaymentProvider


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

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SendMessage):
            return Message(
                message_id=len(self.calls), date=datetime.now(timezone.utc),
                chat=chat(method.chat_id), text=method.text,
            )
        raise AssertionError(f"Unexpected Telegram call: {type(method).__name__}")

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected Telegram download.")
        yield b""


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
    await seed_demo(path, OTHER_GROUP, OTHER.id, [OWNER.id], SEED)
    repository = Repository(path)
    provider = MockPaymentProvider()
    session = RecordingSession()
    dispatcher = build_dispatcher(repository, IntentExtractor(MockIntentProvider()), provider)

    async with Bot("123456:fixture", session=session) as bot:
        async def feed(update):
            start = len(session.calls)
            await dispatcher.feed_update(bot, update)
            return session.calls[start:]

        yield repository, feed


def posted(calls):
    return next(call for call in reversed(calls) if isinstance(call, SendMessage))


def button(call):
    return call.reply_markup.inline_keyboard[0][0].callback_data


@pytest.mark.asyncio
async def test_group_order_to_mock_payment_and_paid_status(telegram):
    repository, feed = telegram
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
    approved = posted(await feed(callback(10, OWNER, GROUP, confirmation_button)))
    assert "Подтверждён" in approved.text and "751,50 RUB" in approved.text

    group_reply = posted(await feed(message(11, ALICE, GROUP, "/pay")))
    assert "личном" in group_reply.text and "payments.invalid" not in group_reply.text
    invoice = await feed(message(12, ALICE, ALICE.id, "/pay"))
    private_reply = posted(invoice)
    payment_button = button(private_reply)
    assert "Тестовый счёт" in private_reply.text and "payments.invalid/mock/" in private_reply.text
    assert [call.chat_id for call in invoice if isinstance(call, SendMessage)] == [ALICE.id]

    other = await feed(callback(13, OTHER, OTHER.id, payment_button))
    assert any(call.show_alert for call in other if isinstance(call, AnswerCallbackQuery))
    owner = await feed(callback(14, OWNER, OWNER.id, payment_button))
    assert any(call.show_alert for call in owner if isinstance(call, AnswerCallbackQuery))
    wrong_scope = await feed(callback(15, ALICE, GROUP, payment_button))
    assert any(call.show_alert for call in wrong_scope if isinstance(call, AnswerCallbackQuery))
    assert "Счёт выставлен" in posted(await feed(message(16, ALICE, ALICE.id, "/my"))).text

    paid = posted(await feed(callback(17, ALICE, ALICE.id, payment_button)))
    assert "Оплачено" in paid.text and "payments.invalid" not in paid.text
    status = posted(await feed(message(18, OWNER, GROUP, "/status")))
    assert "Оплачен" in status.text and "payments.invalid" not in status.text
    assert (await order_service.get_current_or_latest(ctx)).status == OrderStatus.PAID


@pytest.mark.asyncio
async def test_duplicate_updates_and_private_group_selection(telegram):
    repository, feed = telegram
    cmd = message(21, ALICE, GROUP, "добавь 1 Латте")
    await asyncio.gather(feed(cmd), feed(cmd))
    ctx = await repository.resolve_telegram_context(ALICE.id, GROUP)
    received = await OrderService(repository).get_active(ctx)
    assert received.version == 2 and received.total.amount_minor == 25050

    outsider = await feed(message(22, OTHER, GROUP, "добавь 1 Латте"))
    assert not outsider
    chooser = posted(await feed(message(23, OWNER, OWNER.id, "/my")))
    assert "ID группы" in chooser.text
    selected = posted(await feed(message(24, OWNER, OWNER.id, f"/my {GROUP}")))
    assert "у вас нет позиций" in selected.text
    unknown = posted(await feed(message(25, ALICE, ALICE.id, f"/my {OTHER_GROUP}")))
    assert "не найдены" in unknown.text


@pytest.mark.asyncio
async def test_demo_seed_preserves_existing_binding_and_members(tmp_path):
    path = tmp_path / "demo.sqlite3"
    await seed_demo(path, GROUP, OWNER.id, [], SEED)
    await seed_demo(path, GROUP, OWNER.id, [ALICE.id], SEED)
    repository = Repository(path)
    assert (await repository.resolve_telegram_context(ALICE.id, GROUP)).actor_id == ALICE.id
    with pytest.raises(Conflict):
        await seed_demo(path, GROUP, OTHER.id, [], SEED)
