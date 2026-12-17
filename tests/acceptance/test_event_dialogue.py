import json
import os
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.adapters.event_codex import CodexEventExtractor
from hackerspace_agent.infrastructure.bootstrap import build_application
from hackerspace_agent.infrastructure.event_caption import visible_caption
from hackerspace_agent.infrastructure.event_dialogue_store import (
    EventApprovalReply,
    EventDialogueStore,
)
from hackerspace_agent.infrastructure.event_intake import TelegramEventIntake
from hackerspace_agent.infrastructure.event_telegram import TelegramEventApproval
from hackerspace_backend.adapters.event_sqlite import SqliteEventProposalStore
from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.application.publish_event import PublishEvent
from hackerspace_backend.domain.event_proposal import VENUE_CODES
from telegram import Message, Update
from telegram.error import NetworkError


class EventDialogueTest(unittest.IsolatedAsyncioTestCase):
    async def test_group_announcement_edits_one_card_and_uses_only_bound_replies(self) -> None:
        chat, author = -100123, 701
        bot = AsyncMock(id=99, username="fixture_bot")
        bot.defaults.tzinfo = None
        bot.get_chat_member.return_value = MagicMock(status="member")

        def raw(message_id: int, actor: int = author) -> dict[str, Any]:
            return {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": chat, "type": "supergroup"},
                "from": {"id": actor, "is_bot": actor == 99, "first_name": "Fixture"},
            }

        def card(file_id: str) -> Message:
            return Message.de_json(
                raw(20, 99)
                | {
                    "photo": [
                        {"file_id": file_id, "file_unique_id": file_id, "width": 20, "height": 20},
                    ]
                },
                bot,
            )

        bot.send_message.side_effect = [
            MagicMock(chat_id=chat, message_id=11),
            MagicMock(chat_id=chat, message_id=21),
            MagicMock(chat_id=chat, message_id=22),
            MagicMock(chat_id=chat, message_id=23),
            MagicMock(chat_id=chat, message_id=24),
            MagicMock(chat_id=702, message_id=31),
            MagicMock(chat_id=chat, message_id=25),
        ]
        bot.send_photo.side_effect = [
            card("first-cover"),
            MagicMock(chat_id=702, message_id=30),
        ]
        bot.edit_message_media.return_value = card("updated-cover")
        extract = AsyncMock()
        extract.wants_new_event.return_value = True
        extract.approves.side_effect = [False, True]
        facts = {
            "title": "Пайка",
            "description": "Паяем схему",
            "description_highlight": "схему",
            "starts_at": "2026-12-18T19:00:00+05:00",
            "ends_at": "2026-12-18T21:00:00+05:00",
            "venue": "Митапхана",
            "venue_code": "meetup-room",
            "channel": "main",
            "participation": "donation",
        }
        extract.extract.side_effect = [
            facts | {"participation": None, "missing": ["participation"]},
            facts | {"description": "Паяем схему со светодиодом"},
            facts | {"description": "Паяем схему со светодиодом, материалы на месте"},
        ]

        def clock() -> datetime:
            return datetime.fromisoformat("2026-12-15T18:00:00+05:00")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "events.sqlite"
            store = SqliteEventProposalStore(path)
            prepare = PrepareEvent(store)
            calendar, posts, budget = AsyncMock(), AsyncMock(), AsyncMock()
            publish = PublishEvent(calendar, posts, {"main": "702"}, clock, store)
            replies = EventDialogueStore(path)
            approval = TelegramEventApproval(prepare, publish, {"main": 702}, replies)

            def application() -> Any:
                intake = TelegramEventIntake(
                    prepare,
                    approval,
                    extract,
                    AsyncMock(return_value=b"png"),
                    chat,
                    clock,
                    EventDialogueStore(path),
                )
                return build_application(
                    "123456:test-token",
                    chat,
                    budget=budget,
                    events=approval,
                    event_intake=intake,
                )

            app = application()

            async def turn(
                message_id: int,
                text: str,
                parent: dict[str, Any] | None = None,
                actor: int = author,
            ) -> None:
                message = raw(message_id, actor) | {"text": text}
                if parent is not None:
                    message["reply_to_message"] = parent
                update = Update.de_json({"update_id": message_id, "message": message}, bot)
                handler = next(h for h in app.handlers[0] if h.check_update(update))
                await handler.callback(update, MagicMock(bot=bot))

            await turn(10, "Сделай анонс воркшопа @fixture_bot")
            question = bot.send_message.await_args.kwargs["text"]
            self.assertIn("можно ли прийти без оплаты", question)
            await turn(12, "да")
            self.assertEqual(extract.extract.await_count, 1)
            budget.handle_group.assert_awaited_once()
            await turn(13, "да", raw(11, 99) | {"text": question})
            bot.send_photo.assert_awaited_once()
            self.assertEqual(extract.extract.await_count, 1)
            self.assertIn("донат по желанию", bot.send_photo.await_args.kwargs["caption"])
            app = application()
            await turn(14, "Добавь светодиод", raw(20, 99), actor=777)
            bot.edit_message_media.assert_not_awaited()
            await turn(15, "Добавь светодиод", raw(20, 99))
            bot.send_photo.assert_awaited_once()
            edit = bot.edit_message_media.await_args.kwargs
            self.assertEqual((edit["chat_id"], edit["message_id"]), (chat, 20))
            self.assertIn("светодиодом", edit["media"].caption)
            self.assertIn("Карточка обновлена", bot.send_message.await_args.kwargs["text"])
            current = replies.approval(chat, 20)
            assert current is not None
            for action in ("author", "withdraw", "edit"):
                callback = AsyncMock(
                    data=f"event:{action}:{current.proposal_id}:{current.revision}",
                    message=MagicMock(chat=MagicMock(id=chat)),
                    from_user=MagicMock(id=777),
                )
                await approval.handle(MagicMock(callback_query=callback), bot)
                callback.answer.assert_awaited_once_with(
                    "молодой человек, это не для вас написано", show_alert=True
                )
            bot.send_photo.assert_awaited_once()

            author_callback = AsyncMock(
                data=f"event:author:{current.proposal_id}:{current.revision}",
                message=MagicMock(chat=MagicMock(id=chat)),
                from_user=MagicMock(id=author),
            )
            await approval.handle(MagicMock(callback_query=author_callback), bot)
            author_callback.answer.assert_awaited_once_with()
            self.assertEqual(bot.send_photo.await_args.kwargs["chat_id"], 702)
            self.assertEqual(bot.send_photo.await_args.kwargs["photo"], "updated-cover")
            target = replies.approval(702, 30)
            assert target is not None
            await approval.apply_admin_decision(
                target, 702, 702, bot, "Уточни, будут ли материалы", {"action": "return"}
            )
            self.assertEqual(bot.send_message.await_args_list[-2].args[0], chat)
            self.assertEqual(
                bot.send_message.await_args_list[-2].kwargs["reply_parameters"].message_id,
                20,
            )
            await turn(17, "Материалы будут на месте", raw(24, 99))
            self.assertEqual(bot.send_photo.await_count, 2)
            self.assertEqual(bot.edit_message_media.await_args.kwargs["message_id"], 20)
            self.assertIn(
                "материалы на месте", bot.edit_message_media.await_args.kwargs["media"].caption
            )
            calendar.create.assert_not_awaited()
            posts.send.assert_not_awaited()

    async def test_meetup_dialogue_through_telegram_with_scripted_boundaries(self) -> None:
        await self._replay("main", 702, 703)

    async def test_ordinary_private_messages_start_and_resume_draft_after_restart(self) -> None:
        await self._replay("main", 702, 703, implicit=True)

    async def test_author_can_send_preview_as_is_despite_editorial_warnings(self) -> None:
        await self._replay("main", 702, 703, editorial_override=True)

    async def test_long_caption_keeps_draft_and_allows_shortened_preview(self) -> None:
        await self._replay("main", 702, 703, long_caption=True)

    async def test_event_command_starts_from_forwarded_description(self) -> None:
        await self._replay("main", 702, 703, forwarded=True)

    async def test_author_photo_is_used_by_renderer_and_excluded_from_model_context(self) -> None:
        await self._replay("main", 702, 703, author_photo=True, return_for_edits=True)

    async def test_author_can_return_to_neutral_cover_after_review_feedback(self) -> None:
        await self._replay(
            "main", 702, 703, author_photo=True, return_for_edits=True, neutral_after_return=True
        )

    async def test_review_card_can_be_retried_after_an_unconfirmed_send(self) -> None:
        await self._replay("main", 702, 703, retry_review=True)

    async def test_retargeted_announcement_goes_to_the_dnd_admin_and_channel(self) -> None:
        await self._replay("dnd", 703, 702)

    async def test_admin_reply_schedules_announcement_and_applies_calendar_now(self) -> None:
        await self._replay("main", 702, 703, schedule=True)

    async def test_return_retires_old_approval_and_recovers_delivery_to_author(self) -> None:
        await self._replay("main", 702, 703, return_for_edits=True)

    async def test_admin_can_return_announcement_without_replying_to_card(self) -> None:
        await self._replay("dnd", 703, 702, return_for_edits=True, unthreaded_review=True)

    async def test_return_notice_button_restores_a_lost_message_binding(self) -> None:
        await self._replay("main", 702, 703, return_for_edits=True, recover_via_button=True)

    async def test_series_shows_each_date_and_creates_each_calendar_entry_before_post(self) -> None:
        await self._replay("main", 702, 703, series=True)

    @unittest.skipUnless(os.getenv("HACKERSPACE_RUN_EVENT_LIVE_EVAL") == "1", "live eval is opt-in")
    async def test_live_codex_public_projection_for_synthetic_meetup(self) -> None:
        await self._replay("main", 702, 703, live=True)

    async def _replay(
        self,
        channel: str,
        admin: int,
        other_admin: int,
        *,
        schedule: bool = False,
        return_for_edits: bool = False,
        unthreaded_review: bool = False,
        recover_via_button: bool = False,
        series: bool = False,
        live: bool = False,
        forwarded: bool = False,
        implicit: bool = False,
        editorial_override: bool = False,
        author_photo: bool = False,
        retry_review: bool = False,
        neutral_after_return: bool = False,
        long_caption: bool = False,
    ) -> None:
        fixture = json.loads(Path("tests/fixtures/events/paid-meetup.json").read_text())
        steps, expected = fixture["steps"], fixture["evaluator_only"]
        steps[4]["actor_id"] = str(admin)
        if editorial_override:
            steps[3]["text"] = "Понимаю замечания, отправь на проверку как есть."
        if channel == "dnd":
            steps[2]["text"] += " Анонс отправь в «Подземелья и хакеры»."
        if series:
            steps[2]["text"] += " Затем ещё две встречи по пятницам."
        planned = "2026-12-17T16:00:00+05:00"
        if schedule:
            steps[4]["text"] = "Одобряю, публикуй 17 декабря в 16:00."
        feedback = (
            "Верни на доработку. Укажи, что всё оборудование выдаём на месте. "
            "Внутреннее замечание RETURN-PRIVATE."
        )
        if unthreaded_review:
            feedback = "Картинка не подходит"
        if return_for_edits:
            steps[4]["text"] = feedback
            steps.extend(
                [
                    {"actor_id": str(admin), "message_id": 20, "text": feedback},
                    {
                        "actor_id": "701",
                        "message_id": 22,
                        "text": "Убери фото"
                        if neutral_after_return
                        else "Да, добавь про оборудование.",
                    },
                    {"actor_id": "701", "message_id": 24, "text": "Одобряю новую версию."},
                    {"actor_id": str(admin), "message_id": 26, "text": "Публикуй сразу."},
                ]
            )
        first = {
            "title": expected["title"],
            "description": expected["description"],
            "starts_at": "2026-12-17T19:00:00+05:00",
            "local_date": None,
            "start_local_time": "19:00",
            "end_local_time": None,
            "ends_at": None,
            "venue": None,
            "venue_code": None,
            "channel": "main",
            "public_contact": None,
            "payment_instructions": None,
            "fee_kzt": None,
            "participation": "paid",
            "weekly_count": 1,
            "cover_date_color": None,
            "dnd_emoji": None,
            "cover_font": None,
            "speaker": None,
            "game_system": None,
            "difficulty": None,
            "preparation": None,
            "open_seats": None,
            "venue_url": None,
            "description_highlight": None if editorial_override else "схему",
            "missing": ["ends_at", "venue", "fee_kzt"],
        }
        complete = first | {
            "ends_at": "2026-12-17T21:00:00+05:00",
            "venue": "hall",
            "venue_code": "hall",
            "public_contact": expected["public_contact"],
            "payment_instructions": expected["payment_instructions"],
            "fee_kzt": 4000,
            "missing": [],
        }
        selected = complete | {
            "weekly_count": 3 if series else 1,
            "channel": channel,
            "starts_at": expected["starts_at"],
            "ends_at": expected["ends_at"],
            "cover_date_color": "green",
            "cover_font": "mono",
        }
        decision: dict[str, str | None] = {
            "action": "schedule" if schedule else "publish_now",
            "publish_at": planned if schedule else None,
        }
        if return_for_edits:
            decision = {"action": "return", "publish_at": None}
        extra = (
            (
                *((decision,) if not recover_via_button else ()),
                *(
                    ()
                    if neutral_after_return
                    else (
                        selected
                        | {
                            "description": "Оборудование выдаём на месте.",
                            "description_highlight": "Оборудование",
                        },
                    )
                ),
                {"approve": True},
                {"action": "publish_now", "publish_at": None},
            )
            if return_for_edits
            else ()
        )
        responses = iter(
            (
                first,
                *((complete | {"description": "А" * 1025},) if long_caption else ()),
                complete,
                *(({"approve": False},) if not author_photo and not implicit else ()),
                selected,
                {"approve": True},
                decision,
                *extra,
            )
        )
        inputs: list[str] = []
        extracted_feedback: list[str] = []

        oauth = (
            CodexOAuth(
                Path(os.environ["HACKERSPACE_CODEX_CREDENTIAL_CACHE"]),
                os.environ["HACKERSPACE_CODEX_ACCOUNT_ID"],
            )
            if live
            else None
        )
        model = os.getenv("HACKERSPACE_EVENT_MODEL") or "gpt-6-luna" if live else "test-model"

        budget_text = "Передал Николаю 25000 тенге наличными за декабрь."

        def respond(payload: dict[str, Any]) -> dict[str, Any]:
            source = json.loads(payload["input"][0]["content"][0]["text"])
            if payload["text"]["format"]["name"] == "new_event_intent":
                return {
                    "output": [{"content": [{"type": "output_text", "text": '{"new_event":true}'}]}]
                }
            if payload["text"]["format"]["name"] == "event_draft_intent":
                self.assertEqual(expected["title"], source["current_draft"]["title"])
                intent = "other" if source["message"] == budget_text else "continue"
                return {
                    "output": [
                        {
                            "content": [
                                {"type": "output_text", "text": json.dumps({"intent": intent})}
                            ]
                        }
                    ]
                }
            if unthreaded_review and source.get("active_reviews"):
                self.assertEqual(expected["title"], source["active_reviews"][0]["title"])
            inputs.append(source["message"])
            self.assertNotIn("synthetic-cover", str(source))
            if reason := source.get("current_draft", {}).get("review_feedback"):
                extracted_feedback.append(reason)
            if oauth is not None:
                return oauth.respond(payload)
            result = next(responses)
            if payload["text"]["format"]["name"] == "event_revision":
                current = source["current_draft"]
                result = result | {
                    "changed_fields": [
                        key
                        for key, value in result.items()
                        if key != "missing" and value != current.get(key)
                    ]
                }
            return {"output": [{"content": [{"type": "output_text", "text": json.dumps(result)}]}]}

        current_time = datetime.fromisoformat(fixture["setup"]["now"])

        def clock() -> datetime:
            return current_time

        bot = AsyncMock()
        bot.defaults.tzinfo = None
        bot.get_file.return_value.download_as_bytearray.return_value = bytearray(b"author-photo")
        bot.username = "fixture_bot"
        bot.get_chat_member.return_value = MagicMock(status="member")
        bot.send_message.return_value = MagicMock(chat_id=701, message_id=10)
        return_attempts = 0

        async def send_message(*args: Any, **kwargs: Any) -> Any:
            nonlocal return_attempts
            if args and args[0] == 701 and "Админ вернул анонс" in args[1]:
                return_attempts += 1
                if return_attempts == 1:
                    raise NetworkError("fixture")
                return MagicMock(chat_id=701, message_id=21)
            if kwargs:
                return MagicMock(chat_id=701, message_id=10)
            message_id = 19 if "Не удалось уведомить автора" in args[1] else 27
            return MagicMock(chat_id=args[0], message_id=message_id)

        if return_for_edits:
            bot.send_message.side_effect = send_message
        calendar = AsyncMock()
        posts = AsyncMock()
        effects: list[str] = []

        async def calendar_create(*args: Any) -> str:
            effects.extend(("calendar_create", "calendar_confirmed"))
            return f"calendar-{args[0]}" if series else "calendar-1"

        async def post_send(*args: Any) -> str:
            effects.append("announcement_send")
            return "post-1"

        calendar.create.side_effect = calendar_create
        calendar.find.return_value = "calendar-1"
        posts.send.side_effect = post_send

        def raw_message(chat: int, message_id: int, *, system: bool = True) -> dict[str, Any]:
            return {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": chat, "type": "private"},
                "from": {"id": 99 if system else chat, "is_bot": system, "first_name": "Fixture"},
            }

        def preview(message_id: int, cover: str) -> Message:
            photo = [{"file_id": cover, "file_unique_id": cover, "width": 20, "height": 20}]
            return Message.de_json(raw_message(701, message_id) | {"photo": photo}, bot)

        bot.send_photo.side_effect = [
            preview(12, "cover-v1"),
            preview(14, "cover-v2"),
            *((NetworkError("fixture"),) if retry_review else ()),
            MagicMock(chat_id=admin, message_id=17),
        ]
        if return_for_edits:
            bot.send_photo.side_effect = [
                preview(12, "cover-v1"),
                preview(14, "cover-v2"),
                MagicMock(chat_id=admin, message_id=17),
                preview(23, "cover-v3"),
                MagicMock(chat_id=admin, message_id=25),
            ]
        render = AsyncMock(return_value=b"fake-png")
        with TemporaryDirectory() as tmp:
            store = SqliteEventProposalStore(Path(tmp) / "events.sqlite")
            prepare = PrepareEvent(store)
            publish = PublishEvent(calendar, posts, {"main": "702", "dnd": "703"}, clock, store)
            approval = TelegramEventApproval(
                prepare,
                publish,
                {"main": 702, "dnd": 703},
                EventDialogueStore(Path(tmp) / "events.sqlite"),
            )

            budget = AsyncMock() if implicit else None

            def application_at_restart() -> Any:
                intake = TelegramEventIntake(
                    prepare,
                    approval,
                    CodexEventExtractor(model, respond, VENUE_CODES),
                    render,
                    -100123,
                    clock,
                    EventDialogueStore(Path(tmp) / "events.sqlite"),
                    frozenset({"main", "dnd"}),
                )
                return build_application(
                    "123456:test-token",
                    -100123,
                    budget=budget,
                    events=approval,
                    event_intake=intake,
                )

            app = application_at_restart()
            context = MagicMock(bot=bot, args=[] if forwarded else [steps[0]["text"]])

            async def turn(index: int, parent: dict[str, Any] | None = None) -> None:
                step = steps[index]
                message = raw_message(int(step["actor_id"]), step["message_id"], system=False)
                message["text"] = step["text"]
                if index == 0 and not implicit:
                    message["text"] = "/event" if forwarded else "/event " + step["text"]
                    if forwarded:
                        message["reply_to_message"] = raw_message(701, 80, system=False) | {
                            "text": step["text"],
                            "forward_origin": {
                                "type": "hidden_user",
                                "date": 0,
                                "sender_user_name": "Original author",
                            },
                        }
                    message["entities"] = [{"type": "bot_command", "offset": 0, "length": 6}]
                if parent is not None:
                    message["reply_to_message"] = parent
                if author_photo and index == 2:
                    message["caption"] = message.pop("text")
                    message["photo"] = [
                        {
                            "file_id": "synthetic-cover",
                            "file_unique_id": "unique-cover",
                            "width": 40,
                            "height": 20,
                        }
                    ]
                update = Update.de_json({"update_id": index, "message": message}, bot)
                assert update is not None
                handler = next(h for h in app.handlers[0] if h.check_update(update))
                await handler.callback(update, context)

            await turn(0)
            self.assertIn("окончание", bot.send_message.await_args.kwargs["text"])
            app = application_at_restart()
            if long_caption:
                bot.send_message.return_value = MagicMock(chat_id=701, message_id=11)
            if budget is not None:
                budget_update = Update.de_json(
                    {
                        "update_id": 100,
                        "message": raw_message(701, 100, system=False) | {"text": budget_text},
                    },
                    bot,
                )
                assert budget_update is not None
                handler = next(h for h in app.handlers[0] if h.check_update(budget_update))
                await handler.callback(budget_update, context)
                budget.handle.assert_awaited_once_with(budget_update, bot)
            await turn(1, None if implicit else raw_message(701, 10))
            if long_caption:
                self.assertIn("Подпись не помещается", bot.send_message.await_args.kwargs["text"])
                self.assertEqual([], effects)
                bot.send_photo.assert_not_awaited()
                app = application_at_restart()
                await turn(1, raw_message(701, 11))
            app = application_at_restart()
            first_markup = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
            await turn(
                2,
                None
                if implicit
                else raw_message(701, 12) | {"reply_markup": first_markup.to_dict()},
            )
            author_markup = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
            if editorial_override:
                self.assertIn("как есть", author_markup.inline_keyboard[0][0].text)
            await turn(3, raw_message(701, 14) | {"reply_markup": author_markup.to_dict()})
            if retry_review:
                self.assertIn(
                    "Доставка админу не подтверждена", bot.send_message.await_args.args[1]
                )
                self.assertEqual([], effects)
                replies = EventDialogueStore(Path(tmp) / "events.sqlite")
                target = replies.approval(701, 14)
                assert target is not None
                reopened = TelegramEventApproval(prepare, publish, {"main": 702}, replies)
                await reopened.apply(target, "701", 701, bot)
            review = bot.send_photo.await_args.kwargs
            self.assertEqual((admin, "cover-v2"), (review["chat_id"], review["photo"]))
            expected_channel = "Чёрный Лёд" if channel == "main" else "Подземелья и хакеры"
            self.assertIn(expected_channel, author_markup.inline_keyboard[0][0].text)
            pending = EventDialogueStore(Path(tmp) / "events.sqlite").approval(admin, 17)
            assert pending is not None
            photo_count = bot.send_photo.await_count
            reopened = TelegramEventApproval(
                prepare,
                publish,
                {"main": 702, "dnd": 703},
                EventDialogueStore(Path(tmp) / "events.sqlite"),
            )
            await reopened.apply(
                EventApprovalReply("author", pending.proposal_id, pending.revision), "701", 701, bot
            )
            self.assertEqual(photo_count, bot.send_photo.await_count)
            self.assertIn("уже на проверке", bot.send_message.await_args.args[1])
            await approval.apply(pending, str(other_admin), other_admin, bot)
            self.assertEqual([], effects)
            app = application_at_restart()
            if implicit:
                bot.answer_callback_query.side_effect = NetworkError("fixture")
                update = Update.de_json(
                    {
                        "update_id": 101,
                        "callback_query": {
                            "id": "admin-101",
                            "from": raw_message(admin, 101, system=False)["from"],
                            "chat_instance": "fixture",
                            "message": raw_message(admin, 17),
                            "data": f"event:admin:{pending.proposal_id}:{pending.revision}",
                        },
                    },
                    bot,
                )
                assert update is not None
                callback = next(h for h in app.handlers[0] if h.check_update(update))
                await callback.callback(update, context)
                bot.answer_callback_query.assert_awaited_once()
            else:
                await turn(4, None if unthreaded_review else raw_message(admin, 17))
            if return_for_edits:
                self.assertIn("Не удалось уведомить автора", bot.send_message.await_args.args[1])
                with self.assertRaises(ValueError):
                    await publish.execute(pending.proposal_id, str(admin), pending.revision)
                with self.assertRaises(ValueError):
                    prepare.approve_preview(pending.proposal_id, "701", pending.revision + 1)
                self.assertEqual([], effects)
                app = application_at_restart()
                if recover_via_button:
                    update = Update.de_json(
                        {
                            "update_id": 21,
                            "callback_query": {
                                "id": "edit-21",
                                "from": raw_message(701, 21, system=False)["from"],
                                "chat_instance": "fixture",
                                "message": raw_message(701, 21),
                                "data": f"event:edit:{pending.proposal_id}:{pending.revision + 1}",
                            },
                        },
                        bot,
                    )
                    assert update is not None
                    callback = next(h for h in app.handlers[0] if h.check_update(update))
                    await callback.callback(update, context)
                    self.assertEqual(1, return_attempts)
                else:
                    await turn(5, raw_message(admin, 19))
                    self.assertEqual(2, return_attempts)
                app = application_at_restart()
                await turn(6, raw_message(701, 21))
                await turn(7, raw_message(701, 23))
                review = bot.send_photo.await_args.kwargs
                self.assertIn(
                    expected["description"] if neutral_after_return else "Оборудование выдаём",
                    visible_caption(review["caption"]),
                )
                self.assertEqual([], effects)
                await turn(8, raw_message(admin, 25))
                self.assertEqual([] if neutral_after_return else [feedback], extracted_feedback)
            if schedule:
                self.assertIn("17.12.2026 в 16:00", bot.send_message.await_args.args[1])
                self.assertEqual(["calendar_create", "calendar_confirmed"], effects)
                self.assertEqual([], await publish.publish_due())
                current_time = datetime.fromisoformat(planned)
                due = await publish.publish_due()
                self.assertEqual("post-1", due[0][1].post_ref)

        indices: tuple[int, ...] = (
            (0, 1, 2, 2, 3, 4, 5, 6, 7, 8) if return_for_edits else (0, 1, 2, 2, 3, 4)
        )
        if author_photo:
            indices = (0, 1, 2, 3, 4, 5, 6, 7, 8)
        if implicit:
            indices = (0, 1, 2, 3)
        if neutral_after_return:
            indices = tuple(index for index in indices if index != 6)
        if recover_via_button:
            indices = tuple(index for index in indices if index != 5)
        if long_caption:
            indices = (0, 1, *indices[1:])
        self.assertEqual([steps[i]["text"] for i in indices], inputs)
        if series:
            self.assertEqual(
                ["calendar_create", "calendar_confirmed"] * 3 + ["announcement_send"], effects
            )
            for date in ("18.12.2026", "25.12.2026", "01.01.2027"):
                self.assertIn(date, review["caption"])
            self.assertEqual(3, calendar.create.await_count)
        else:
            self.assertEqual(expected["recorded_boundaries"], effects)
        render_call = render.await_args
        assert render_call is not None
        self.assertEqual("green", render_call.args[1])
        self.assertEqual(channel, render_call.args[3])
        self.assertEqual("mono", render_call.args[4])
        if author_photo:
            self.assertEqual(None if neutral_after_return else b"author-photo", render_call.args[2])
            self.assertEqual(
                ["synthetic-cover"]
                if neutral_after_return
                else ["synthetic-cover", "synthetic-cover"],
                [call.args[0] for call in bot.get_file.await_args_list],
            )
        if channel == "dnd":
            self.assertIn("📅 <b>Дата: 18.12.2026 19:00 – 21:00</b>", review["caption"])
        else:
            self.assertIn("пятница, 18 декабря 2026", review["caption"])
        self.assertIn("4000 ₸", review["caption"])
        self.assertNotIn(
            "60%",
            str(
                (bot.send_photo.await_args_list, render.await_args_list, calendar.create.await_args)
            ),
        )
        self.assertNotIn(
            "RETURN-PRIVATE", str((bot.send_photo.await_args_list, calendar.create.await_args))
        )
        posts.send.assert_awaited_once_with(
            channel, review["caption"], "cover-v3" if return_for_edits else "cover-v2"
        )
