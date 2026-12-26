import asyncio
import sqlite3
import unittest
from contextlib import closing
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from hackerspace_agent.budget_loop import (
    BudgetLoop,
    Call,
    ChatMessage,
    Json,
    Outcome,
    Reply,
    Unsupported,
)
from hackerspace_agent.infrastructure.bootstrap import build_application
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_group import GROUP_TOOLS
from hackerspace_agent.infrastructure.budget_runtime import build_budget_components
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget, _typing
from hackerspace_agent.infrastructure.config import load_budget_config
from hackerspace_agent.infrastructure.contribution_posts import ContributionPosts
from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournalReader, payment_row_note
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles, BudgetTurn, ReceiptEvidence
from hackerspace_backend.application.budget_journal import (
    JournalSnapshot,
    JournalTransaction,
    JournalView,
)
from hackerspace_backend.domain.budget_payment import AllocationLine, Purpose, ReceiptStatus
from PIL import Image
from telegram import Bot, Message, MessageOriginUser, Update, User
from telegram.constants import ChatAction
from telegram.error import TelegramError

from .test_budget_loop import ScriptedModel


class TestIds:
    def new_id(self) -> str:
        return uuid4().hex


class TestReceiptReader:
    async def extract(self, content: bytes, media_type: str) -> dict[str, Json]:
        return {}


def private_update(
    message_id: int, text: str, *, reply_to: int | None = None, actor: int = 201
) -> MagicMock:
    update = MagicMock(spec=Update)
    message = update.message
    message.chat.type = "private"
    message.chat_id = actor
    message.message_id = message_id
    message.date = datetime(2026, 12, 2, tzinfo=UTC)
    message.from_user.id = actor
    message.from_user.username = f"test{actor}"
    message.from_user.full_name = "Test actor"
    message.from_user.is_bot = False
    message.text = text
    message.caption = None
    message.photo = ()
    message.document = None
    if reply_to is None:
        message.reply_to_message = None
    else:
        message.reply_to_message.message_id = reply_to
    message.reply_text = AsyncMock()
    message.reply_text.return_value.chat_id = actor
    message.reply_text.return_value.message_id = message_id + 100
    return update


