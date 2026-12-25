import asyncio
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from hackerspace_agent.infrastructure.bootstrap import build_application
from hackerspace_agent.infrastructure.event_amendment_telegram import TelegramEventAmendments
from hackerspace_agent.infrastructure.event_dialogue_store import EventDialogueStore, IntakeDraft
from hackerspace_agent.infrastructure.event_intake import TelegramEventIntake
from hackerspace_agent.infrastructure.event_telegram import TelegramEventApproval
from hackerspace_backend.adapters.event_sqlite import SqliteEventProposalStore
from hackerspace_backend.application.apply_event_amendment import (
    ApplyEventAmendment,
    CalendarAmendmentRejected,
)
from hackerspace_backend.application.event_store import (
    CalendarClaim,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.application.prepare_event_amendment import PrepareEventAmendment
from hackerspace_backend.application.publish_event import PublishEvent
from hackerspace_backend.application.read_public_event import ReadPublicEvent, upcoming_events
from hackerspace_backend.domain.event_amendment import AmendmentKind, EventAmendment
from hackerspace_backend.domain.event_proposal import EventPreview, PublicEvent
from telegram import Update


class EventPublicationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        fixture = Path("tests/fixtures/events/paid-meetup.json")
        self.fixture: dict[str, Any] = json.loads(fixture.read_text())
        setup = self.fixture["setup"]
        self.now = datetime.fromisoformat(setup["now"])
        self.calendar = AsyncMock()
        self.calendar.find.return_value = None
        self.announcements = AsyncMock()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "events.sqlite"
        self.store = SqliteEventProposalStore(self.database)
        self.publish = PublishEvent(
            self.calendar,
            self.announcements,
            {"main": setup["channel_admin_id"]},
            lambda: self.now,
            self.store,
        )
        event = PublicEvent(
            "Знакомство с электроникой",
            "Собираем простую схему",
            datetime.fromisoformat("2026-12-17T19:00:00+05:00"),
            datetime.fromisoformat("2026-12-17T21:00:00+05:00"),
            "hall",
            4000,
            "оплата на входе",
            "организатор митапа",
        )
        self.prepare = PrepareEvent(self.store)
        draft = self.prepare.start("event-1", setup["resident_id"], verified_resident=True)
        self.draft = self.prepare.set_preview(
            draft.proposal_id,
            draft.author_id,
            draft.revision,
            EventPreview(event, "main", "Митап 17 декабря", "cover-17"),
        )
        self.selected_event = replace(
            event,
            starts_at=datetime.fromisoformat("2026-12-18T19:00:00+05:00"),
            ends_at=datetime.fromisoformat("2026-12-18T21:00:00+05:00"),
        )
        self.draft = self.prepare.set_preview(
            self.draft.proposal_id,
            self.draft.author_id,
            self.draft.revision,
            EventPreview(self.selected_event, "main", "Митап 18 декабря", "cover-18"),
        )
        self.reviewed = self.prepare.approve_preview("event-1", setup["resident_id"], 2)

    async def test_competing_approvals_share_a_single_reservation(self) -> None:
        preview = self.reviewed.preview
        assert preview is not None
        self.prepare.start("event-2", "704", verified_resident=True)
        self.prepare.set_preview("event-2", "704", 0, preview)
        self.prepare.approve_preview("event-2", "704", 1)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def create(*_: object) -> str:
            entered.set()
            await release.wait()
            return "calendar-1"

        self.calendar.create.side_effect = create
        self.announcements.send.return_value = "post-1"
        first = asyncio.create_task(self.publish.execute("event-1", "702", 2))
        try:
            await entered.wait()
            second = await self.publish.execute("event-2", "702", 1)
            self.assertTrue(second.venue_busy)
        finally:
            release.set()
            completed = await first
        self.assertEqual("post-1", completed.post_ref)
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_calendar_acknowledgement_precedes_one_announcement(self) -> None:
        effects: list[str] = []

        async def create(event_id: str, event: PublicEvent) -> str:
            self.assertEqual("event-1", event_id)
            self.assertEqual(self.selected_event, event)
            effects.extend(("calendar_create", "calendar_confirmed"))
            return "calendar-event-1"

        async def send(channel: str, caption: str, cover_ref: str) -> str:
            self.assertEqual(
                ("main", "Митап 18 декабря", "cover-18"), (channel, caption, cover_ref)
            )
            effects.append("announcement_send")
            return "post-1"

        self.calendar.create.side_effect = create
        self.announcements.send.side_effect = send
        result = await self.publish.execute("event-1", "702", 2)

        self.assertEqual(self.fixture["evaluator_only"]["recorded_boundaries"], effects)
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()
        self.assertEqual(("calendar-event-1", "post-1"), (result.calendar_ref, result.post_ref))

    async def test_no_announcement_without_confirmed_calendar_or_correct_approval(self) -> None:
        for draft, actor, revision in (
            (self.draft, "702", 2),
            (self.reviewed, "703", 2),
            (self.reviewed, "702", 1),
        ):
            with self.subTest(actor=actor, revision=revision), self.assertRaises(ValueError):
                stored = self.store.get("event-1")
                self.assertTrue(self.store.save(StoredEventProposal(draft), expected=stored))
                await self.publish.execute("event-1", actor, revision)
        self.calendar.create.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

        self.calendar.create.return_value = None
        result = await self.publish.execute("event-1", "702", 2)
        self.assertIsNone(result.calendar_ref)
        self.assertIsNone(result.post_ref)
        self.assertTrue(result.pending)
        self.announcements.send.assert_not_awaited()

    async def test_missing_calendar_acknowledgement_is_reconciled_after_restart(self) -> None:
        self.calendar.create.return_value = None
        self.announcements.send.return_value = "post-1"
        initial = await self.publish.execute("event-1", "702", 2)
        self.assertTrue(initial.pending)

        reopened = PublishEvent(
            self.calendar,
            self.announcements,
            {"main": "702"},
            lambda: self.now,
            SqliteEventProposalStore(self.database),
        )
        missing = await reopened.execute("event-1", "702", 2)
        self.assertTrue(missing.pending)
        self.announcements.send.assert_not_awaited()

        self.calendar.find.return_value = "calendar-event-1"
        reconciled = await reopened.execute("event-1", "702", 2)
        self.assertEqual(
            ("calendar-event-1", "post-1"), (reconciled.calendar_ref, reconciled.post_ref)
        )
        duplicate = await reopened.execute("event-1", "702", 2)
        self.assertEqual(reconciled, duplicate)
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_telegram_cancellation_requires_author_and_admin_and_posts_notice(self) -> None:
        await self._telegram_amendment(move=False)

    async def test_telegram_move_keeps_followup_context_and_reopens_management(self) -> None:
        await self._telegram_amendment(move=True)

    async def test_telegram_return_passes_feedback_into_new_amendment(self) -> None:
        await self._telegram_amendment(move=True, return_for_edits=True)

    async def test_telegram_can_cancel_one_published_series_date_after_the_first(self) -> None:
        await self._telegram_amendment(move=False, series="published")

    async def test_telegram_previews_replacement_cover_for_unpublished_series(self) -> None:
        await self._telegram_amendment(move=False, series="scheduled")

    async def test_telegram_reports_calendar_to_author_while_publication_is_pending(self) -> None:
        await self._telegram_amendment(move=False, post_pending=True)

    async def test_telegram_recovers_author_notice_after_scheduled_post(self) -> None:
        await self._telegram_amendment(move=False, recover_scheduled=True)

    async def test_telegram_author_withdraws_and_invalidates_admin_card(self) -> None:
        await self._telegram_amendment(move=False, withdraw=True)

    async def _telegram_amendment(
        self,
        *,
        move: bool,
        return_for_edits: bool = False,
        series: str | None = None,
        post_pending: bool = False,
        recover_scheduled: bool = False,
        withdraw: bool = False,
    ) -> None:
        self.calendar.create.return_value = "calendar-1"
        self.announcements.send.return_value = None if post_pending else "post-1"
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        series_event = None
        if series is not None:
            series_event = await self._create_series_for_amendment(
                planned if series == "scheduled" else None,
                caption="x" * 1020 if series == "published" else None,
            )
            if series == "published":
                self.now = series_event.ends_at
        calendar_changes = AsyncMock()
        calendar_changes.apply.return_value = True
        calendar_changes.reconcile.return_value = True
        channel = AsyncMock()
        channel.mark.return_value = True
        channel.send_notice.return_value = "notice-1"
        replies = EventDialogueStore(self.database)
        if series == "scheduled":
            replies.save(701, 9, IntakeDraft("series", 0, {"cover_photo_id": "old-photo"}))
            replies.save(
                701,
                10,
                IntakeDraft(
                    "series", 1, {"cover_photo_id": "series-photo", "cover_date_color": "green"}
                ),
            )
        extractor = AsyncMock()
        extractor.amendment.return_value = {
            "kind": "cancel",
            "scope": "selected",
            "starts_at": None,
            "ends_at": None,
            "venue": None,
            "venue_code": None,
        }
        if move:
            extractor.amendment.side_effect = [
                {"kind": "unclear", "scope": "selected"},
                {"kind": "move", "scope": "selected", "starts_at": "2026-12-19T20:00:00+05:00"},
                {"kind": "move", "scope": "selected", "starts_at": "2026-12-19T21:00:00+05:00"},
            ]
        decision = {"action": "publish_now", "publish_at": None}
        extractor.admin_decision.return_value = decision
        if return_for_edits:
            extractor.admin_decision.side_effect = [{"action": "return"}, decision]
        render = AsyncMock()
        amendments = TelegramEventAmendments(
            PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now),
            ApplyEventAmendment(
                self.store, calendar_changes, {"main": "702"}, lambda: self.now, channel
            ),
            extractor,
            render,
            lambda event, channel: event.title,
            {"main": 702},
            replies,
            lambda: self.now,
            self.publish,
        )
        events = TelegramEventApproval(
            self.prepare, self.publish, {"main": 702}, replies, amendments
        )
        intake = TelegramEventIntake(
            self.prepare, events, extractor, render, -100123, lambda: self.now, replies
        )
        app = build_application("123456:test-token", -100123, events=events, event_intake=intake)
        bot = AsyncMock()
        bot.get_file.return_value.download_as_bytearray.return_value = bytearray(b"series-image")
        message_number = 10

        async def send(*args: Any, **kwargs: Any) -> Any:
            nonlocal message_number
            message_number += 1
            chat_id = args[0] if args else kwargs["chat_id"]
            return MagicMock(chat_id=chat_id, message_id=message_number)

        bot.send_message.side_effect = send

        if recover_scheduled:
            self.calendar.find.return_value = "calendar-1"
            await self.publish.execute("event-1", "702", 2, publish_at=planned)
            self.now = planned
            completed = await self.publish.publish_due()
            self.assertEqual("post-1", completed[0][1].post_ref)
            bot.send_message.assert_not_awaited()

            reopened = PublishEvent(
                self.calendar,
                self.announcements,
                {"main": "702"},
                lambda: self.now,
                SqliteEventProposalStore(self.database),
            )
            event_handler = TelegramEventApproval(
                self.prepare, reopened, {"main": 702}, replies, amendments
            )
            await event_handler.recover_scheduled_notices(bot)
            await event_handler.recover_scheduled_notices(bot)
            bot.send_message.assert_awaited_once()
            self.assertEqual(701, bot.send_message.await_args.args[0])
            self.assertIn("Пост: post-1", bot.send_message.await_args.args[1])
            self.announcements.send.assert_awaited_once()
            return

        async def photo(*args: Any, **kwargs: Any) -> Any:
            nonlocal message_number
            message_number += 1
            chat_id = args[0] if args else kwargs["chat_id"]
            return MagicMock(
                chat_id=chat_id, message_id=message_number, photo=[MagicMock(file_id="new-cover")]
            )

        bot.send_photo.side_effect = photo

        def message(chat: int, index: int, sender: int) -> dict[str, Any]:
            return {
                "date": 0,
                "message_id": index,
                "chat": {"id": chat, "type": "private"},
                "from": {"id": sender, "is_bot": sender == 99, "first_name": "Fixture"},
            }

        async def dispatch(raw: dict[str, Any]) -> None:
            update = Update.de_json({"update_id": message_number, **raw}, bot)
            assert update is not None
            handler = next(h for h in app.handlers[0] if h.check_update(update))
            await handler.callback(update, MagicMock(bot=bot))

        async def click(actor: int, data: str) -> None:
            await dispatch(
                {
                    "callback_query": {
                        "id": "fixture",
                        "chat_instance": "fixture",
                        "data": data,
                        "from": message(actor, message_number + 1, actor)["from"],
                        "message": message(actor, message_number, 99),
                    }
                }
            )

        def button(*, photo_card: bool = False) -> str:
            calls = (
                bot.send_photo.await_args_list if photo_card else bot.send_message.await_args_list
            )
            call = next(call for call in reversed(calls) if "reply_markup" in call.kwargs)
            return str(call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)

        event_id = "series" if series is not None else "event-1"
        revision = 1 if series is not None else 2
        if withdraw:
            await click(703, f"event:withdraw:{event_id}:{revision}")
            await click(701, f"event:withdraw:{event_id}:{revision - 1}")
            current = self.store.get(event_id)
            assert current is not None
            self.assertEqual(PublicationStatus.DRAFT, current.status)

            await click(701, f"event:withdraw:{event_id}:{revision}")
            self.assertEqual("Заявка отозвана.", bot.send_message.await_args.args[1])
            await click(702, f"event:admin:{event_id}:{revision}")
            self.assertIn("недоступно", bot.send_message.await_args.args[1])
            current = SqliteEventProposalStore(self.database).get(event_id)
            assert current is not None
            self.assertEqual(PublicationStatus.WITHDRAWN, current.status)
            self.calendar.create.assert_not_awaited()
            self.announcements.send.assert_not_awaited()
            return

        await click(702, f"event:admin:{event_id}:{revision}")
        if post_pending:
            await click(702, f"event:admin:{event_id}:{revision}")
            notices = [
                call.args[1] for call in bot.send_message.await_args_list if call.args[0] == 701
            ]
            self.assertEqual(1, len(notices))
            self.assertIn("Календарь: calendar-1", notices[0])
            self.assertIn("Публикация в канале ещё не подтверждена", notices[0])
            self.announcements.send.assert_awaited_once()
            return
        await click(701, button())
        if series is not None:
            markup = bot.send_message.await_args.kwargs["reply_markup"]
            choices = {str(row[0].callback_data): row[0].text for row in markup.inline_keyboard}
            self.assertIn("25.12.2026", choices["event:ms:series:1-1"])
            if series == "published":
                self.assertNotIn("event:ms:series:1-0", choices)
            await click(701, "event:ms:series:1-1")
        held = self.store.get(event_id)
        assert held is not None
        self.assertIsNotNone(held.amendment_draft_id)
        author_prompt = message_number
        if series is not None:
            await click(701, "event:ms:series:1-2")
            self.assertIn("По другой дате уже открыта заявка", bot.send_message.await_args.args[1])
        if series == "published":
            selected = extractor.amendment.return_value
            extractor.amendment.return_value = selected | {"scope": "series"}
            await dispatch(
                {
                    "message": message(701, message_number + 1, 701)
                    | {
                        "text": "Отмени всю серию",
                        "reply_to_message": message(701, author_prompt, 99),
                    }
                }
            )
            self.assertIn("только выбранную встречу", bot.send_message.await_args.args[1])
            unchanged = self.store.get(event_id)
            assert unchanged is not None
            self.assertIsNone(unchanged.pending_amendment)
            calendar_changes.apply.assert_not_awaited()
            extractor.amendment.return_value = selected
        await dispatch(
            {
                "message": message(701, message_number + 1, 701)
                | {
                    "text": "Перенеси на 19 декабря" if move else "Отмени встречу",
                    "reply_to_message": message(701, author_prompt, 99),
                }
            }
        )
        if move:
            await dispatch(
                {
                    "message": message(701, message_number + 1, 701)
                    | {
                        "text": "На 20:00",
                        "reply_to_message": message(701, message_number, 99),
                    }
                }
            )
            assert extractor.amendment.await_args is not None
            self.assertEqual(
                "Перенеси на 19 декабря\nНа 20:00", extractor.amendment.await_args.args[0]
            )
        use_photo = series == "scheduled"
        if series == "scheduled":
            caption = bot.send_photo.await_args.kwargs["caption"]
            self.assertIn("Новый анонс серии", caption)
            self.assertIn("01.01.2027", caption)
            bot.get_file.assert_awaited_once_with("series-photo")
            assert render.await_args is not None
            self.assertEqual(("green", b"series-image", "main", None), render.await_args.args[1:])
        await click(701, button(photo_card=use_photo))
        admin_review_message = message_number - 1
        calendar_changes.apply.assert_not_awaited()
        await click(703, button(photo_card=use_photo))
        calendar_changes.apply.assert_not_awaited()
        if return_for_edits:
            old_admin_button = button()
            await dispatch(
                {
                    "message": message(702, message_number + 1, 702)
                    | {
                        "text": "Верни на доработку, поправьте время.",
                        "reply_to_message": message(702, admin_review_message, 99),
                    }
                }
            )
            author_prompt = message_number - 1
            await click(702, old_admin_button)
            calendar_changes.apply.assert_not_awaited()
            await dispatch(
                {
                    "message": message(701, message_number + 1, 701)
                    | {
                        "text": "На 21:00",
                        "reply_to_message": message(701, author_prompt, 99),
                    }
                }
            )
            assert extractor.amendment.await_args is not None
            self.assertIn(
                "Замечания админа: Верни на доработку", extractor.amendment.await_args.args[0]
            )
            await click(701, button())
            admin_review_message = message_number - 1
        await dispatch(
            {
                "message": message(702, message_number + 1, 702)
                | {
                    "text": "Одобряю, применяй сразу.",
                    "reply_to_message": message(702, admin_review_message, 99),
                }
            }
        )
        calendar_changes.apply.assert_awaited_once()
        if series == "scheduled":
            channel.mark.assert_not_awaited()
            channel.send_notice.assert_not_awaited()
            self.now = planned
            self.calendar.find.side_effect = ["one", "three"]
            due = await self.publish.publish_due()
            self.assertEqual("series-post", due[0][1].post_ref)
            new_caption = self.announcements.send.await_args.args[1]
            self.assertIn("01.01.2027", new_caption)
            self.assertNotIn("25.12.2026", new_caption)
            self.assertEqual("new-cover", self.announcements.send.await_args.args[2])
        else:
            channel.mark.assert_awaited_once()
            channel.send_notice.assert_awaited_once()
        saved = self.store.get(event_id)
        assert saved is not None
        if series is not None:
            self.assertEqual(PublicationStatus.PUBLISHED, saved.status)
            self.assertEqual({1: None}, saved.series_overrides)
            assert series_event is not None
            arguments = calendar_changes.apply.await_args.args
            self.assertEqual("two", arguments[0])
            self.assertEqual(series_event.meetings("series")[1][1], arguments[2])
            if series == "published":
                marked = channel.mark.await_args.args[2]
                self.assertIn("Отменено: 25.12.2026", marked)
                self.assertLess(len(marked), 1024)
                self.assertNotIn("x" * 1020, marked)
            return
        self.assertEqual(
            PublicationStatus.PUBLISHED if move else PublicationStatus.CANCELLED, saved.status
        )
        self.assertEqual("notice-1", saved.last_notice_ref)
        if move:
            self.assertEqual("event:change:event-1:3", button())
            await click(701, button())
            next_draft = self.store.get("event-1")
            assert next_draft is not None
            self.assertIsNotNone(next_draft.amendment_draft_id)

    async def test_move_reserves_both_slots_until_calendar_confirms_after_restart(self) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        await self.publish.execute("event-1", "702", 2, publish_at=planned)
        preview = self.reviewed.preview
        assert preview is not None
        replacement = replace(preview, event=replace(preview.event, venue="Митапхана"))
        package = EventAmendment("move-1", "event-1", 2, AmendmentKind.MOVE, replacement)
        preparation = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        preparation.hold(package, "701")
        calendar_changes = AsyncMock()
        calendar_changes.apply.return_value = False
        calendar_changes.reconcile.return_value = True
        apply = ApplyEventAmendment(self.store, calendar_changes, {"main": "702"}, lambda: self.now)
        with self.assertRaisesRegex(ValueError, "author approval"):
            await apply.execute("event-1", "move-1", "702")
        preparation.approve_author(package, "701")
        with self.assertRaisesRegex(ValueError, "selected channel admin"):
            await apply.execute("event-1", "move-1", "703")

        async def contestant(event_id: str, place: EventPreview) -> bool:
            self.prepare.start(event_id, "701", verified_resident=True)
            self.prepare.set_preview(event_id, "701", 0, place)
            self.prepare.approve_preview(event_id, "701", 1)
            return (await self.publish.execute(event_id, "702", 1, publish_at=planned)).venue_busy

        self.assertTrue(
            (await apply.execute("event-1", "move-1", "702")).amendment_calendar_pending
        )
        self.assertTrue(await contestant("old-slot", preview))
        self.assertTrue(await contestant("new-slot", replacement))
        reopened = ApplyEventAmendment(
            SqliteEventProposalStore(self.database),
            calendar_changes,
            {"main": "702"},
            lambda: self.now,
        )
        applied = await reopened.execute("event-1", "move-1", "702")
        self.assertEqual(
            (3, replacement, planned),
            (applied.draft.revision, applied.draft.preview, applied.publish_at),
        )
        self.assertIsNone(applied.pending_amendment)
        self.assertFalse(await contestant("old-slot-released", preview))
        self.assertTrue(await contestant("new-slot-still-held", replacement))
        calendar_changes.apply.assert_awaited_once()
        calendar_changes.reconcile.assert_awaited_once()
        self.announcements.send.assert_not_awaited()

    async def test_calendar_rejection_releases_only_the_provisional_slot(self) -> None:
        publication_time = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        await self.publish.execute("event-1", "702", 2, publish_at=publication_time)
        preview = self.reviewed.preview
        assert preview is not None
        replacement = replace(preview, event=replace(preview.event, venue="Митапхана"))
        package = EventAmendment("move-1", "event-1", 2, AmendmentKind.MOVE, replacement)
        prepare = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        prepare.hold(package, "701")
        prepare.approve_author(package, "701")
        calendar_changes = AsyncMock()
        calendar_changes.apply.side_effect = CalendarAmendmentRejected("stale Calendar version")
        apply = ApplyEventAmendment(self.store, calendar_changes, {"main": "702"}, lambda: self.now)

        with self.assertRaises(CalendarAmendmentRejected):
            await apply.execute("event-1", "move-1", "702")
        current = self.store.get("event-1")
        assert current is not None
        self.assertEqual(package, current.pending_amendment)
        self.assertFalse(current.amendment_author_approved)
        self.assertFalse(current.amendment_calendar_pending)
        for case_id, candidate, expected_busy in (
            ("old", preview, True),
            ("new", replacement, False),
        ):
            self.prepare.start(case_id, "701", verified_resident=True)
            self.prepare.set_preview(case_id, "701", 0, candidate)
            self.prepare.approve_preview(case_id, "701", 1)
            outcome = await self.publish.execute(case_id, "702", 1, publish_at=publication_time)
            self.assertEqual(expected_busy, outcome.venue_busy)

    async def test_published_cancellation_retries_post_edit_without_repeating_calendar(
        self,
    ) -> None:
        self.calendar.create.return_value = "calendar-1"
        self.announcements.send.return_value = "post-1"
        await self.publish.execute("event-1", "702", 2)
        package = EventAmendment(
            "cancel-1",
            "event-1",
            2,
            AmendmentKind.CANCEL,
            original_post_caption="Отменено: митап 18 декабря",
            notice="Митап 18 декабря отменён.",
        )
        preparation = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        preparation.hold(package, "701")
        preparation.approve_author(package, "701")
        calendar_changes = AsyncMock()
        calendar_changes.apply.return_value = True
        channel = AsyncMock()
        channel.mark.return_value = False
        channel.send_notice.return_value = "notice-1"
        apply = ApplyEventAmendment(
            self.store, calendar_changes, {"main": "702"}, lambda: self.now, channel
        )
        partial = await apply.execute("event-1", "cancel-1", "702")
        self.assertTrue(partial.amendment_calendar_applied)
        self.assertFalse(partial.amendment_original_marked)
        view = ReadPublicEvent(self.store).execute("event-1")
        assert view is not None
        self.assertTrue(view.cancelled)
        self.assertEqual(self.selected_event, view.event)
        self.assertNotIn(str(package.notice), repr(view))
        channel.send_notice.assert_not_awaited()

        channel.mark.return_value = True
        reopened = ApplyEventAmendment(
            SqliteEventProposalStore(self.database),
            calendar_changes,
            {"main": "702"},
            lambda: self.now,
            channel,
        )
        completed = await reopened.execute("event-1", "cancel-1", "702")
        self.assertEqual(PublicationStatus.CANCELLED, completed.status)
        self.assertEqual(("post-1", "notice-1"), (completed.post_ref, completed.last_notice_ref))
        self.assertEqual(completed, await reopened.execute("event-1", "cancel-1", "702"))
        calendar_changes.apply.assert_awaited_once()
        channel.mark.assert_awaited_with("main", "post-1", package.original_post_caption)
        channel.send_notice.assert_awaited_once_with("main", package.notice)

    async def test_pause_during_calendar_write_records_change_but_holds_channel_notice(
        self,
    ) -> None:
        self.calendar.create.return_value = "calendar-1"
        self.announcements.send.return_value = "post-1"
        await self.publish.execute("event-1", "702", 2)
        package = EventAmendment(
            "cancel-1",
            "event-1",
            2,
            AmendmentKind.CANCEL,
            original_post_caption="Отменено: митап 18 декабря",
            notice="Митап 18 декабря отменён.",
        )
        preparation = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        preparation.hold(package, "701")
        preparation.approve_author(package, "701")

        async def applied(*args: object) -> bool:
            self.publish.set_question("event-1", "702", 2, "Уточнить формулировку")
            return True

        calendar_changes = AsyncMock()
        calendar_changes.apply.side_effect = applied
        channel = AsyncMock()
        application = ApplyEventAmendment(
            self.store, calendar_changes, {"main": "702"}, lambda: self.now, channel
        )
        result = await application.execute("event-1", "cancel-1", "702")
        self.assertTrue(result.amendment_calendar_applied)
        self.assertFalse(result.amendment_calendar_pending)
        self.assertEqual("Уточнить формулировку", result.open_question)
        channel.mark.assert_not_awaited()
        channel.send_notice.assert_not_awaited()

    async def test_cancel_unpublished_stops_schedule_after_calendar_confirmation(self) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        await self.publish.execute("event-1", "702", 2, publish_at=planned)
        package = EventAmendment("cancel-1", "event-1", 2, AmendmentKind.CANCEL)
        preparation = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        preparation.hold(package, "701")
        preparation.approve_author(package, "701")
        calendar_changes = AsyncMock()
        calendar_changes.apply.return_value = True
        apply = ApplyEventAmendment(self.store, calendar_changes, {"main": "702"}, lambda: self.now)

        applied = await apply.execute("event-1", "cancel-1", "702")
        self.assertEqual(PublicationStatus.CANCELLED, applied.status)
        self.assertIsNone(applied.publish_at)
        self.assertIsNone(applied.pending_amendment)
        self.now = planned
        self.assertEqual([], await self.publish.publish_due())
        self.assertTrue((await self.publish.execute("event-1", "702", 2)).cancelled)
        self.announcements.send.assert_not_awaited()

    async def test_future_meeting_moves_after_first_occurrence_and_siblings_are_unchanged(
        self,
    ) -> None:
        series = await self._create_series_for_amendment()
        meetings = series.meetings("series")
        self.now = meetings[0][1].ends_at
        old = meetings[1][1]
        moved = replace(old, venue="Митапхана")
        preview = self.reviewed.preview
        assert preview is not None
        package = EventAmendment(
            "move-second",
            "series",
            1,
            AmendmentKind.MOVE,
            replacement=replace(preview, event=moved),
            original_post_caption="Перенесено 25.12.2026: митапхана",
            notice="Встреча 25 декабря перенесена в митапхану.",
            occurrence_index=1,
        )
        prepare = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        prepare.hold(package, "701")
        prepare.approve_author(package, "701")
        calendar = AsyncMock()
        calendar.apply.return_value = True
        calendar.reconcile.return_value = False
        channel = AsyncMock()
        channel.mark.side_effect = [False, True]
        channel.send_notice.return_value = "notice-2"
        apply = ApplyEventAmendment(
            self.store, calendar, {"main": "702"}, lambda: self.now, channel
        )
        partial = await apply.execute("series", "move-second", "702")
        self.assertTrue(partial.amendment_calendar_applied)
        self.assertEqual({}, partial.series_overrides)
        public = ReadPublicEvent(self.store).execute("series")
        assert public is not None
        self.assertEqual((meetings[0][1], moved, meetings[2][1]), public.meetings)
        self.assertEqual(
            [moved, meetings[2][1]],
            upcoming_events(self.store.calendar_events(), self.now),
        )
        channel.send_notice.assert_not_awaited()

        channel.mark.assert_not_awaited()
        calendar.reconcile.return_value = True
        await apply.execute("series", "move-second", "702")
        result = await apply.execute("series", "move-second", "702")
        calendar.apply.assert_awaited_once_with("two", package, old)
        self.assertEqual(PublicationStatus.PUBLISHED, result.status)
        self.assertEqual(("one", "two", "three"), result.series_calendar_refs)
        self.assertEqual({1: moved}, result.series_overrides)
        self.assertEqual(2, result.draft.revision)
        saved = SqliteEventProposalStore(self.database).get("series")
        self.assertEqual(result, saved)
        view = ReadPublicEvent(self.store).execute("series")
        assert view is not None
        self.assertEqual((meetings[0][1], moved, meetings[2][1]), view.meetings)

    async def test_prepublication_series_cancel_updates_caption_and_only_rechecks_remaining_dates(
        self,
    ) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        series = await self._create_series_for_amendment(planned)
        meetings = series.meetings("series")
        package = EventAmendment(
            "cancel-first",
            "series",
            1,
            AmendmentKind.CANCEL,
            occurrence_index=0,
            series_caption="Встречи 25 декабря и 1 января",
            series_cover_ref="series-cover",
        )
        prepare = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        prepare.hold(package, "701")
        prepare.approve_author(package, "701")
        calendar = AsyncMock()
        calendar.apply.return_value = True
        apply = ApplyEventAmendment(self.store, calendar, {"main": "702"}, lambda: self.now)
        result = await apply.execute("series", "cancel-first", "702")
        calendar.apply.assert_awaited_once_with("one", package, meetings[0][1])
        self.assertEqual((planned, {0: None}), (result.publish_at, result.series_overrides))
        self.announcements.send.assert_not_awaited()

        self.now = planned
        self.calendar.find.side_effect = ["two", "three"]
        self.announcements.send.return_value = "series-post"
        due = await self.publish.publish_due()
        self.assertEqual("series-post", due[0][1].post_ref)
        self.assertEqual(
            [meetings[1], meetings[2]], [call.args for call in self.calendar.find.await_args_list]
        )
        self.announcements.send.assert_awaited_once_with(
            "main", "Встречи 25 декабря и 1 января", "series-cover"
        )

    async def test_expired_series_announcement_does_not_lock_a_future_amendment(self) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        series = await self._create_series_for_amendment(planned)
        package = EventAmendment(
            "cancel-second",
            "series",
            1,
            AmendmentKind.CANCEL,
            occurrence_index=1,
            series_caption="Встречи 18 декабря и 1 января",
            series_cover_ref="series-cover",
        )
        prepare = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        prepare.hold(package, "701")
        self.now = series.starts_at
        due = await self.publish.publish_due()
        self.assertTrue(due[0][1].manual_required)
        prepare.approve_author(package, "701")
        calendar = AsyncMock()
        calendar.apply.return_value = True
        apply = ApplyEventAmendment(self.store, calendar, {"main": "702"}, lambda: self.now)
        applied = await apply.execute("series", "cancel-second", "702")
        self.assertEqual(PublicationStatus.MANUAL, applied.status)
        self.assertEqual({1: None}, applied.series_overrides)
        self.assertTrue(applied.needs_new_time)
        calendar.apply.assert_awaited_once_with("two", package, series.meetings("series")[1][1])
        self.announcements.send.assert_not_awaited()

    async def _create_series_for_amendment(
        self, publish_at: datetime | None = None, *, caption: str | None = None
    ) -> PublicEvent:
        preview = self.reviewed.preview
        assert preview is not None
        series = replace(preview.event, weekly_count=3)
        self.prepare.start("series", "701", verified_resident=True)
        self.prepare.set_preview(
            "series", "701", 0, replace(preview, event=series, caption=caption or preview.caption)
        )
        self.prepare.approve_preview("series", "701", 1)
        self.calendar.create.side_effect = ["one", "two", "three"]
        self.announcements.send.return_value = "series-post"
        await self.publish.execute("series", "702", 1, publish_at=publish_at)
        return series

    async def test_series_checks_every_slot_before_any_calendar_write(self) -> None:
        preview = self.reviewed.preview
        assert preview is not None
        event = replace(preview.event, weekly_count=3)
        meeting_two = event.meetings("series")[1][1]
        self.calendar.create.return_value = "busy-2"
        self.announcements.send.return_value = "post-1"
        self.prepare.start("busy", "701", verified_resident=True)
        self.prepare.set_preview("busy", "701", 0, replace(preview, event=meeting_two))
        self.prepare.approve_preview("busy", "701", 1)
        await self.publish.execute("busy", "702", 1)
        self.calendar.create.reset_mock()
        self.announcements.send.reset_mock()

        self.prepare.start("series", "701", verified_resident=True)
        self.prepare.set_preview("series", "701", 0, replace(preview, event=event))
        self.prepare.approve_preview("series", "701", 1)
        blocked = await self.publish.execute("series", "702", 1)
        self.assertTrue(blocked.venue_busy)
        self.calendar.create.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

        self.prepare.start("first-only", "701", verified_resident=True)
        self.prepare.set_preview("first-only", "701", 0, preview)
        self.prepare.approve_preview("first-only", "701", 1)
        available = await self.publish.execute("first-only", "702", 1)
        self.assertEqual("post-1", available.post_ref)

    async def test_series_resumes_second_meeting_then_creates_third_and_announces_once(
        self,
    ) -> None:
        preview = self.reviewed.preview
        assert preview is not None
        event = replace(preview.event, weekly_count=3)
        self.prepare.start("series", "701", verified_resident=True)
        self.prepare.set_preview("series", "701", 0, replace(preview, event=event))
        self.prepare.approve_preview("series", "701", 1)
        self.calendar.create.side_effect = ["one", None, "three"]
        self.announcements.send.return_value = "post-1"

        partial = await self.publish.execute("series", "702", 1)
        self.assertTrue(partial.pending)
        self.assertEqual(("one",), partial.series_calendar_refs)
        self.announcements.send.assert_not_awaited()
        self.calendar.find.return_value = "two"
        reopened = PublishEvent(
            self.calendar,
            self.announcements,
            {"main": "702"},
            lambda: self.now,
            SqliteEventProposalStore(self.database),
        )
        done = await reopened.execute("series", "702", 1)
        self.assertEqual(("one", "two", "three"), done.series_calendar_refs)
        self.assertEqual("post-1", done.post_ref)
        self.assertEqual(done, await reopened.execute("series", "702", 1))
        self.assertEqual(
            list(event.meetings("series")),
            [call.args for call in self.calendar.create.await_args_list],
        )
        self.calendar.find.assert_awaited_once_with(*event.meetings("series")[1])
        self.announcements.send.assert_awaited_once()

    async def test_cutoff_during_series_write_retains_late_calendar_ack_without_sending(
        self,
    ) -> None:
        preview = self.reviewed.preview
        assert preview is not None
        event = replace(preview.event, weekly_count=3)
        self.prepare.start("series", "701", verified_resident=True)
        self.prepare.set_preview("series", "701", 0, replace(preview, event=event))
        self.prepare.approve_preview("series", "701", 1)
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")

        async def create(event_id: str, occurrence: PublicEvent) -> str:
            self.now = event.starts_at
            handoff = await self.publish.publish_due()
            self.assertTrue(handoff[0][1].manual_required)
            return "one"

        self.calendar.create.side_effect = create
        result = await self.publish.execute("series", "702", 1, publish_at=planned)
        self.assertTrue(result.manual_required)
        self.assertEqual(("one",), result.series_calendar_refs)
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_not_awaited()
        second = event.meetings("series")[1][1]
        self.calendar.create.side_effect = None
        self.calendar.create.return_value = "competitor"
        self.prepare.start("later", "701", verified_resident=True)
        self.prepare.set_preview("later", "701", 0, replace(preview, event=second))
        self.prepare.approve_preview("later", "701", 1)
        outcome = await self.publish.execute(
            "later", "702", 1, publish_at=self.now + timedelta(days=1)
        )
        self.assertFalse(outcome.venue_busy)
        self.assertEqual("competitor", outcome.calendar_ref)

    async def test_returned_amendment_retires_approval_but_preserves_question_and_hold(
        self,
    ) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        await self.publish.execute("event-1", "702", 2, publish_at=planned)
        pending = EventAmendment("cancel-1", "event-1", 2, AmendmentKind.CANCEL)
        prepare = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        prepare.hold(pending, "701")
        prepare.approve_author(pending, "701")
        self.publish.set_question("event-1", "702", 2, "Уточнить доступ")
        with self.assertRaisesRegex(ValueError, "selected channel admin"):
            prepare.return_for_revision(
                pending, "701", "cancel-2", "Проверьте время", "Предложение"
            )
        prepare.return_for_revision(pending, "702", "cancel-2", "Проверьте время", "Предложение")

        reopened = SqliteEventProposalStore(self.database)
        current = reopened.get("event-1")
        assert current is not None
        self.assertEqual("cancel-2", current.amendment_draft_id)
        self.assertEqual("Проверьте время", current.amendment_feedback)
        self.assertEqual("Уточнить доступ", current.open_question)
        self.assertFalse(current.amendment_author_approved)
        changes = AsyncMock()
        apply = ApplyEventAmendment(reopened, changes, {"main": "702"}, lambda: self.now)
        with self.assertRaisesRegex(ValueError, "no longer current"):
            await apply.execute("event-1", "cancel-1", "702")
        self.now = planned
        self.assertEqual([], await self.publish.publish_due())
        revised = replace(pending, amendment_id="cancel-2")
        current = prepare.hold(revised, "701")
        self.assertIsNone(current.amendment_feedback)
        self.assertEqual("Уточнить доступ", current.open_question)
        with self.assertRaisesRegex(ValueError, "author approval"):
            await apply.execute("event-1", "cancel-2", "702")
        changes.apply.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

    async def test_amendment_holds_scheduled_post_across_restart_and_requires_new_time(
        self,
    ) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        await self.publish.execute("event-1", "702", 2, publish_at=planned)
        changes = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        request = EventAmendment("cancel-1", "event-1", 2, AmendmentKind.CANCEL)
        with self.assertRaisesRegex(ValueError, "author or channel admin"):
            changes.hold(request, "703")
        with self.assertRaisesRegex(ValueError, "has changed"):
            changes.hold(replace(request, base_revision=1), "701")

        async def hold_during_calendar_check(event_id: str, event: PublicEvent) -> str:
            changes.hold(request, "701")
            return "calendar-1"

        self.calendar.find.side_effect = hold_during_calendar_check
        self.now = planned
        result = await self.publish.publish_due()
        self.assertTrue(result[0][1].paused)
        with self.assertRaisesRegex(ValueError, "another amendment"):
            changes.hold(replace(request, amendment_id="cancel-2"), "702")

        store = SqliteEventProposalStore(self.database)
        restarted = PublishEvent(
            self.calendar, self.announcements, {"main": "702"}, lambda: self.now, store
        )
        self.assertEqual([], await restarted.publish_due())
        self.assertTrue((await restarted.execute("event-1", "702", 2, publish_now=True)).paused)
        changes = PrepareEventAmendment(store, {"main": "702"}, lambda: self.now)
        restored = changes.withdraw(request, "702")
        self.assertTrue(restored.needs_new_time)
        self.assertIsNone(restored.publish_at)
        self.assertEqual([], await restarted.publish_due())
        self.announcements.send.assert_not_awaited()

    async def test_published_move_requires_both_channel_texts_and_refuses_started_event(
        self,
    ) -> None:
        self.calendar.create.return_value = "calendar-1"
        self.announcements.send.return_value = "post-1"
        await self.publish.execute("event-1", "702", 2)
        preview = self.reviewed.preview
        assert preview is not None
        replacement = replace(preview, event=replace(preview.event, venue="Митапхана"))
        changes = PrepareEventAmendment(self.store, {"main": "702"}, lambda: self.now)
        request = EventAmendment("move-1", "event-1", 2, AmendmentKind.MOVE, replacement)
        with self.assertRaisesRegex(ValueError, "explicit amendment marker"):
            changes.hold(request, "701")
        marked = replace(request, original_post_caption="Перенесено")
        with self.assertRaisesRegex(ValueError, "separate amendment notice"):
            changes.hold(marked, "701")
        package = replace(marked, notice="Встреча переехала в митапхану.")
        self.assertEqual("move-1", changes.hold(package, "701").pending_amendment_id)
        restored = SqliteEventProposalStore(self.database).get("event-1")
        assert restored is not None
        self.assertEqual(package, restored.pending_amendment)
        with self.assertRaisesRegex(ValueError, "another amendment"):
            changes.hold(replace(package, notice="Другой текст."), "701")
        self.now = preview.event.starts_at
        with self.assertRaisesRegex(ValueError, "already started"):
            changes.withdraw(package, "702")
        self.announcements.send.assert_awaited_once()

    async def test_schedule_survives_restart_and_sends_once_after_calendar_recheck(self) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        self.calendar.find.return_value = "calendar-1"
        self.announcements.send.return_value = "post-1"
        result = await self.publish.execute("event-1", "702", 2, publish_at=planned)
        self.assertEqual(("calendar-1", planned), (result.calendar_ref, result.publish_at))
        self.announcements.send.assert_not_awaited()
        reopened = PublishEvent(
            self.calendar,
            self.announcements,
            {"main": "702"},
            lambda: self.now,
            SqliteEventProposalStore(self.database),
        )
        self.assertEqual([], await reopened.publish_due())
        self.now = planned
        self.calendar.find.return_value = None
        self.assertTrue((await reopened.publish_due())[0][1].pending)
        self.announcements.send.assert_not_awaited()
        self.calendar.find.return_value = "calendar-1"
        self.assertEqual("post-1", (await reopened.publish_due())[0][1].post_ref)
        self.assertEqual([], await reopened.publish_due())
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_scheduler_recovers_uncertain_calendar_and_rechecks_admin_after_restart(
        self,
    ) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = None
        self.calendar.find.return_value = "calendar-1"
        self.announcements.send.return_value = "post-1"
        initial = await self.publish.execute("event-1", "702", 2, publish_at=planned)
        self.assertTrue(initial.pending)
        self.now = planned

        reopened_store = SqliteEventProposalStore(self.database)
        reassigned = PublishEvent(
            self.calendar, self.announcements, {"main": "703"}, lambda: self.now, reopened_store
        )
        self.assertEqual([], await reassigned.publish_due())
        self.calendar.find.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

        reopened = PublishEvent(
            self.calendar, self.announcements, {"main": "702"}, lambda: self.now, reopened_store
        )
        self.assertEqual("post-1", (await reopened.publish_due())[0][1].post_ref)
        self.calendar.create.assert_awaited_once()
        self.calendar.find.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_reconciles_a_late_calendar_ack_without_announcing_started_event(self) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = None
        await self.publish.execute("event-1", "702", 2, publish_at=planned)
        self.now = self.selected_event.starts_at

        expired = (await self.publish.publish_due())[0][1]
        self.assertTrue(expired.manual_required)
        self.assertIsNone(expired.calendar_ref)

        self.calendar.find.return_value = "calendar-1"
        reconciled = await self.publish.execute("event-1", "702", 2)
        self.assertTrue(reconciled.manual_required)
        self.assertEqual("calendar-1", reconciled.calendar_ref)
        self.announcements.send.assert_not_awaited()

    async def test_question_opened_during_final_check_requires_new_time_after_pause(self) -> None:
        planned = datetime.fromisoformat("2026-12-17T16:00:00+05:00")
        self.calendar.create.return_value = "calendar-1"
        self.announcements.send.return_value = "post-1"
        await self.publish.execute("event-1", "702", 2, publish_at=planned)
        self.now = planned

        async def calendar_recheck(event_id: str, event: PublicEvent) -> str:
            self.publish.set_question("event-1", "702", 2, "Уточнить доступность входа")
            return "calendar-1"

        self.calendar.find.side_effect = calendar_recheck
        self.assertTrue((await self.publish.publish_due())[0][1].paused)
        self.assertEqual([], await self.publish.publish_due())
        self.announcements.send.assert_not_awaited()

        closed = self.publish.set_question("event-1", "702", 2, None)
        self.assertTrue(closed.needs_new_time)
        self.assertTrue((await self.publish.execute("event-1", "702", 2)).needs_new_time)
        self.announcements.send.assert_not_awaited()
        self.assertEqual([], await self.publish.publish_due())
        self.calendar.find.side_effect = None
        self.calendar.find.return_value = "calendar-1"
        result = await self.publish.execute("event-1", "702", 2, publish_now=True)
        self.assertEqual("post-1", result.post_ref)

    async def test_start_during_calendar_write_leaves_calendar_only_for_admin(self) -> None:
        async def create(event_id: str, event: PublicEvent) -> str:
            self.now = self.selected_event.starts_at
            return "calendar-event-1"

        self.calendar.create.side_effect = create
        result = await self.publish.execute("event-1", "702", 2)

        self.assertEqual("calendar-event-1", result.calendar_ref)
        self.assertIsNone(result.post_ref)
        self.assertTrue(result.manual_required)
        self.announcements.send.assert_not_awaited()

    async def test_second_delivery_after_restart_returns_recorded_refs(self) -> None:
        self.calendar.create.return_value = "calendar-event-1"
        self.announcements.send.return_value = "post-1"
        first = await self.publish.execute("event-1", "702", 2)

        with self.assertRaisesRegex(ValueError, "already started"):
            self.prepare.approve_preview("event-1", "701", 2)

        restarted = PublishEvent(
            self.calendar,
            self.announcements,
            {"main": "702"},
            lambda: self.now,
            SqliteEventProposalStore(self.database),
        )
        self.assertEqual(first, await restarted.execute("event-1", "702", 2))
        stored = SqliteEventProposalStore(self.database).get("event-1")
        assert stored is not None
        self.assertEqual("702", stored.approved_by)
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_unconfirmed_post_does_not_send_again_after_restart(self) -> None:
        self.calendar.create.return_value = "calendar-event-1"
        self.announcements.send.return_value = None
        first = await self.publish.execute("event-1", "702", 2)

        restarted = PublishEvent(
            self.calendar,
            self.announcements,
            {"main": "702"},
            lambda: self.now,
            SqliteEventProposalStore(self.database),
        )
        self.assertTrue(first.pending)
        self.assertEqual("calendar-event-1", first.calendar_ref)
        self.assertEqual(first, await restarted.execute("event-1", "702", 2))
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_duplicate_approval_during_calendar_write_has_no_second_effect(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def create(event_id: str, event: PublicEvent) -> str:
            entered.set()
            await release.wait()
            return "calendar-event-1"

        self.calendar.create.side_effect = create
        self.announcements.send.return_value = "post-1"
        request = asyncio.create_task(self.publish.execute("event-1", "702", 2))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            duplicate = await self.publish.execute("event-1", "702", 2)
            self.assertTrue(duplicate.pending)
            self.announcements.send.assert_not_awaited()
        finally:
            release.set()
            first = await request
        self.assertEqual("post-1", first.post_ref)
        self.calendar.create.assert_awaited_once()
        self.announcements.send.assert_awaited_once()

    async def test_author_revision_winning_claim_does_not_accept_stale_approval(self) -> None:
        save = self.store.save
        claim = self.store.claim_calendar
        preview = self.reviewed.preview
        assert preview is not None

        def revise_before_save(
            proposal: StoredEventProposal, *, expected: StoredEventProposal | None
        ) -> CalendarClaim:
            assert expected is not None
            revised = expected.draft.with_preview(replace(preview, cover_ref="cover-19"))
            self.assertTrue(save(StoredEventProposal(revised), expected=expected))
            return claim(proposal, expected=expected)

        with (
            patch.object(self.store, "claim_calendar", side_effect=revise_before_save),
            self.assertRaisesRegex(ValueError, "changed before applying"),
        ):
            await self.publish.execute("event-1", "702", 2)

        self.calendar.create.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

    async def test_telegram_routes_selected_preview_and_current_admin_approval(self) -> None:
        current = self.store.get("event-1")
        assert current is not None
        self.assertTrue(self.store.save(StoredEventProposal(self.draft), expected=current))
        self.calendar.create.return_value = "calendar-event-1"
        self.announcements.send.return_value = "post-1"
        bot = AsyncMock()
        events = TelegramEventApproval(self.prepare, self.publish, {"main": 702})
        app = build_application("123456:test-token", -100123, events=events)

        async def click(actor: int, action: str, version: int) -> None:
            update = Update.de_json(
                {
                    "update_id": 1,
                    "callback_query": {
                        "id": "fixture-click",
                        "from": {"id": actor, "is_bot": False, "first_name": "Fixture"},
                        "chat_instance": "test-instance",
                        "data": f"event:{action}:event-1:{version}",
                        "message": {
                            "message_id": 23,
                            "date": 0,
                            "chat": {"id": actor, "type": "private"},
                        },
                    },
                },
                bot,
            )
            assert update is not None
            handler = next(handler for handler in app.handlers[0] if handler.check_update(update))
            await handler.callback(update, MagicMock(bot=bot))

        await click(701, "author", 1)
        bot.send_photo.assert_not_awaited()
        await click(701, "author", 2)
        review = bot.send_photo.await_args.kwargs
        self.assertEqual(
            (702, "cover-18", "Митап 18 декабря"),
            (review["chat_id"], review["photo"], review["caption"]),
        )
        button = review["reply_markup"].inline_keyboard[0][0]
        self.assertEqual("event:admin:event-1:2", button.callback_data)
        self.calendar.create.assert_not_awaited()

        await click(701, "admin", 2)
        self.calendar.create.assert_not_awaited()
        await click(702, "admin", 2)
        self.calendar.create.assert_awaited_once_with("event-1", self.selected_event)
        self.announcements.send.assert_awaited_once_with("main", "Митап 18 декабря", "cover-18")

    async def test_starting_revision_invalidates_review_while_author_clarifies(self) -> None:
        revision = self.prepare.begin_revision("event-1", "701", 2)
        self.assertIsNone(revision.preview)
        self.assertFalse(revision.author_approved)

        with self.assertRaisesRegex(ValueError, "latest preview version"):
            await self.publish.execute("event-1", "702", 2)

        self.calendar.create.assert_not_awaited()
        self.announcements.send.assert_not_awaited()

    async def test_whole_space_conflicts_with_rooms_and_allows_offsite_events(self) -> None:
        preview = self.reviewed.preview
        assert preview is not None
        self.calendar.create.side_effect = lambda proposal_id, event: f"calendar-{proposal_id}"
        self.announcements.send.return_value = "post"

        for proposal_id, label, code in (
            ("offsite-first", "Городская библиотека", "off-site"),
            ("whole-space", "Во всём хакерспейсе", "whole-space"),
            ("offsite-last", "Университет", "off-site"),
            ("room", "Холл с телевизором", "hall"),
        ):
            draft = self.prepare.start(proposal_id, "701", verified_resident=True)
            event = replace(preview.event, venue=label, venue_code=code)
            draft = self.prepare.set_preview(
                proposal_id, "701", draft.revision, replace(preview, event=event)
            )
            self.prepare.approve_preview(proposal_id, "701", draft.revision)
            result = await self.publish.execute(proposal_id, "702", draft.revision)
            self.assertEqual(code == "hall", result.venue_busy)
