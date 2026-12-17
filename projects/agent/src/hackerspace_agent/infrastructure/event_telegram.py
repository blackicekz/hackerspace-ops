import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from hackerspace_backend.application.event_store import PublicationStatus
from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.application.publish_event import EventPublicationResult, PublishEvent
from hackerspace_backend.domain.event_proposal import EventPreview, EventProposalDraft
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
    Update,
)
from telegram.error import BadRequest, TelegramError

from hackerspace_agent.budget_loop import Json
from hackerspace_agent.infrastructure.event_amendment_telegram import TelegramEventAmendments
from hackerspace_agent.infrastructure.event_dialogue_store import (
    EventApprovalReply,
    EventDialogueStore,
    IntakeDraft,
)

_LOG = logging.getLogger(__name__)


class TelegramEventAnnouncements:
    def __init__(self, bot: Bot, destinations: Mapping[str, int]) -> None:
        self._bot = bot
        self._destinations = destinations

    async def send(self, channel: str, caption: str, cover_ref: str) -> str | None:
        try:
            message = await self._bot.send_photo(
                chat_id=self._destinations[channel],
                photo=cover_ref,
                caption=caption,
                parse_mode="HTML",
            )
        except TelegramError as error:
            _LOG.warning(
                "Event announcement acknowledgement unavailable (%s)", type(error).__name__
            )
            return None
        return _post_reference(message.chat_id, message.message_id)

    async def mark(self, channel: str, post_ref: str, caption: str) -> bool:
        destination = self._destinations[channel]
        prefix = _post_reference(destination, 0).removesuffix("/0") + "/"
        message_number = post_ref.removeprefix(prefix)
        if (
            post_ref == message_number
            or not message_number.isascii()
            or not message_number.isdigit()
        ):
            return False
        message_id = int(message_number)
        if message_id <= 0:
            return False
        try:
            await self._bot.edit_message_caption(
                chat_id=destination, message_id=message_id, caption=caption, parse_mode="HTML"
            )
        except BadRequest as error:
            # Retrying the exact caption can return this after a successful edit timed out.
            return str(error).casefold().startswith("message is not modified")
        except TelegramError as error:
            _LOG.warning("Event post edit acknowledgement unavailable (%s)", type(error).__name__)
            return False
        return True

    async def send_notice(self, channel: str, text: str) -> str | None:
        try:
            message = await self._bot.send_message(chat_id=self._destinations[channel], text=text)
        except TelegramError as error:
            _LOG.warning("Event notice acknowledgement unavailable (%s)", type(error).__name__)
            return None
        return _post_reference(message.chat_id, message.message_id)


def _post_reference(chat_id: int, message_id: int) -> str:
    if chat_id < -(10**12):
        return f"https://t.me/c/{-chat_id - 10**12}/{message_id}"
    return f"{chat_id}/{message_id}"


