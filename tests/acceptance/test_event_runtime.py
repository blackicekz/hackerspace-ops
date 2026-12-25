import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from hackerspace_agent.infrastructure.bootstrap import build_application
from hackerspace_agent.infrastructure.config import EventConfig, load_event_config
from hackerspace_agent.infrastructure.event_dialogue_store import EventDialogueStore
from hackerspace_agent.infrastructure.event_intake import TelegramEventIntake
from hackerspace_backend.adapters.event_sqlite import SqliteEventProposalStore
from hackerspace_backend.application.event_store import PublicationStatus
from hackerspace_backend.application.prepare_event import EventDraftForbidden, PrepareEvent
from hackerspace_backend.domain.event_proposal import EventPreview, Participation, PublicEvent
from telegram import Message, Update
from telegram.error import NetworkError
from telegram.ext import Application


class EventRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_draft_creation_requires_verified_residency_in_backend_and_telegram(self) -> None:
        with TemporaryDirectory() as directory:
            database = Path(directory) / "events.sqlite"
            store = SqliteEventProposalStore(database)
            prepare = PrepareEvent(store)
            with self.assertRaises(EventDraftForbidden):
                prepare.start("forbidden", "701", verified_resident=False)
            self.assertIsNone(store.get("forbidden"))
            self.assertEqual(
                "701", prepare.start("direct", "701", verified_resident=True).author_id
            )
            self.assertIsNotNone(store.get("direct"))

            bot = AsyncMock()
            bot.get_chat_member.side_effect = [
                MagicMock(status="left"),
                NetworkError("offline"),
                MagicMock(status="member"),
            ]
            message = MagicMock(
                spec=Message, chat_id=701, from_user=MagicMock(id=701, is_bot=False)
            )
            message.reply_text = AsyncMock()
            intake = TelegramEventIntake(
                prepare,
                MagicMock(),
                MagicMock(),
                AsyncMock(),
                -123,
                datetime.now,
                EventDialogueStore(database),
            )
            with (
                patch.object(intake, "_advance", new_callable=AsyncMock) as advance,
                patch(
                    "hackerspace_agent.infrastructure.event_intake.uuid4",
                    return_value=MagicMock(hex="telegram-draft"),
                ),
            ):
                for _ in range(2):
                    await intake.start(message, bot, "Организую встречу")
                    self.assertIsNone(store.get("telegram-draft"))
                advance.assert_not_awaited()
                self.assertEqual(2, message.reply_text.await_count)
                await intake.start(message, bot, "Организую встречу")
                advance.assert_awaited_once()
            draft = store.get("telegram-draft")
            assert draft is not None
            self.assertEqual("701", draft.draft.author_id)
            self.assertEqual(PublicationStatus.DRAFT, draft.status)
            self.assertFalse(draft.draft.author_approved)

    def test_publication_handlers_are_registered_only_when_enabled(self) -> None:
        token = "123456:test-token"

        def commands(application: Application[Any, Any, Any, Any, Any, Any]) -> set[str]:
            return {
                command
                for handler in application.handlers[0]
                for command in getattr(handler, "commands", ())
            }

        self.assertIsNone(load_event_config({}))
        self.assertTrue({"event", "events"}.isdisjoint(commands(build_application(token, -123))))
        with TemporaryDirectory() as directory:
            database = Path(directory) / "events.sqlite"
            config = configured_events(database)
            with patch(
                "hackerspace_agent.infrastructure.event_runtime.GoogleServiceAccountToken"
            ) as calendar_token:
                application = build_application(token, -123, event_config=config)
            self.assertTrue({"event", "events"}.issubset(commands(application)))
            self.assertTrue(database.is_file())
            calendar_token.assert_called_once_with(
                Path("/unused/key.json"), "https://www.googleapis.com/auth/calendar.events"
            )

    async def test_private_text_without_event_intent_reaches_budget(self) -> None:
        budget = AsyncMock()
        intake = MagicMock()
        intake.matches.return_value = False
        intake.route_private = AsyncMock(return_value=False)
        app = build_application("123456:test-token", -123, budget=budget, event_intake=intake)
        bot = MagicMock()
        update = Update.de_json(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 0,
                    "text": "Я отдал Николаю 40000 наличными",
                    "chat": {"id": 999, "type": "private"},
                    "from": {"id": 999, "first_name": "Resident", "is_bot": False},
                },
            },
            bot,
        )
        assert update is not None
        handler = next(handler for handler in app.handlers[0] if handler.check_update(update))
        await handler.callback(update, MagicMock(bot=bot))
        intake.route_private.assert_awaited_once_with(update.message, bot)
        budget.handle.assert_awaited_once_with(update, bot)

    async def test_public_lookup_uses_confirmed_occurrences_in_a_different_chat(self) -> None:
        with TemporaryDirectory() as directory:
            database = Path(directory) / "events.sqlite"
            config = configured_events(database)
            with patch("hackerspace_agent.infrastructure.event_runtime.GoogleServiceAccountToken"):
                application = build_application("123456:test-token", -123, event_config=config)

            store = SqliteEventProposalStore(database)
            prepare = PrepareEvent(store)
            start = datetime.fromisoformat("2099-12-18T19:00:00+05:00")
            event = PublicEvent(
                "Открытая встреча",
                "Описание",
                start,
                start + timedelta(hours=2),
                "Митапхана",
                None,
                None,
                participation=Participation.FREE,
                weekly_count=3,
            )
            for key, title in (("confirmed", event.title), ("draft", "ЧАСТНЫЙ ЧЕРНОВИК")):
                draft = prepare.start(key, "701", verified_resident=True)
                prepare.set_preview(
                    key,
                    "701",
                    draft.revision,
                    EventPreview(replace(event, title=title), "main", title, "cover"),
                )
            current = store.get("confirmed")
            assert current is not None
            moved = replace(event.meetings("confirmed")[1][1], venue="Холл")
            self.assertTrue(
                store.save(
                    replace(
                        current,
                        status=PublicationStatus.PUBLISHED,
                        calendar_ref="internal-calendar-ref",
                        series_overrides={0: None, 1: moved},
                    ),
                    expected=current,
                )
            )
            bot = MagicMock(username="blackice_test_bot")

            async def dispatch(chat_id: int, chat_type: str, text: str) -> list[str]:
                update = Update.de_json(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "date": 0,
                            "text": text,
                            "chat": {"id": chat_id, "type": chat_type},
                            "from": {"id": 999, "first_name": "Visitor", "is_bot": False},
                        },
                    },
                    bot,
                )
                assert update is not None
                with patch.object(Message, "reply_text", new_callable=AsyncMock) as reply:
                    for handler in application.handlers[0]:
                        if handler.check_update(update):
                            await handler.callback(update, MagicMock(bot=bot))
                            break
                    return [call.args[0] for call in reply.await_args_list]

            self.assertEqual([], await dispatch(-100123, "supergroup", "Какие события?"))
            self.assertEqual(
                [], await dispatch(-100789, "supergroup", "@blackice_test_bot Какие события?")
            )
            replies = await dispatch(-100123, "supergroup", "@blackice_test_bot Какие события?")
            self.assertEqual(1, len(replies))
            reply = replies[0]
            self.assertIn("25.12 19:00 · Открытая встреча\nХолл · Бесплатно", reply)
            self.assertIn("01.01 19:00", reply)
            for hidden in ("18.12", "ЧАСТНЫЙ", "internal-calendar-ref"):
                self.assertNotIn(hidden, reply)
            self.assertEqual(replies, await dispatch(999, "private", "Какие события?"))


def configured_events(database: Path) -> EventConfig:
    config = load_event_config(
        {
            "HACKERSPACE_EVENT_PUBLICATION_ENABLED": "1",
            "HACKERSPACE_RESIDENT_CHAT_ID": "-100123",
            "HACKERSPACE_EVENT_MAIN_ADMIN_ID": "702",
            "HACKERSPACE_EVENT_MAIN_CHANNEL_ID": "-100456",
            "HACKERSPACE_EVENT_CALENDAR_ID": "staging@example.invalid",
            "HACKERSPACE_EVENT_CALENDAR_KEY_FILE": "/unused/key.json",
            "HACKERSPACE_EVENT_DB": str(database),
            "HACKERSPACE_EVENT_POSTER_CLI": "/unused/poster.js",
            "HACKERSPACE_CODEX_CREDENTIAL_CACHE": "/unused/cache.json",
            "HACKERSPACE_CODEX_ACCOUNT_ID": "fixture",
        }
    )
    assert config is not None
    return config