class BudgetTelegramTest(unittest.IsolatedAsyncioTestCase):
    async def test_typing_pulses_during_work_and_stops_on_exit(self) -> None:
        bot = AsyncMock(spec=Bot)
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def send_action(chat_id: int, action: ChatAction) -> bool:
            started.set()
            try:
                await asyncio.Future[None]()
            finally:
                stopped.set()
            return True

        bot.send_chat_action.side_effect = send_action
        async with _typing(bot, 201):
            await asyncio.wait_for(started.wait(), timeout=1)
            self.assertFalse(stopped.is_set())
        self.assertTrue(stopped.is_set())
        bot.send_chat_action.assert_awaited_once_with(201, ChatAction.TYPING)

    async def test_direct_receipt_from_telegram_is_not_routed_via_intermediary(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            provisional = budget.record_intermediary(
                BudgetTurn(201, "telegram:201:2", True),
                intermediary_id=202,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.return_value = {
                "amount": "50000",
                "currency": "KZT",
                "date": "2026-12-02",
                "recipient": "space",
            }
            model = ScriptedModel(
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "wrong-route",
                ),
                Call("record_claim", {}, "direct"),
                Reply("Поступление заявлено."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            receipt_bytes = image.getvalue()
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(receipt_bytes)
            bot.send_message.return_value.message_id = 301
            bot.send_photo.return_value.message_id = 301
            update = private_update(2, "Перевёл спейсу")
            update.message.photo = (MagicMock(file_id="receipt-photo"),)
            await runtime.handle(update, bot)

            reader.extract.assert_awaited_once_with(receipt_bytes, "image/jpeg")
            self.assertEqual(
                "direct_space_receipt", model.received_exchanges[1][-1].result.data["reason"]
            )
            (case,) = store.snapshot()
            self.assertEqual(50_000, case.payment.plan_amount)
            self.assertEqual(case.payment.id, store.payment_for_message("telegram:201:2"))
            with self.assertRaises(KeyError):
                store.get_intermediary(provisional.id)
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(
                    [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
                )

    async def test_reuploaded_direct_receipt_without_ocr_still_cannot_be_routed(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {"amount": "50000", "currency": "KZT", "date": "2026-12-02", "recipient": "space"},
                {"status": "unavailable"},
            ]
            model = ScriptedModel(
                Call("record_claim", {}, "direct"),
                Reply("Поступление заявлено."),
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "wrong-route",
                ),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            receipt_bytes = image.getvalue()
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(receipt_bytes)
            bot.send_photo.return_value.message_id = 301
            for message_id in (2, 3):
                update = private_update(message_id, "")
                update.message.photo = (MagicMock(file_id=f"receipt-{message_id}"),)
                await runtime.handle(update, bot)
            self.assertEqual(
                [(receipt_bytes, "image/jpeg")] * 2,
                [call.args for call in reader.extract.await_args_list],
            )
            self.assertEqual("unknown", model.contexts[2]["receipt_destination"])
            result = model.received_exchanges[3][-1].result
            self.assertEqual(Outcome.CLARIFY, result.outcome)
            self.assertEqual("direct_space_receipt", result.data["reason"])
            (case,) = store.snapshot()
            self.assertEqual(50_000, case.payment.plan_amount)
            self.assertIsNone(store.payment_for_message("telegram:201:3"))
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(
                    [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
                )

    async def test_recognized_reupload_replaces_the_previous_telegram_route(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {"status": "unavailable"},
                {"amount": "50000", "currency": "KZT", "date": "2026-12-02", "recipient": "space"},
            ]
            model = ScriptedModel(
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "provisional-route",
                ),
                Reply("Есть предварительный маршрут."),
                Call("record_claim", {}, "recognized-receipt"),
                Reply("Прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            receipt_bytes = image.getvalue()
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(receipt_bytes)
            bot.send_photo.return_value.message_id = 301
            first = private_update(2, "")
            first.message.photo = (MagicMock(file_id="opaque-file"),)
            await runtime.handle(first, bot)
            provisional = model.received_exchanges[1][-1].result
            self.assertEqual(Outcome.OK, provisional.outcome)
            route_id = provisional.data["route_id"]
            assert isinstance(route_id, str)
            self.assertEqual("telegram:201:2", store.get_intermediary(route_id).source_ref)
            self.assertEqual((), store.snapshot())
            second = private_update(3, "")
            second.message.photo = (MagicMock(file_id="recognized-file"),)
            await runtime.handle(second, bot)
            self.assertEqual(
                [(receipt_bytes, "image/jpeg")] * 2,
                [call.args for call in reader.extract.await_args_list],
            )
            with self.assertRaises(KeyError):
                store.get_intermediary(route_id)
            (case,) = store.snapshot()
            self.assertEqual(50_000, case.payment.plan_amount)
            self.assertEqual(case.payment.id, store.payment_for_message("telegram:201:3"))
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(
                    [],
                    connection.execute("SELECT * FROM budget_intermediary_attachment").fetchall(),
                )

    async def test_direct_source_replay_keeps_telegram_route_from_reappearing(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            saved = budget.record_assertion(
                BudgetTurn(201, "telegram:201:2", True),
                ReceiptEvidence(50_000, date(2026, 12, 2), "space"),
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {"status": "unavailable"},
                {"amount": "50000", "currency": "KZT", "date": "2026-12-02", "recipient": "space"},
                {"status": "unavailable"},
            ]

            def route(call_id: str) -> Call:
                return Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    call_id,
                )

            model = ScriptedModel(
                route("provisional"),
                Reply("Предварительный маршрут."),
                Call("record_claim", {}, "direct-replay"),
                Reply("Прямая квитанция."),
                route("retry"),
                Reply("Это прямая квитанция."),
                route("download-failed"),
                Reply("Источник уже известен."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            bot.send_photo.return_value.message_id = 301

            async def upload(message_id: int) -> None:
                update = private_update(message_id, "")
                update.message.photo = (MagicMock(file_id=f"receipt-{message_id}"),)
                await runtime.handle(update, bot)

            await upload(3)
            provisional = model.received_exchanges[1][-1].result
            self.assertEqual(Outcome.OK, provisional.outcome)
            route_id = provisional.data["route_id"]
            assert isinstance(route_id, str)
            await upload(2)
            self.assertEqual(Outcome.OK, model.received_exchanges[3][-1].result.outcome)
            with self.assertRaises(KeyError):
                store.get_intermediary(route_id)
            await upload(3)
            retry = model.received_exchanges[5][-1].result
            self.assertEqual(Outcome.CLARIFY, retry.outcome)
            self.assertEqual("direct_space_receipt", retry.data["reason"])
            bot.get_file.side_effect = TelegramError("synthetic attachment download failure")
            await upload(3)
            failed_download = model.received_exchanges[7][-1].result
            self.assertEqual(Outcome.CLARIFY, failed_download.outcome)
            self.assertEqual("direct_space_receipt", failed_download.data["reason"])
            self.assertEqual(3, reader.extract.await_count)
            self.assertIsNone(store.payment_for_message("telegram:201:3"))
            self.assertEqual((saved,), store.snapshot())

    async def test_recognized_recipient_retires_a_telegram_route_with_or_without_saved_claim(
        self,
    ) -> None:
        for save_claim in (False, True):
            with self.subTest(saved_claim=save_claim):
                await self._check_telegram_recipient_retires_route(save_claim=save_claim)

    async def _check_telegram_recipient_retires_route(self, *, save_claim: bool) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.return_value = {
                "amount": "50000",
                "currency": "KZT",
                "date": "2026-12-02",
                "recipient": "space",
            }

            def route(call_id: str) -> Call:
                return Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    call_id,
                )

            store_claim = (Call("record_claim", {}, "direct"), Reply("Прямая квитанция."))
            model = ScriptedModel(
                route("provisional"),
                Reply("Предварительный маршрут."),
                *(store_claim if save_claim else ()),
                route("recognized"),
                Reply("Это прямая квитанция."),
                route("retry-without-file"),
                Reply("Источник уже известен."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            bot.send_photo.return_value.message_id = 301

            async def upload(message_id: int) -> None:
                update = private_update(message_id, "")
                update.message.photo = (MagicMock(file_id=f"receipt-{message_id}"),)
                await runtime.handle(update, bot)

            bot.get_file.side_effect = TelegramError("synthetic attachment download failure")
            await upload(2)
            provisional = model.received_exchanges[1][-1].result
            self.assertEqual(Outcome.OK, provisional.outcome)
            route_id = provisional.data["route_id"]
            assert isinstance(route_id, str)
            bot.get_file.side_effect = None
            if save_claim:
                await upload(3)
                self.assertEqual(Outcome.OK, model.received_exchanges[3][-1].result.outcome)
            snapshot = store.snapshot()
            self.assertEqual(int(save_claim), len(snapshot))
            await upload(2)
            recognized = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, recognized.outcome)
            self.assertEqual("direct_space_receipt", recognized.data["reason"])
            with self.assertRaises(KeyError):
                store.get_intermediary(route_id)
            bot.get_file.side_effect = TelegramError("synthetic attachment download failure")
            await upload(2)
            retry = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, retry.outcome)
            self.assertEqual("direct_space_receipt", retry.data["reason"])
            self.assertEqual(1 + int(save_claim), reader.extract.await_count)
            self.assertIsNone(store.payment_for_message("telegram:201:2"))
            self.assertEqual(snapshot, store.snapshot())

    async def test_direct_claim_conflict_blocks_opaque_reupload_and_stale_telegram_route(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            for actor in (201, 202, 205):
                store.accept_provider_notice(actor)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            reader = AsyncMock(spec=TestReceiptReader)
            evidence = {
                "amount": "50000",
                "currency": "KZT",
                "date": "2026-12-02",
                "recipient": "space",
            }
            reader.extract.side_effect = [
                {"status": "unavailable"},
                evidence,
                {"status": "unavailable"},
                evidence,
            ]

            def route(call_id: str) -> Call:
                return Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    call_id,
                )

            model = ScriptedModel(
                route("provisional"),
                Reply("Предварительный маршрут."),
                Call("record_claim", {}, "recognize-copy"),
                Reply("Нужна ручная сверка."),
                route("try-opaque-copy"),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"

            async def upload(message_id: int, actor: int, color: str = "white") -> None:
                image = BytesIO()
                Image.new("RGB", (32, 32), color).save(image, format="JPEG")
                bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                    image.getvalue()
                )
                update = private_update(message_id, "", actor=actor)
                update.message.photo = (MagicMock(file_id=f"receipt-{message_id}"),)
                await runtime.handle(update, bot)

            await upload(2, 201)
            provisional = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.OK, provisional.outcome)
            route_id = provisional.data["route_id"]
            assert isinstance(route_id, str)
            original_route = store.get_intermediary(route_id)
            await upload(3, 205)
            self.assertEqual(Outcome.CLARIFY, model.received_exchanges[-1][-1].result.outcome)
            self.assertEqual((), store.snapshot())
            await upload(4, 205)
            reupload = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, reupload.outcome)
            self.assertEqual("direct_space_receipt", reupload.data["reason"])
            model.actions.extend(
                [
                    Call("record_claim", {"route_id": route_id}, "link-stale-route"),
                    Reply("Нужна ручная сверка."),
                ]
            )
            await upload(5, 202, "black")
            self.assertEqual(Outcome.CLARIFY, model.received_exchanges[-1][-1].result.outcome)
            self.assertEqual(original_route, store.get_intermediary(route_id))
            self.assertEqual((), store.snapshot())
            self.assertIsNone(store.payment_for_message("telegram:205:3"))
            self.assertIsNone(store.payment_for_message("telegram:202:5"))
            bot.send_photo.assert_not_awaited()

    async def test_not_received_file_replay_is_not_a_telegram_intermediary_route(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            for actor in (201, 202):
                store.accept_provider_notice(actor)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            claim = budget.record_assertion(
                BudgetTurn(201, "original-claim", True),
                ReceiptEvidence(
                    50_000, date(2026, 12, 2), "space", "test-bank-ref", "Synthetic Payer"
                ),
            )
            saved = budget.record_receipt_decision(
                BudgetTurn(202, "not-received", payment_id=claim.payment.id),
                ReceiptStatus.NOT_RECEIVED,
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {
                    "amount": "50000",
                    "currency": "KZT",
                    "date": "2026-12-02",
                    "recipient": "space",
                    "transaction_ref": "test-bank-ref",
                    "sender": "Synthetic Payer",
                },
                {"status": "unavailable"},
            ]
            model = ScriptedModel(
                Call("record_known_receipt", {}, "late-file"),
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "reupload",
                ),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            late = private_update(3, "", actor=202)
            late.message.photo = (MagicMock(file_id="late-file"),)
            await runtime.handle(late, bot)
            self.assertIn(
                "Решение о поступлении не записано", late.message.reply_text.await_args.args[0]
            )
            duplicate = private_update(4, "", actor=201)
            duplicate.message.photo = (MagicMock(file_id="reupload"),)
            await runtime.handle(duplicate, bot)
            refused_route = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, refused_route.outcome)
            self.assertEqual("direct_space_receipt", refused_route.data["reason"])
            self.assertEqual((saved,), store.snapshot())
            self.assertIsNone(store.payment_for_message("telegram:202:3"))
            self.assertIsNone(store.payment_for_message("telegram:201:4"))
            bot.send_message.assert_not_awaited()

    async def test_recognized_bank_replay_of_cash_case_blocks_opaque_telegram_copy(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            for actor in (201, 205):
                store.accept_provider_notice(actor)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            cash = budget.record_cash_claim(
                BudgetTurn(201, "telegram:201:2", True, local_date=date(2026, 12, 2)),
                amount=40_000,
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {"amount": "50000", "currency": "KZT", "date": "2026-12-02", "recipient": "space"},
                {"status": "unavailable"},
            ]
            model = ScriptedModel(
                Call("record_claim", {}, "cash-source-bank-replay"),
                Reply("Сверил заявление."),
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "opaque-reupload",
                ),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            bot.send_photo.return_value.message_id = 301
            replay = private_update(2, "", actor=201)
            replay.message.photo = (MagicMock(file_id="first-photo"),)
            await runtime.handle(replay, bot)
            self.assertEqual(Outcome.OK, model.received_exchanges[-1][-1].result.outcome)
            self.assertEqual((cash,), store.snapshot())
            duplicate = private_update(3, "", actor=205)
            duplicate.message.photo = (MagicMock(file_id="other-photo"),)
            await runtime.handle(duplicate, bot)
            refused = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, refused.outcome)
            self.assertEqual("direct_space_receipt", refused.data["reason"])
            self.assertEqual((cash,), store.snapshot())
            self.assertIsNone(store.payment_for_message("telegram:205:3"))
            bot.send_photo.assert_awaited_once()
            self.assertIn("40000 ₸ наличными", bot.send_photo.await_args.kwargs["caption"])

    async def test_rejected_onward_link_still_blocks_an_opaque_telegram_reupload(self) -> None:
        for complete in (True, False):
            with self.subTest(complete=complete):
                await self._check_rejected_onward_link_retains_direct_file(complete=complete)

    async def _check_rejected_onward_link_retains_direct_file(self, *, complete: bool) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            for actor in (205, 206):
                store.accept_provider_notice(actor)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            route = budget.record_intermediary(
                BudgetTurn(201, "unrelated-intermediary-route", True),
                intermediary_id=207,
                asset="KZT",
                reported_amount="50000",
                period=None,
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {"amount": "50000", "currency": "KZT", "date": "2026-12-02", "recipient": "space"}
                if complete
                else {"recipient": "space"},
                {"status": "unavailable"},
            ]
            model = ScriptedModel(
                Call("record_claim", {"route_id": route.id}, "unauthorized-link"),
                *((Reply("Уточните сумму."),) if not complete else ()),
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 207,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "opaque-reupload",
                ),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            first = private_update(2, "", actor=205)
            first.message.photo = (MagicMock(file_id="recognized-file"),)
            await runtime.handle(first, bot)
            if complete:
                self.assertEqual(1, len(model.requests))
                self.assertIn("операция недоступна", first.message.reply_text.await_args.args[0])
            else:
                incomplete = model.received_exchanges[-1][-1].result
                self.assertEqual(Outcome.CLARIFY, incomplete.outcome)
                self.assertIn("amount", str(incomplete.data["detail"]))
            self.assertEqual((), store.snapshot())
            second = private_update(3, "", actor=206)
            second.message.photo = (MagicMock(file_id="opaque-copy"),)
            await runtime.handle(second, bot)
            refused = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, refused.outcome)
            self.assertEqual("direct_space_receipt", refused.data["reason"])
            self.assertEqual(route, store.get_intermediary(route.id))
            self.assertIsNone(store.payment_for_message("telegram:205:2"))
            self.assertIsNone(store.payment_for_message("telegram:206:3"))
            self.assertEqual((), store.snapshot())
            bot.send_photo.assert_not_awaited()

    async def test_recognized_telegram_file_survives_invalid_tool_or_reply_only(self) -> None:
        for invalid_tool in (True, False):
            with self.subTest(invalid_tool=invalid_tool):
                await self._check_telegram_file_routing_without_a_valid_tool(
                    invalid_tool=invalid_tool
                )

    async def _check_telegram_file_routing_without_a_valid_tool(
        self, *, invalid_tool: bool
    ) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            for actor in (201, 205):
                store.accept_provider_notice(actor)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [{"recipient": "space"}, {"status": "unavailable"}]
            args: dict[str, Json] = {
                "intermediary_id": 202,
                "asset": "KZT",
                "reported_amount": "50000",
            }
            invalid = Call(
                "record_intermediary_transfer", {**args, "period": "2026-12"}, "invalid-period"
            )
            model = ScriptedModel(
                *((invalid,) if invalid_tool else ()),
                Reply("Уточните назначение."),
                Call("record_intermediary_transfer", args, "opaque-copy"),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            first = private_update(2, "", actor=201)
            first.message.photo = (MagicMock(file_id="recognized-file"),)
            await runtime.handle(first, bot)
            if invalid_tool:
                invalid_result = model.received_exchanges[-1][-1].result
                self.assertEqual(Outcome.CLARIFY, invalid_result.outcome)
                self.assertIn("2026-12", str(invalid_result.data["detail"]))
            else:
                self.assertEqual([()], model.received_exchanges)
            duplicate = private_update(3, "", actor=205)
            duplicate.message.photo = (MagicMock(file_id="opaque-copy"),)
            await runtime.handle(duplicate, bot)
            refused = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, refused.outcome)
            self.assertEqual("direct_space_receipt", refused.data["reason"])
            self.assertEqual((), store.snapshot())
            bot.send_photo.assert_not_awaited()

    async def test_telegram_recipient_observation_without_fingerprint_protects_the_source(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            args: dict[str, Json] = {
                "intermediary_id": 202,
                "asset": "KZT",
                "reported_amount": "50000",
            }
            model = ScriptedModel(
                Call("record_intermediary_transfer", {**args, "period": "2026-12"}, "invalid"),
                Reply("Уточните дату."),
                Call("record_intermediary_transfer", args, "retry"),
                Reply("Это прямая квитанция."),
            )
            runtime = TelegramBudget(
                budget,
                store,
                BudgetLoop(model, BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                202,
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            extract = AsyncMock(
                side_effect=[({"recipient": "space"}, None, None), (None, None, None)]
            )
            with patch.object(runtime, "_extract", extract):
                await runtime.handle(private_update(2, ""), bot)
                self.assertEqual("space", model.contexts[0]["receipt_destination"])
                self.assertEqual(Outcome.CLARIFY, model.received_exchanges[-1][-1].result.outcome)
                await runtime.handle(private_update(2, ""), bot)
            retry = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, retry.outcome)
            self.assertEqual("direct_space_receipt", retry.data["reason"])
            self.assertEqual((), store.snapshot())
            bot.send_photo.assert_not_awaited()

    async def test_telegram_reply_bound_to_bank_payment_cannot_create_intermediary_route(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            store.accept_provider_notice(201)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            saved = budget.record_assertion(
                BudgetTurn(201, "telegram:201:2", True),
                ReceiptEvidence(50_000, date(2026, 12, 2), "space"),
            )
            store.bind_message("telegram:201:301", saved.payment.id)
            model = ScriptedModel(
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "route-reply",
                ),
                Reply("Это прямой перевод."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), TestReceiptReader(), -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            await runtime.handle(private_update(3, "Оформи через посредника", reply_to=301), bot)
            self.assertIn("payment", model.contexts[0])
            result = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, result.outcome)
            self.assertEqual("direct_space_receipt", result.data["reason"])
            self.assertEqual((saved,), store.snapshot())
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(
                    [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
                )

    async def test_reply_only_telegram_turn_remembers_known_opaque_fingerprint_source(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            for actor in (201, 205):
                store.accept_provider_notice(actor)
            budget = Budget(
                store, TestIds(), store, BudgetRoles(202, 203, 204), frozenset({"space"})
            )
            reader = AsyncMock(spec=TestReceiptReader)
            reader.extract.side_effect = [
                {"amount": "50000", "currency": "KZT", "date": "2026-12-02", "recipient": "space"},
                {"status": "unavailable"},
            ]
            model = ScriptedModel(
                Call("record_claim", {}, "known-file"),
                Reply("Квитанция принята."),
                Reply("Уточните назначение."),
                Call(
                    "record_intermediary_transfer",
                    {
                        "intermediary_id": 202,
                        "asset": "KZT",
                        "reported_amount": "50000",
                    },
                    "retry-route",
                ),
                Reply("Это прямой перевод."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), reader, -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            image = BytesIO()
            Image.new("RGB", (32, 32), "white").save(image, format="JPEG")
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                image.getvalue()
            )
            bot.send_photo.return_value.message_id = 301

            async def upload(actor: int, message_id: int) -> None:
                update = private_update(message_id, "", actor=actor)
                update.message.photo = (MagicMock(file_id=f"receipt-{message_id}"),)
                await runtime.handle(update, bot)

            await upload(201, 2)
            (saved,) = store.snapshot()
            await upload(205, 3)
            self.assertEqual((), model.received_exchanges[-1])
            self.assertEqual("unknown", model.contexts[-1]["receipt_destination"])
            bot.get_file.side_effect = TelegramError("synthetic download failure")
            await upload(205, 3)
            rejected = model.received_exchanges[-1][-1].result
            self.assertEqual(Outcome.CLARIFY, rejected.outcome)
            self.assertEqual("direct_space_receipt", rejected.data["reason"])
            self.assertEqual((saved,), store.snapshot())
            self.assertIsNone(store.payment_for_message("telegram:205:3"))
            with closing(sqlite3.connect(path)) as connection:
                self.assertEqual(
                    [], connection.execute("SELECT id FROM budget_intermediary").fetchall()
                )

    async def test_configured_expense_recorder_can_finish_receipt_after_clarifying(self) -> None:
        with TemporaryDirectory() as directory:
            env = {
                "HACKERSPACE_BUDGET_ENABLED": "1",
                "HACKERSPACE_ACCOUNTANT_ID": "202",
                "HACKERSPACE_BOT_ADMIN_ID": "203",
                "HACKERSPACE_EVENTS_LEAD_ID": "204",
                "HACKERSPACE_RESIDENT_CHAT_ID": "-100123",
                "HACKERSPACE_BUDGET_RECIPIENTS": "space",
                "HACKERSPACE_BUDGET_DB": str(Path(directory) / "budget.sqlite"),
                "HACKERSPACE_CODEX_CREDENTIAL_CACHE": str(Path(directory) / "unused.json"),
                "HACKERSPACE_CODEX_ACCOUNT_ID": "unused",
            }
            default_config = load_budget_config(env)
            assert default_config is not None
            default_budget, _, _ = build_budget_components(default_config)
            self.assertFalse(default_budget.can_record_expense(205))
            config = load_budget_config({**env, "HACKERSPACE_EXPENSE_RECORDER_ID": "205"})
            assert config is not None
            budget, store, _ = build_budget_components(config)
            store.accept_provider_notice(205)
            model = ScriptedModel(
                Reply("На что потратили?"),
                Call(
                    "record_expense",
                    {
                        "amount": 2700,
                        "paid_on": "2026-12-01",
                        "article": "Хознужды",
                        "purpose": "Регулярные платежи",
                        "comment": "Бумага",
                    },
                    "expense",
                ),
                Reply("Ложное утверждение: расход уже в Google Sheets."),
            )
            runtime = TelegramBudget(
                budget, store, BudgetLoop(model, BUDGET_TOOLS), TestReceiptReader(), -100123, 202
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            receipt = {"amount": "2700", "date": "2026-12-01", "currency": "KZT"}
            with patch.object(
                runtime, "_extract", side_effect=[(receipt, None, None), (None,) * 3]
            ):
                await runtime.handle(private_update(6, "Оплатил", actor=205), bot)
                self.assertEqual((), store.expense_snapshot())
                follow_up = private_update(107, "Бумага", reply_to=106, actor=205)
                await runtime.handle(follow_up, bot)

            self.assertEqual(2, len(model.requests))
            self.assertEqual(["expense_recorder", "resident"], model.contexts[0]["roles"])
            self.assertIn("2700 ₸, дата 2026-12-01", model.requests[1].history[0].text)
            (expense,) = store.expense_snapshot()
            self.assertEqual((2700, date(2026, 12, 1)), (expense.amount, expense.paid_on))
            reply = follow_up.message.reply_text.await_args.args[0]
            self.assertIn("Расход записан", reply)
            self.assertIn("2 700 ₸", reply)
            self.assertIn("12.2026", reply)
            self.assertNotIn("Google Sheets", reply)
            self.assertEqual((), store.snapshot())
            bot.send_message.assert_not_awaited()

    async def test_clarification_reuses_grouped_private_history_after_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            roles = BudgetRoles(202, 203, 204)
            store = SqliteBudgetStore(path)
            store.accept_provider_notice(201)
            store.record_chat_message(201, 2, "user", "Отдал Николаю")
            store.record_chat_message(201, 3, "user", "наличными")
            store.record_chat_message(201, 4, "assistant", "Уточните сумму.")
            store.record_chat_message(201, 5, "assistant", "В тенге, пожалуйста.")
            store.record_chat_message(999, 4, "user", "Сообщение из другого чата")
            model = ScriptedModel(Reply("Спасибо, сумму понял."), Reply("Сумму уточнили."))
            reopened = SqliteBudgetStore(path)
            runtime = TelegramBudget(
                Budget(reopened, TestIds(), reopened, roles, frozenset({"space"})),
                reopened,
                BudgetLoop(model, BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                roles.accountant_id,
            )
            await runtime.handle(private_update(6, "40 тысяч"), bot)

            request = model.requests[0]
            self.assertEqual("40 тысяч", request.text)
            self.assertEqual(
                (
                    ChatMessage("user", "Отдал Николаю\nналичными"),
                    ChatMessage("assistant", "Уточните сумму.\nВ тенге, пожалуйста."),
                ),
                request.history,
            )
            self.assertEqual(
                (("user", "40 тысяч"), ("assistant", "Спасибо, сумму понял.")),
                reopened.chat_history(201, before=107)[-2:],
            )
            reopened.record_chat_message(201, 110, "user", "Поправка")
            await runtime.handle(private_update(111, "45 тысяч"), bot)
            self.assertEqual("Поправка\n45 тысяч", model.requests[1].text)
            self.assertEqual("assistant", model.requests[1].history[-1].role)
            for message_id in range(200, 233):
                reopened.record_chat_message(201, message_id, "user", str(message_id))
            window = reopened.chat_history(201, before=233)
            self.assertEqual(30, len(window))
            self.assertEqual(("user", "203"), window[0])

    async def test_resident_group_only_passes_tagged_consented_text_to_limited_agent(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            store.accept_provider_notice(201)
            roles = BudgetRoles(202, 203, 204)
            snapshot = JournalSnapshot(
                168775, (JournalTransaction(date(2026, 12, 1), ("private-row",)),)
            )
            budget = Budget(
                store,
                TestIds(),
                store,
                roles,
                frozenset({"space"}),
                journal=JournalView(lambda: snapshot, store.journal_revision),
            )
            model = ScriptedModel(
                Call("read_balance", {}, "balance"),
                Reply("В кассе 168 775 ₸."),
                Call("confirm_receipt", {}, "not-available"),
            )
            private_model = ScriptedModel()
            runtime = TelegramBudget(
                budget,
                store,
                BudgetLoop(private_model, BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                roles.accountant_id,
                group_loop=BudgetLoop(model, GROUP_TOOLS),
            )
            bot = AsyncMock(spec=Bot)
            bot.username = "BlackIceGhostBot"

            def group_message(
                *,
                mentions: tuple[str, ...] = ("@BlackIceGhostBot",),
                attachment: bool = False,
                actor: int = 201,
                chat: int = -100123,
            ) -> MagicMock:
                update = private_update(8, "@BlackIceGhostBot Какой баланс?", actor=actor)
                update.message.chat.type = "supergroup"
                update.message.chat_id = chat
                update.message.effective_attachment = object() if attachment else None
                update.message.parse_entities.return_value = dict(enumerate(mentions))
                return update

            for ignored in (group_message(mentions=()), group_message(chat=-100999)):
                await runtime.handle_group(ignored, bot)
                ignored.message.reply_text.assert_not_called()
            attachment = group_message(attachment=True)
            attachment.message.text = None
            attachment.message.caption = "@BlackIceGhostBot"
            attachment.message.parse_caption_entities.return_value = {0: "@BlackIceGhostBot"}
            await runtime.handle_group(attachment, bot)
            self.assertIn("личку", attachment.message.reply_text.await_args.args[0])
            rejected_consent = group_message(actor=999)
            await runtime.handle_group(rejected_consent, bot)
            self.assertIn("/budget_accept", rejected_consent.message.reply_text.await_args.args[0])
            self.assertEqual([], model.requests)

            question = group_message(attachment=True)
            question.message.text = None
            question.message.caption = "@BlackIceGhostBot Какой баланс?"
            question.message.parse_caption_entities.return_value = {0: "@BlackIceGhostBot"}
            await runtime.handle_group(question, bot)
            self.assertEqual("Какой баланс?", model.requests[0].text)
            self.assertEqual({"balance_kzt": 168775}, model.received_exchanges[1][0].result.data)
            self.assertEqual("resident_group", model.contexts[0]["scope"])
            self.assertEqual((), model.requests[0].history)
            self.assertEqual("В кассе 168 775 ₸.", question.message.reply_text.await_args.args[0])
            await runtime.handle_group(group_message(), bot)
            self.assertEqual((), store.snapshot())
            self.assertEqual([], private_model.requests)
            self.assertEqual((), store.chat_history(-100123, before=1000))
            bot.get_file.assert_not_called()

    async def test_first_private_message_automatically_enables_verified_residents(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            roles = BudgetRoles(202, 203, 204)
            budget = Budget(store, TestIds(), store, roles, frozenset({"space"}))
            model = ScriptedModel(Reply("Привет!"), Reply("Снова привет!"))
            runtime = TelegramBudget(
                budget,
                store,
                BudgetLoop(model, BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                roles.accountant_id,
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            first = private_update(40, "Привет", actor=205)
            await runtime.handle(first, bot)
            self.assertIn(
                "включён автоматически", first.message.reply_text.await_args_list[0].args[0]
            )
            second = private_update(42, "Я снова здесь", actor=205)
            await runtime.handle(second, bot)
            second.message.reply_text.assert_awaited_once()
            bot.get_chat_member.return_value.status = "left"
            newcomer = private_update(41, "Привет", actor=206)
            await runtime.handle(newcomer, bot)
            self.assertEqual(2, len(model.requests))
            self.assertIn("/budget_accept", newcomer.message.reply_text.await_args.args[0])
            self.assertFalse(store.has_provider_notice(205))
            self.assertTrue(store.can_skip_provider_notice(205))
            self.assertFalse(store.can_skip_provider_notice(206))

    async def test_accountant_can_credit_members_who_never_accepted_notice(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            roles = BudgetRoles(202, 203, 204)
            budget = Budget(store, TestIds(), store, roles, frozenset({"space"}))
            model = ScriptedModel(Reply("Вижу резидента."))
            store.accept_provider_notice(202)
            runtime = TelegramBudget(
                budget,
                store,
                BudgetLoop(model, BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                roles.accountant_id,
            )
            group = private_update(50, "Привет", actor=205)
            group.chat_member = None
            group.message.chat_id = -100123
            group.message.chat.type = "supergroup"
            group.message.from_user.username = "new_resident"
            runtime.observe_resident_group(group)
            self.assertEqual(205, store.resident_by_username("new_resident"))
            self.assertFalse(store.has_provider_notice(205))
            self.assertEqual((), store.group_context(-100123, "user"))

            bot = AsyncMock(spec=Bot)

            async def get_member(chat_id: int, user_id: int) -> MagicMock:
                assert chat_id == -100123
                member = MagicMock()
                member.status = "member"
                member.user = User(
                    user_id,
                    "Test",
                    False,
                    username="silent_resident" if user_id == 206 else "accountant",
                )
                return member

            bot.get_chat_member.side_effect = get_member
            update = private_update(51, "Это его взнос", reply_to=49, actor=202)
            update.message.reply_to_message.forward_origin = MessageOriginUser(
                datetime(2026, 12, 2, tzinfo=UTC), User(206, "Test", False)
            )
            await runtime.handle(update, bot)
            bot.get_chat_member.assert_any_await(-100123, 206)
            self.assertEqual(["@silent_resident"], model.contexts[0]["referenced_residents"])
            self.assertFalse(store.has_provider_notice(206))
            paid = date(2026, 12, 2)
            receipt = budget.record_known_receipt(
                BudgetTurn(202, "received", local_date=paid),
                ReceiptEvidence(25_000, paid, "space", payer_label="Synthetic payer"),
            )
            allocated = budget.record_allocation(
                BudgetTurn(202, "allocation", payment_id=receipt.payment.id),
                (
                    AllocationLine(
                        Purpose.CONTRIBUTION, 25_000, paid.replace(day=1), "@silent_resident"
                    ),
                ),
            )
            self.assertEqual("206", allocated.payment.factual_lines[0].resident_id)

    async def test_group_reply_restores_its_entire_branch_after_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            store.accept_provider_notice(201)
            store.accept_provider_notice(205)
            roles = BudgetRoles(202, 203, 204)
            bot = AsyncMock(spec=Bot)
            bot.username = "BlackIceGhostBot"
            bot.id = 888

            def runtime(model: ScriptedModel) -> TelegramBudget:
                reopened = SqliteBudgetStore(path)
                return TelegramBudget(
                    Budget(reopened, TestIds(), reopened, roles, frozenset({"space"})),
                    reopened,
                    BudgetLoop(ScriptedModel(), BUDGET_TOOLS),
                    TestReceiptReader(),
                    -100123,
                    roles.accountant_id,
                    group_loop=BudgetLoop(model, GROUP_TOOLS),
                )

            def group_update(
                message_id: int,
                text: str,
                *,
                tagged: bool = False,
                parent: int | None = None,
                actor: int = 201,
                parent_actor: int = 888,
            ) -> MagicMock:
                update = private_update(message_id, text, reply_to=parent, actor=actor)
                message = update.message
                message.chat.type = "supergroup"
                message.chat_id = -100123
                message.effective_attachment = None
                message.parse_entities.return_value = {0: "@BlackIceGhostBot"} if tagged else {}
                message.reply_text.return_value.message_id = message_id + 1
                if parent is not None:
                    message.reply_to_message.from_user.id = parent_actor
                return update

            first = ScriptedModel(Reply("Ответ о бюджете."))
            await runtime(first).handle_group(
                group_update(10, "@BlackIceGhostBot Какие расходы?", tagged=True), bot
            )
            second = ScriptedModel(Reply("Ответ об аренде."), Reply("Ответ об интернете."))
            agent = runtime(second)
            await agent.handle_group(group_update(12, "А аренда?", parent=11, actor=205), bot)
            await agent.handle_group(group_update(14, "А интернет?", parent=11), bot)
            self.assertEqual(
                (
                    ChatMessage("user", "Какие расходы?"),
                    ChatMessage("assistant", "Ответ о бюджете."),
                ),
                second.requests[0].history,
            )
            self.assertEqual(second.requests[0].history, second.requests[1].history)

            third = ScriptedModel(Reply("Расшифровка аренды."))
            current = runtime(third)
            update = group_update(16, "А подробнее?", parent=13)
            await current.handle_group(update, bot)
            self.assertEqual(
                (
                    *second.requests[0].history,
                    ChatMessage("user", "А аренда?"),
                    ChatMessage("assistant", "Ответ об аренде."),
                ),
                third.requests[0].history,
            )
            self.assertEqual("А подробнее?", third.requests[0].text)
            self.assertTrue(update.message.reply_text.await_args.kwargs["do_quote"])
            unrelated = group_update(18, "Реплай человеку", parent=12, parent_actor=205)
            await current.handle_group(unrelated, bot)
            unrelated.message.reply_text.assert_not_called()
            old = group_update(20, "Старое сообщение", parent=9)
            await current.handle_group(old, bot)
            self.assertIn("Контекста этой ветки", old.message.reply_text.await_args.args[0])
            self.assertEqual(1, len(third.requests))

    async def test_reply_resumes_case_after_reopen_and_delivers_refusal(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            roles = BudgetRoles(accountant_id=202, administrator_id=203, events_lead_id=204)

            def runtime(model: ScriptedModel) -> TelegramBudget:
                store = SqliteBudgetStore(path)
                return TelegramBudget(
                    Budget(store, TestIds(), store, roles, frozenset({"space"})),
                    store,
                    BudgetLoop(model, BUDGET_TOOLS),
                    TestReceiptReader(),
                    -100123,
                    roles.accountant_id,
                )

            first = runtime(
                ScriptedModel(
                    Call(
                        "record_claim",
                        {"amount": 60_000, "paid_on": "2026-12-02", "recipient": "space"},
                        "claim",
                    ),
                    Reply("Как разнести платёж?"),
                )
            )
            bot.get_chat_member.return_value.status = "left"
            before_notice = private_update(1, "Перевёл 60 тысяч")
            await first.handle(before_notice, bot)
            self.assertIn("OpenAI", before_notice.message.reply_text.await_args.args[0])
            bot.get_chat_member.assert_awaited_once_with(-100123, 201)
            bot.get_chat_member.return_value.status = "member"
            await first.accept_notice(private_update(3, "/budget_accept"))
            bot.send_message.return_value.chat_id = 202
            bot.send_message.return_value.message_id = 301
            await first.handle(private_update(1, "Перевёл 60 тысяч"), bot)
            reopened = SqliteBudgetStore(path)
            case_id = reopened.payment_for_message("telegram:201:101")
            assert case_id is not None
            bot.send_message.assert_awaited_once()
            self.assertEqual(202, bot.send_message.await_args.args[0])
            self.assertEqual(case_id, reopened.payment_for_message("telegram:202:301"))
            bot.send_message.reset_mock()

            model = ScriptedModel(
                Call("confirm_receipt", {"amount": 60_000, "received_on": "2026-12-02"}, "confirm")
            )
            second = runtime(model)
            await second.handle(private_update(2, "Подтверди", reply_to=101), bot)
            await second.deliver_notifications(bot)
            self.assertEqual(60_000, reopened.get(case_id).payment.plan_amount)
            self.assertEqual(0, reopened.get(case_id).payment.cash_amount)
            self.assertEqual(1, bot.send_message.await_count)
            self.assertEqual(203, bot.send_message.await_args.args[0])
            self.assertEqual((), reopened.notifications(pending_only=True))
            bot.get_chat_member.assert_awaited_with(-100123, 201)

            accountant_model = ScriptedModel(
                Call("confirm_receipt", {"amount": 60_000, "received_on": "2026-12-02"}, "ok"),
                Reply("Деньги получены, разнесены и уже в Google Sheets."),
            )
            accountant = runtime(accountant_model)
            await accountant.accept_notice(private_update(4, "/budget_accept", actor=202))
            choices = private_update(5, "/budget_case", actor=202)
            await accountant.select_case(choices, bot, None)
            self.assertIn(f"/budget_case {case_id}", choices.message.reply_text.await_args.args[0])
            self.assertIsNone(reopened.payment_for_message("telegram:202:105"))
            await accountant.select_case(
                private_update(6, f"/budget_case {case_id}", actor=202), bot, case_id
            )
            self.assertEqual(case_id, reopened.payment_for_message("telegram:202:106"))
            confirmed = private_update(7, "Получен", reply_to=106, actor=202)
            await accountant.handle(confirmed, bot)
            self.assertEqual(60_000, reopened.get(case_id).payment.cash_amount)
            self.assertEqual(201, bot.send_message.await_args.args[0])
            for text in (
                bot.send_message.await_args.args[1],
                confirmed.message.reply_text.await_args.args[0],
            ):
                self.assertIn("Получено: 60 000 ₸", text)
                self.assertIn("Разнесение: нужно уточнить", text)
                self.assertIn("без разнесения", text)
                self.assertNotIn("уже в Google Sheets", text)
            self.assertEqual(2, len(accountant_model.requests))

    async def test_mixed_contribution_fixture_replays_through_transport(self) -> None:
        import json
        from datetime import date

        from hackerspace_backend.application.budget_reports import project_incoming

        fixture_path = Path(__file__).parents[1] / "fixtures/space-budget/mixed-contribution.json"
        fixture = json.loads(fixture_path.read_text())
        steps = fixture["steps"]
        expected = fixture["evaluator_only"]
        month = date(2026, 12, 1)
        resident_id = fixture["roles"]["resident"]
        accountant_id = fixture["roles"]["accountant"]
        recipient = fixture["setup"]["space_recipient"]["value"]

        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            store = SqliteBudgetStore(path)
            roles = BudgetRoles(accountant_id, 203, 204)
            bot = AsyncMock(spec=Bot)
            membership = fixture["setup"]["membership"]
            bot.get_chat_member.return_value.status = membership[str(resident_id)]
            bot.send_message.return_value.chat_id = accountant_id
            bot.send_message.return_value.message_id = 301
            store.accept_provider_notice(resident_id)
            store.accept_provider_notice(accountant_id)

            def runtime(*actions: Call | Reply) -> TelegramBudget:
                reopened = SqliteBudgetStore(path)
                return TelegramBudget(
                    Budget(reopened, TestIds(), reopened, roles, frozenset({recipient})),
                    reopened,
                    BudgetLoop(ScriptedModel(*actions), BUDGET_TOOLS),
                    TestReceiptReader(),
                    -100123,
                    accountant_id,
                    analytics_enabled=True,
                )

            first = runtime(
                Call(
                    "record_claim",
                    {"amount": 60_000, "recipient": recipient, "paid_on": "2026-12-02"},
                    "claim",
                ),
                Reply("40 000 ₸ — Резидент+, а оставшиеся 20 000 ₸ — донат или что-то ещё?"),
            )
            await first.handle(private_update(1, steps[0]["input"]["synthetic_receipt_text"]), bot)
            (claimed,) = store.snapshot()
            self.assertEqual(0, claimed.payment.cash_amount)
            self.assertEqual((), claimed.payment.candidate)

            contribution: dict[str, Json] = {
                "amount": 40_000,
                "purpose": "contribution",
                "period": month.isoformat(),
                "tariff_version_id": "resident-plus",
                "resident_id": str(resident_id),
            }
            donation: dict[str, Json] = {"amount": 20_000, "purpose": "donation"}
            resident = runtime(
                Call("record_allocation", {"lines": [contribution, donation]}, "propose"),
                Reply("Предложение записано. Ждём подтверждения бухгалтера."),
            )
            await resident.handle(private_update(2, steps[1]["input"]["text"]), bot)
            bot.send_message.assert_awaited_once()
            bot.edit_message_text.assert_awaited_once()
            self.assertEqual(301, bot.edit_message_text.await_args.kwargs["message_id"])
            (proposed,) = store.snapshot()
            provisional = expected["resident_allocation_recorded"]
            self.assertEqual(provisional["receipt_status"], proposed.payment.decision.status)
            self.assertEqual(provisional["cash_delta_kzt"], proposed.payment.cash_amount)
            self.assertEqual(provisional["agreed_rows"], len(proposed.payment.agreed))
            self.assertEqual([40_000, 20_000], [line.amount for line in proposed.payment.candidate])
            self.assertEqual(month, proposed.payment.candidate[1].period)
            self.assertEqual(proposed.payment.id, store.payment_for_message("telegram:202:301"))

            accountant = runtime(
                Call(
                    "record_allocation",
                    {"lines": [contribution, donation]},
                    "agree",
                ),
                Call("confirm_receipt", {"amount": 60_000, "received_on": "2026-12-02"}, "confirm"),
                Reply("Получено 60 000 ₸. Взнос 40 000 ₸ и донат 20 000 ₸ записаны за декабрь."),
                Reply("Милый человек, 60 000 ₸ получены. Сердечное спасибо за донат!"),
            )
            await accountant.handle(
                private_update(3, steps[2]["input"]["text"], actor=accountant_id, reply_to=301), bot
            )
            cases = store.snapshot()
            report = project_incoming(
                cases,
                counterparties={proposed.payment.id: "@test-resident"},
                period_labels={month: "22Декабрь"},
            )
            final = expected["final"]
            self.assertEqual(final["receipt_count"], len(cases))
            self.assertEqual(final["receipt_status"], cases[0].payment.decision.status)
            self.assertEqual(final["cash_delta_kzt"], report.net_cash_movement)
            self.assertEqual(
                final["rows"],
                [
                    {
                        "kind": row.purpose,
                        "amount_kzt": row.amount,
                        "target_period": row.target_month.strftime("%Y-%m"),
                    }
                    for row in report.factual_rows
                ],
            )
            self.assertEqual((), store.notifications())

    async def test_attached_receipt_marked_not_received_preserves_evidence(self) -> None:
        class SyntheticPdfReader:
            async def extract(self, content: bytes, media_type: str) -> dict[str, Json]:
                if content != b"%PDF-synthetic" or media_type != "application/pdf":
                    raise AssertionError("Telegram attachment did not reach the reader")
                return {
                    "amount": "40000",
                    "date": "2026-12-02",
                    "currency": "KZT",
                    "recipient": "space",
                    "transaction_ref": "synthetic-pdf-ref",
                }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            roles = BudgetRoles(202, 203, 204)
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            bot.get_file.return_value.download_as_bytearray.return_value = bytearray(
                b"%PDF-synthetic"
            )
            bot.send_document.return_value.chat_id = roles.accountant_id
            bot.send_document.return_value.message_id = 301

            def runtime(*actions: Call | Reply) -> TelegramBudget:
                store = SqliteBudgetStore(path)
                return TelegramBudget(
                    Budget(store, TestIds(), store, roles, frozenset({"space"})),
                    store,
                    BudgetLoop(ScriptedModel(*actions), BUDGET_TOOLS),
                    SyntheticPdfReader(),
                    -100123,
                    roles.accountant_id,
                )

            resident = runtime(
                Call("record_claim", {}, "claim"),
                Reply("Квитанция принята. Ожидаем подтверждения."),
            )
            await resident.accept_notice(private_update(1, "/budget_accept"))
            update = private_update(2, "")
            update.message.document = MagicMock()

            update.message.document.mime_type = "application/pdf"
            update.message.document.file_id = "synthetic-telegram-file"
            await resident.handle(update, bot)

            store = SqliteBudgetStore(path)
            (before,) = store.snapshot()
            self.assertEqual(40_000, before.payment.plan_amount)
            self.assertEqual(0, before.payment.cash_amount)
            self.assertEqual("synthetic-pdf-ref", before.evidence.transaction_ref)
            bot.get_file.assert_awaited_with("synthetic-telegram-file")
            bot.send_document.assert_awaited_once()
            self.assertEqual("synthetic-telegram-file", bot.send_document.await_args.args[1])
            self.assertIn("40000 ₸", bot.send_document.await_args.kwargs["caption"])
            bot.send_message.assert_not_called()

            accountant = runtime(
                Call("mark_not_received", {}, "reject"),
                Reply("Платёж отмечен как не полученный."),
            )
            await accountant.accept_notice(private_update(3, "/budget_accept", actor=202))
            await accountant.handle(
                private_update(4, "Оплату не получил", actor=202, reply_to=301), bot
            )
            (after,) = SqliteBudgetStore(path).snapshot()
            self.assertEqual(before.evidence, after.evidence)
            self.assertEqual(
                ("claimed", "not_received"),
                tuple(decision.status for decision in after.payment.decisions),
            )
            self.assertEqual(0, after.payment.plan_amount)
            self.assertEqual(0, after.payment.cash_amount)
            self.assertEqual((), after.payment.factual_lines)
            self.assertEqual((), store.notifications())

    async def test_telegram_startup_retries_pending_administrator_alert(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            roles = BudgetRoles(202, 203, 204)
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            bot.send_message.side_effect = TelegramError("synthetic delivery failure")

            def runtime(*actions: Call | Reply | Unsupported) -> TelegramBudget:
                store = SqliteBudgetStore(path)
                return TelegramBudget(
                    Budget(store, TestIds(), store, roles, frozenset({"space"})),
                    store,
                    BudgetLoop(ScriptedModel(*actions), BUDGET_TOOLS),
                    TestReceiptReader(),
                    -100123,
                    roles.accountant_id,
                )

            first = runtime(Unsupported())
            await first.accept_notice(private_update(1, "/budget_accept"))
            request = private_update(2, "Сделай неподдерживаемую операцию")
            request.message.reply_text.side_effect = TelegramError("synthetic reply failure")
            with self.assertRaises(TelegramError):
                await first.handle(request, bot)

            reopened = SqliteBudgetStore(path)
            (pending,) = reopened.notifications(pending_only=True)
            self.assertEqual(203, pending.destination)
            bot.send_message.reset_mock(side_effect=True)
            app = build_application("123456:test-token", -100123, runtime())
            callback = app.post_init
            assert callback is not None
            startup = MagicMock()
            startup.bot = bot
            await callback(startup)
            await callback(startup)
            self.assertEqual(1, bot.send_message.await_count)
            self.assertEqual(203, bot.send_message.await_args.args[0])
            self.assertEqual((), reopened.notifications(pending_only=True))

    async def test_pdf_receipt_is_one_photo_card_with_caption_and_buttons(self) -> None:
        class ReceiptReader:
            async def extract(self, content: bytes, media_type: str) -> dict[str, Json]:
                return {
                    "amount": "40000",
                    "date": "2026-12-02",
                    "currency": "KZT",
                    "recipient": "space",
                    "sender": "Имя В Чеке",
                }

        pdf = BytesIO()
        with (
            Image.new("RGB", (120, 80), "white") as first,
            Image.new("RGB", (120, 80), "gray") as second,
        ):
            first.save(pdf, format="PDF", save_all=True, append_images=[second])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite"
            roles = BudgetRoles(202, 203, 204)
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            bot.get_file.return_value.download_as_bytearray = AsyncMock(
                return_value=bytearray(pdf.getvalue())
            )
            bot.send_photo.return_value.chat_id = roles.accountant_id
            bot.send_photo.return_value.message_id = 301

            def runtime(*actions: Call | Reply) -> TelegramBudget:
                store = SqliteBudgetStore(path)
                store.accept_provider_notice(201)
                return TelegramBudget(
                    Budget(store, TestIds(), store, roles, frozenset({"space"})),
                    store,
                    BudgetLoop(ScriptedModel(*actions), BUDGET_TOOLS),
                    ReceiptReader(),
                    -100123,
                    roles.accountant_id,
                )

            incoming = private_update(2, "")
            incoming.message.document = MagicMock(
                mime_type="application/pdf", file_id="receipt-pdf"
            )
            await runtime(Call("record_claim", {}, "claim"), Reply("Чек принят.")).handle(
                incoming, bot
            )
            bot.send_photo.assert_awaited_once()
            self.assertIsNone(bot.send_photo.await_args.kwargs["reply_markup"])

            SqliteBudgetStore(path).observe_telegram_identity(205, "beneficiary", resident=True)
            with_allocation = runtime(
                Call(
                    "record_allocation",
                    {
                        "lines": [
                            {
                                "purpose": "contribution",
                                "amount": 40000,
                                "period": "2026-12-01",
                                "resident_id": "@beneficiary",
                            }
                        ]
                    },
                    "plan",
                ),
                Reply("Взнос за декабрь."),
                Reply("Милый человек, Николай подтвердил твой взнос."),
            )
            await with_allocation.handle(private_update(3, "За декабрь", reply_to=102), bot)
            bot.send_photo.assert_awaited_once()
            photo = bot.send_photo.await_args
            self.assertEqual(roles.accountant_id, photo.args[0])
            with Image.open(BytesIO(photo.args[1].input_file_content)) as image:
                self.assertEqual("PNG", image.format)
                self.assertGreater(image.height, image.width)
                self.assertNotEqual(image.getpixel((0, 0)), image.getpixel((0, image.height - 1)))
            bot.edit_message_caption.assert_awaited_once()
            edited = bot.edit_message_caption.await_args
            self.assertEqual(301, edited.kwargs["message_id"])
            caption = edited.kwargs["caption"]
            profile = edited.kwargs["caption_entities"]
            self.assertIn("Прислал в Telegram: @test201", caption)
            self.assertIn("Отправитель по чеку: Имя В Чеке", caption)
            self.assertIn("Взнос: 40000 ₸ · 12.2026", caption)
            self.assertIn("За кого взнос: @beneficiary", caption)
            store = SqliteBudgetStore(path)
            (case,) = store.snapshot()
            self.assertNotIn(case.payment.id, caption)
            self.assertEqual(case.payment.id, store.payment_for_message("telegram:202:301"))
            bot.send_message.assert_not_called()
            bot.copy_message.assert_not_called()

            decision = MagicMock(spec=Update)
            query = decision.callback_query
            query.message = MagicMock(spec=Message)
            query.message.chat_id = roles.accountant_id
            query.message.message_id = 301
            query.message.caption = caption
            query.message.caption_entities = tuple(profile)
            query.data = edited.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            query.id = "synthetic-yes"
            query.from_user.id = roles.accountant_id
            query.answer = AsyncMock()
            query.edit_message_caption = AsyncMock()
            query.edit_message_text = AsyncMock()
            bot.send_message.return_value.message_id = 401
            await with_allocation.handle_decision_button(decision, bot)
            bot.send_message.assert_awaited_once()
            self.assertEqual(201, bot.send_message.await_args.args[0])
            self.assertIn("Разнесение: согласовано", bot.send_message.await_args.args[1])
            query.edit_message_caption.assert_awaited_once()
            caption_progress = query.edit_message_caption.await_args.kwargs["caption"]
            self.assertIn("Результат: Получено", caption_progress)
            self.assertIn("Запись в журнале не проверена", caption_progress)
            self.assertEqual(
                tuple(profile), query.edit_message_caption.await_args.kwargs["caption_entities"]
            )
            query.edit_message_text.assert_not_called()

    async def test_plan_card_buttons_use_accountant_and_bound_payment(self) -> None:
        for answer in ("yes", "no"):
            with self.subTest(answer=answer), TemporaryDirectory() as directory:
                store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
                roles = BudgetRoles(202, 203, 204)
                budget = Budget(store, TestIds(), store, roles, frozenset({"space"}))
                paid = date(2026, 12, 2)
                submitter = "@resident" if answer == "yes" else "Участник 🐈"
                payer = "Банковское Имя Р." if answer == "yes" else None
                resident = BudgetTurn(201, "telegram:201:2", True, actor_label=submitter)
                case = budget.record_assertion(
                    resident, ReceiptEvidence(40_000, paid, "space", payer_label=payer)
                )
                proposal = BudgetTurn(201, "telegram:201:3", True, case.payment.id)
                budget.record_allocation(
                    proposal, (AllocationLine(Purpose.CONTRIBUTION, 40_000, paid.replace(day=1)),)
                )
                store.record_chat_message(201, 10, "user", "Это за декабрь.")
                model = ScriptedModel(Reply("Милый человек, 40 000 ₸ получены."))
                runtime = TelegramBudget(
                    budget,
                    store,
                    BudgetLoop(model, BUDGET_TOOLS),
                    TestReceiptReader(),
                    -100123,
                    roles.accountant_id,
                )
                bot = AsyncMock(spec=Bot)
                bot.send_message.return_value.chat_id = 202
                bot.send_message.return_value.message_id = 301
                await runtime._send_accountant_card(bot, case.payment.id)
                card = bot.send_message.await_args
                self.assertEqual(roles.accountant_id, card.args[0])
                self.assertIn(f"Прислал в Telegram: {submitter}", card.args[1])
                self.assertIn(f"Отправитель по чеку: {payer or 'не указан'}", card.args[1])
                (profile,) = card.kwargs["entities"]
                self.assertEqual("tg://user?id=201", profile.url)
                encoded = card.args[1].encode("utf-16-le")
                start = profile.offset * 2
                self.assertEqual(
                    submitter, encoded[start : start + profile.length * 2].decode("utf-16-le")
                )
                markup = card.kwargs["reply_markup"]
                yes, no = markup.inline_keyboard[0]
                self.assertEqual(("Да", "Нет"), (yes.text, no.text))
                await runtime._send_accountant_card(bot, case.payment.id)
                bot.send_message.assert_awaited_once()
                bot.copy_message.assert_not_called()

                update = MagicMock(spec=Update)
                query = update.callback_query
                query.message = MagicMock(spec=Message)
                query.message.chat_id = 202
                query.message.message_id = 301
                query.message.text = card.args[1]
                query.message.caption = None
                query.message.entities = (profile,)
                query.id = "button"
                query.data = yes.callback_data if answer == "yes" else no.callback_data
                query.answer = AsyncMock()
                query.edit_message_text = AsyncMock()
                query.from_user.id = 201
                await runtime.handle_decision_button(update, bot)
                self.assertEqual(40_000, store.get(case.payment.id).payment.plan_amount)
                query.from_user.id = 202
                for _ in range(2):
                    await runtime.handle_decision_button(update, bot)
                payment = store.get(case.payment.id).payment
                self.assertEqual(0, payment.plan_amount)
                self.assertEqual(40_000 if answer == "yes" else 0, payment.cash_amount)
                self.assertEqual(1 if answer == "yes" else 0, len(payment.factual_lines))
                self.assertEqual(2, len(payment.decisions))
                submitter_messages = [
                    call for call in bot.send_message.await_args_list if call.args[0] == 201
                ]
                if answer == "yes":
                    self.assertEqual(1, len(submitter_messages))
                    text = submitter_messages[0].args[1]
                    self.assertIn("Получено: 40 000 ₸", text)
                    self.assertIn("Разнесение: согласовано", text)
                    self.assertIn("Запись в журнале не проверена", text)
                    self.assertEqual([], model.requests)
                else:
                    self.assertEqual([], submitter_messages)
                    self.assertEqual([], model.requests)
                self.assertTrue(query.edit_message_text.await_args_list)
                for edit in query.edit_message_text.await_args_list:
                    self.assertEqual((profile,), edit.kwargs["entities"])

    async def test_legacy_long_card_sends_progress_without_an_overlong_caption(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            roles = BudgetRoles(202, 203, 204)
            budget = Budget(store, TestIds(), store, roles, frozenset({"space"}))
            claim = budget.record_assertion(
                BudgetTurn(201, "claim", True),
                ReceiptEvidence(40_000, date(2026, 12, 2), "space"),
            )
            store.bind_message("telegram:202:301", claim.payment.id)
            runtime = TelegramBudget(
                budget,
                store,
                BudgetLoop(ScriptedModel(), BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                roles.accountant_id,
            )
            update = MagicMock(spec=Update)
            query = update.callback_query
            query.message = MagicMock(spec=Message)
            query.message.chat_id = 202
            query.message.message_id = 301
            query.message.caption = "А" * 970
            query.from_user.id = 202
            query.id = "long-card-yes"
            query.data = f"budget:yes:{claim.confirmation_version()}"
            query.answer = AsyncMock()
            query.edit_message_reply_markup = AsyncMock()
            bot = AsyncMock(spec=Bot)
            bot.send_message.return_value.message_id = 401

            await runtime.handle_decision_button(update, bot)

            query.edit_message_caption.assert_not_called()
            query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
            accountant_reply = bot.send_message.await_args_list[0].kwargs
            self.assertEqual(202, accountant_reply["chat_id"])
            self.assertIn("Разнесение: нужно уточнить", accountant_reply["text"])
            self.assertEqual(40_000, store.get(claim.payment.id).payment.cash_amount)

    async def test_explicit_case_lookup_checks_journal_without_changing_receipt(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            roles = BudgetRoles(202, 203, 204)
            budget = Budget(store, TestIds(), store, roles, frozenset({"space"}))
            paid = date(2026, 12, 2)
            claim = budget.record_assertion(
                BudgetTurn(201, "claim", True), ReceiptEvidence(40_000, paid, "space")
            )
            payment_id = claim.payment.id
            accountant = BudgetTurn(202, "allocate", payment_id=payment_id)
            budget.record_allocation(
                accountant,
                (AllocationLine(Purpose.CONTRIBUTION, 40_000, paid.replace(day=1), "201"),),
            )
            budget.confirm_receipts(BudgetTurn(202, "confirm"), (payment_id,))
            saved = store.get(payment_id)
            checker = MagicMock(side_effect=[False, True, OSError("offline")])
            model = ScriptedModel()
            runtime = TelegramBudget(
                budget,
                store,
                BudgetLoop(model, BUDGET_TOOLS),
                TestReceiptReader(),
                -100123,
                202,
                journal_has_payment=checker,
            )
            bot = AsyncMock(spec=Bot)
            for i, label in enumerate(
                (
                    "Строки «Факт» пока не найдены",
                    "Строки «Факт» найдены",
                    "Не удалось проверить журнал",
                )
            ):
                lookup = private_update(10 + i, "/budget_case", actor=202)
                await runtime.select_case(lookup, bot, payment_id)
                reply = lookup.message.reply_text.await_args.args[0]
                self.assertIn("Получено: 40 000 ₸", reply)
                self.assertIn("Разнесение: согласовано", reply)
                self.assertIn(label, reply)
                self.assertEqual(saved, store.get(payment_id))
            forbidden = private_update(15, "/budget_case", actor=201)
            await runtime.select_case(forbidden, bot, payment_id)
            self.assertEqual(3, checker.call_count)
            self.assertEqual([], model.requests)
            self.assertFalse(store.confirmation_notice_claimed(payment_id))

    async def test_contribution_post_waits_for_matching_factual_sheet_rows(self) -> None:
        with TemporaryDirectory() as directory:
            store = SqliteBudgetStore(Path(directory) / "budget.sqlite")
            roles = BudgetRoles(202, 203, 204)
            budget = Budget(store, TestIds(), store, roles, frozenset({"space"}))
            paid = date(2026, 12, 2)
            month = paid.replace(day=1)
            case = budget.record_assertion(
                BudgetTurn(201, "original-receipt", True),
                ReceiptEvidence(30_000, paid, "space"),
            )
            payment_id = case.payment.id
            accountant = BudgetTurn(202, "confirm", payment_id=payment_id)
            budget.record_allocation(
                accountant,
                (
                    AllocationLine(Purpose.CONTRIBUTION, 25_000, month, "205"),
                    AllocationLine(Purpose.DONATION, 5_000),
                ),
            )
            notes = (
                payment_row_note(payment_id, 0, 25_000, month, Purpose.CONTRIBUTION),
                payment_row_note(payment_id, 1, 5_000, month, Purpose.DONATION),
            )
            exported = False

            def read(request: object) -> dict[str, object]:
                return {
                    "sheets": [
                        {
                            "data": [
                                {
                                    "startColumn": 1,
                                    "rowData": [
                                        {
                                            "values": [
                                                {
                                                    "effectiveValue": {
                                                        "stringValue": "Текущий баланс"
                                                    }
                                                },
                                                {},
                                                {"effectiveValue": {"numberValue": 125_000.25}},
                                            ]
                                        }
                                    ],
                                },
                                {
                                    "startColumn": 7,
                                    "rowData": [
                                        {
                                            "values": [
                                                {
                                                    "note": note,
                                                    "effectiveValue": {"stringValue": status},
                                                }
                                            ]
                                        }
                                        for note, status in zip(
                                            notes,
                                            ("Факт", "Факт" if exported else "План"),
                                            strict=True,
                                        )
                                    ],
                                },
                            ]
                        }
                    ]
                }

            model = ScriptedModel(Reply("Домовой пляшет и благодарит!"))
            reader = GoogleSheetsJournalReader("synthetic", lambda: "test", read=read)
            posts = ContributionPosts(
                store, BudgetLoop(model, BUDGET_TOOLS), -100123, reader.published_payments
            )
            bot = AsyncMock(spec=Bot)
            bot.get_chat_member.return_value.status = "member"
            bot.get_chat_member.return_value.user.username = "resident"
            bot.send_message.return_value.message_id = 812
            posts.queue(store.get(payment_id))
            await posts.deliver(bot)
            bot.send_message.assert_not_called()
            confirmed = budget.decide_from_plan_card(
                accountant, received=True, version=store.get(payment_id).confirmation_version()
            )
            posts.queue(confirmed)
            await posts.deliver(bot)
            bot.send_message.assert_not_called()
            self.assertEqual([], model.requests)
            exported = True
            await posts.deliver(bot)
            await posts.deliver(bot)
            bot.send_message.assert_awaited_once()
            sent = bot.send_message.await_args
            self.assertEqual(-100123, sent.args[0])
            self.assertIn("Взнос зачтён: @resident. Спасибо за поддержку", sent.args[1])
            self.assertIn("30 000 ₸", sent.args[1])
            self.assertIn("125 000,25 ₸", sent.args[1])
            self.assertIn("Домовой пляшет", sent.args[1])
            bot.get_chat_member.assert_awaited_once_with(-100123, 205)
            mention = sent.kwargs["entities"][0]
            self.assertEqual("tg://user?id=205", mention.url)
            self.assertEqual(
                "@resident", sent.args[1][mention.offset : mention.offset + mention.length]
            )