class TelegramEventApproval:
    def __init__(
        self,
        prepare: PrepareEvent,
        publish: PublishEvent,
        admin_chats: Mapping[str, int],
        replies: EventDialogueStore | None = None,
        amendments: TelegramEventAmendments | None = None,
    ) -> None:
        self._prepare = prepare
        self._publish = publish
        self._admin_chats = admin_chats
        self._replies = replies
        self._amendments = amendments

    async def handle(self, update: Update, bot: Bot) -> None:
        query = update.callback_query
        if query is None or query.data is None or query.message is None:
            return
        _, action, proposal_id, version = query.data.split(":")
        actor_id = str(query.from_user.id)
        card = self._replies.group_card(proposal_id) if self._replies is not None else None
        if (
            card is not None
            and query.message.chat.id == card[0]
            and not self._prepare.is_author(proposal_id, actor_id)
        ):
            await query.answer("молодой человек, это не для вас написано", show_alert=True)
            return
        if action in {"change", "ms", "ma", "mw", "mc"} and self._amendments is not None:
            await self._amendments.callback(query, bot)
            return
        revision = int(version)
        if action == "edit":
            try:
                draft, preview = self._prepare.returned_preview(proposal_id, actor_id, revision)
                self._bind_return(query.message.chat.id, query.message.message_id, draft, preview)
            except ValueError:
                await query.answer("Эта карточка уже недоступна.")
                return
            await query.answer("Ответьте на сообщение с замечаниями.")
            return
        try:
            await query.answer()
        except TelegramError as error:
            _LOG.warning("Could not acknowledge event button (%s)", type(error).__name__)

        await self.apply(
            EventApprovalReply(action, proposal_id, revision), actor_id, query.message.chat.id, bot
        )

    async def apply(
        self, target: EventApprovalReply, actor_id: str, chat_id: int, bot: Bot
    ) -> None:
        action, proposal_id, revision = target.action, target.proposal_id, target.revision
        try:
            if action == "withdraw":
                self._prepare.withdraw(proposal_id, actor_id, revision)
                await bot.send_message(chat_id, "Заявка отозвана.")
                return
            if action == "author":
                draft = self._prepare.approve_preview(proposal_id, actor_id, revision)
                preview = draft.preview
                assert preview is not None
                admin_chat = self._admin_chats[preview.channel]
                review_target = EventApprovalReply("admin", proposal_id, revision)
                if self._replies is not None and self._replies.approval_delivered(
                    admin_chat, review_target
                ):
                    await bot.send_message(chat_id, "Анонс уже на проверке у админа.")
                    return
                try:
                    review = await bot.send_photo(
                        chat_id=admin_chat,
                        photo=preview.cover_ref,
                        caption=preview.caption,
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(
                            [
                                [
                                    InlineKeyboardButton(
                                        "Одобрить и опубликовать",
                                        callback_data=f"event:admin:{proposal_id}:{revision}",
                                    )
                                ]
                            ]
                        ),
                    )
                except TelegramError:
                    await bot.send_message(
                        chat_id, "Доставка админу не подтверждена. Нажмите «На проверку» ещё раз."
                    )
                    return
                if self._replies is not None:
                    self._replies.save_approval(review.chat_id, review.message_id, review_target)
                await bot.send_message(chat_id, "Анонс передан на проверку.")
                return

            result = await self._publish.execute(proposal_id, actor_id, revision)
        except ValueError:
            text = (
                "Эту заявку уже нельзя отозвать с этой карточки."
                if action == "withdraw"
                else "Одобрение этой карточки недоступно."
            )
            await bot.send_message(chat_id, text)
            return

        if self._amendments is None or not result.post_ref or result.cancelled:
            await bot.send_message(chat_id, _result_message(result))
        await self._offer_change(bot, target, actor_id, result)

    def active_reviews(
        self, actor_id: int, now: datetime
    ) -> list[tuple[EventApprovalReply, dict[str, Json]]]:
        if self._replies is None or actor_id not in self._admin_chats.values():
            return []
        reviews: list[tuple[EventApprovalReply, dict[str, Json]]] = []
        for target in self._replies.admin_reviews(actor_id):
            try:
                current = self._publish.inspect_approved(
                    target.proposal_id, target.revision, str(actor_id)
                )
            except ValueError:
                continue
            if (
                current.status
                not in (
                    PublicationStatus.DRAFT,
                    PublicationStatus.CALENDAR_PENDING,
                    PublicationStatus.CALENDAR_CONFIRMED,
                )
                or now >= current.next_publication_cutoff
            ):
                continue
            preview = current.draft.preview
            assert preview is not None
            reviews.append(
                (
                    target,
                    {
                        "title": preview.event.title,
                        "caption": preview.caption,
                        "open_question": current.open_question,
                        "publish_at": current.publish_at.isoformat()
                        if current.publish_at
                        else None,
                    },
                )
            )
        return reviews

    async def apply_admin_decision(
        self,
        target: EventApprovalReply,
        actor_id: int,
        chat_id: int,
        bot: Bot,
        text: str,
        decision: dict[str, Json],
    ) -> None:
        action = decision.get("action")
        args = (target.proposal_id, str(actor_id), target.revision)
        try:
            if action == "schedule":
                planned = decision.get("publish_at")
                if not isinstance(planned, str):
                    raise ValueError("missing publication time")
                result = await self._publish.execute(
                    *args, publish_at=datetime.fromisoformat(planned)
                )
            elif action in ("pause", "close"):
                result = self._publish.set_question(*args, text if action == "pause" else None)
                if action == "close" and not result.manual_required and not result.needs_new_time:
                    message = "Уточнение закрыто."
                    if result.publish_at is not None:
                        message += " Анонс остаётся в расписании."
                    await self._review_reply(bot, chat_id, target, message)
                    return
            elif action == "return":
                try:
                    await self._return_to_author(bot, args, text)
                except RuntimeError:
                    await self._review_reply(
                        bot,
                        chat_id,
                        target,
                        "Карточка возвращена. Не удалось уведомить автора. "
                        "Повторите тот же запрос.",
                    )
                    return
                await bot.send_message(chat_id, "Вернул карточку автору на доработку.")
                return
            elif action == "publish_now":
                result = await self._publish.execute(*args, publish_now=True)
            else:
                await self._review_reply(
                    bot,
                    chat_id,
                    target,
                    "Уточните, публикуем сейчас или в конкретные дату и время.",
                )
                return
        except ValueError:
            await self._review_reply(
                bot, chat_id, target, "Проверьте версию карточки и время публикации."
            )
            return
        if (
            action not in ("schedule", "publish_now")
            or self._amendments is None
            or not result.post_ref
            or result.cancelled
        ):
            await self._review_reply(bot, chat_id, target, _result_message(result))
        if action in ("schedule", "publish_now"):
            await self._offer_change(bot, target, str(actor_id), result)

    async def amendment_reply(self, message: Message, bot: Bot, target: EventApprovalReply) -> None:
        if self._amendments is not None:
            await self._amendments.reply(message, bot, target)

    async def _offer_change(
        self, bot: Bot, target: EventApprovalReply, actor_id: str, result: EventPublicationResult
    ) -> None:
        if self._amendments is None or not result.calendar_ref or result.cancelled:
            return
        if result.pending or result.paused or result.manual_required:
            await self._amendments.notify_calendar(
                bot, target.proposal_id, target.revision, actor_id, _result_message(result)
            )
            return
        await self._amendments.offer(
            bot, target.proposal_id, target.revision, actor_id, _result_message(result)
        )

    async def _return_to_author(self, bot: Bot, args: tuple[str, str, int], feedback: str) -> None:
        replies = self._replies
        if replies is None:
            raise ValueError("author intake is not configured")
        proposal_id, _, revision = args
        draft, preview = self._publish.return_for_revision(*args, feedback)
        if replies.draft_fields(proposal_id, draft.revision):
            return
        intro = "Админ вернул анонс на доработку. Ответьте на это сообщение с правками."
        message = f"{intro}\n\n{feedback}"
        if len(message.encode("utf-16-le")) > 8192:
            message = feedback
        group_card = replies.group_card(proposal_id)
        destination = group_card[0] if group_card else int(draft.author_id)
        try:
            sent = await bot.send_message(
                destination,
                message,
                reply_parameters=ReplyParameters(group_card[1]) if group_card else None,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Продолжить доработку",
                                callback_data=f"event:edit:{proposal_id}:{draft.revision}",
                            )
                        ]
                    ]
                ),
            )
        except TelegramError as error:
            _LOG.warning("Could not deliver event revision request (%s)", type(error).__name__)
            raise RuntimeError("revision request could not reach author") from error
        self._bind_return(sent.chat_id, sent.message_id, draft, preview)

    def _bind_return(
        self, chat_id: int, message_id: int, draft: EventProposalDraft, preview: EventPreview
    ) -> None:
        replies = self._replies
        feedback = draft.returned_feedback
        if replies is None or feedback is None:
            raise ValueError("author intake is not configured for this chat")
        group_card = replies.group_card(draft.proposal_id)
        destination = group_card[0] if group_card else int(draft.author_id)
        if chat_id != destination:
            raise ValueError("author intake is not configured for this chat")
        if replies.get(chat_id, message_id) is not None:
            return
        event = preview.event
        fields: dict[str, Json] = {
            "title": event.title,
            "description": event.description,
            "starts_at": event.starts_at.isoformat(),
            "ends_at": event.ends_at.isoformat(),
            "venue": event.venue,
            "venue_code": event.venue_code,
            "channel": preview.channel,
            "public_contact": event.public_contact,
            "speaker": event.speaker,
            "game_system": event.game_system,
            "difficulty": event.difficulty,
            "preparation": event.preparation,
            "open_seats": event.open_seats,
            "venue_url": event.venue_url,
            "description_highlight": event.description_highlight,
            "dnd_emoji": {**event.dnd_emoji} if event.dnd_emoji else None,
            "payment_instructions": event.payment_instructions,
            "fee_kzt": event.fee_kzt,
            "participation": event.participation.value,
            "weekly_count": event.weekly_count,
            "cover_date_color": replies.draft_fields(draft.proposal_id, draft.revision - 1).get(
                "cover_date_color"
            ),
            "cover_font": replies.draft_fields(draft.proposal_id, draft.revision - 1).get(
                "cover_font"
            ),
            "cover_photo_id": replies.draft_fields(draft.proposal_id, draft.revision - 1).get(
                "cover_photo_id"
            ),
            "review_feedback": feedback,
        }
        latest = replies.draft_fields(draft.proposal_id, draft.revision)
        replies.save(
            chat_id, message_id, IntakeDraft(draft.proposal_id, draft.revision, latest or fields)
        )

    async def _review_reply(
        self, bot: Bot, chat_id: int, target: EventApprovalReply, text: str
    ) -> None:
        sent = await bot.send_message(chat_id, text)
        if self._replies is not None:
            self._replies.save_approval(sent.chat_id, sent.message_id, target)

    async def recover_scheduled_notices(self, bot: Bot) -> None:
        if self._amendments is None:
            return
        for proposal, result in self._publish.confirmed_scheduled():
            if proposal.approved_by is not None:
                await self._amendments.notify_scheduled(
                    bot, proposal, proposal.approved_by, _result_message(result)
                )

    async def run_scheduled(self, bot: Bot) -> None:
        while True:
            try:
                await self.recover_scheduled_notices(bot)
                for proposal, result in await self._publish.publish_due():
                    post_unconfirmed = (
                        result.pending and result.calendar_ref and result.publish_at is None
                    )
                    if (result.post_ref or result.manual_required or post_unconfirmed) and (
                        proposal.approved_by
                    ):
                        try:
                            await bot.send_message(
                                int(proposal.approved_by), _result_message(result)
                            )
                        except TelegramError as error:
                            _LOG.warning(
                                "Scheduled admin notification failed (%s)", type(error).__name__
                            )
                        await self._offer_change(
                            bot,
                            EventApprovalReply(
                                "admin", proposal.draft.proposal_id, proposal.draft.revision
                            ),
                            proposal.approved_by,
                            result,
                        )
            except (OSError, TelegramError) as error:
                _LOG.warning("Scheduled event operation failed (%s)", type(error).__name__)
            await asyncio.sleep(30)


def _result_message(result: EventPublicationResult) -> str:
    if result.venue_busy:
        message = "Это помещение уже занято. Выберите другое место или время."
    elif result.cancelled:
        message = "Событие отменено."
    elif result.manual_required:
        message = "Встреча уже началась. Нужна ручная проверка."
    elif result.paused:
        message = "Публикация на паузе до закрытия уточнений."
    elif result.needs_new_time:
        message = "Уточнение закрыто. Выберите новое время или публикацию сейчас."
    elif result.pending and result.calendar_ref is not None:
        message = "Событие внесено в календарь. Публикация в канале ещё не подтверждена."
    elif result.pending:
        message = "Ожидается сверка результата."
    elif result.publish_at is not None:
        planned = result.publish_at.astimezone(ZoneInfo("Asia/Almaty"))
        message = f"Анонс запланирован на {planned:%d.%m.%Y в %H:%M} по Алматы."
    else:
        message = "Анонс опубликован."
    if result.series_calendar_refs:
        message += f" Подтверждено встреч в календаре: {len(result.series_calendar_refs)}."
    if result.calendar_ref is not None:
        message += f" Календарь: {result.calendar_ref}."
    if result.post_ref is not None:
        message += f" Пост: {result.post_ref}."
    return message
