from collections.abc import Awaitable, Callable
from datetime import datetime
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.domain.event_proposal import EventPreview, Participation, PublicEvent
from telegram import Bot, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from hackerspace_agent.adapters.event_codex import CodexEventExtractor
from hackerspace_agent.budget_loop import Json
from hackerspace_agent.infrastructure.event_caption import fits_photo_caption
from hackerspace_agent.infrastructure.event_dialogue_store import (
    EventApprovalReply,
    EventDialogueStore,
    IntakeDraft,
)
from hackerspace_agent.infrastructure.event_telegram import TelegramEventApproval

_FIELDS = {
    "title": "название",
    "description": "описание",
    "starts_at": "начало",
    "ends_at": "окончание",
    "venue_code": "помещение или выезд",
    "venue": "место",
}
_CHANNEL_LABELS = {"main": "Чёрный Лёд", "dnd": "Подземелья и хакеры"}
_ALMATY = ZoneInfo("Asia/Almaty")


class TelegramEventIntake:
    def __init__(
        self,
        prepare: PrepareEvent,
        approve: TelegramEventApproval,
        extract: CodexEventExtractor,
        render: Callable[[PublicEvent, str | None, bytes | None], Awaitable[bytes]],
        resident_chat_id: int,
        clock: Callable[[], datetime],
        replies: EventDialogueStore,
        channels: frozenset[str] = frozenset({"main"}),
    ) -> None:
        self._prepare = prepare
        self._approve = approve
        self._extract = extract
        self._render = render
        self._resident_chat_id = resident_chat_id
        self._clock = clock
        self._replies = replies
        self._channels = channels

    def _approval_target(self, message: Message) -> EventApprovalReply | None:
        parent = message.reply_to_message
        if parent is None:
            return None
        return self._replies.approval(message.chat_id, parent.message_id)

    def matches(self, message: Message) -> bool:
        parent = message.reply_to_message
        return parent is not None and (
            self._replies.get(message.chat_id, parent.message_id) is not None
            or self._approval_target(message) is not None
        )

    async def start(self, message: Message, bot: Bot, text: str) -> None:
        user = message.from_user
        if user is None or user.is_bot:
            return
        member = await bot.get_chat_member(self._resident_chat_id, user.id)
        if member.status not in {"member", "administrator", "creator"}:
            await message.reply_text("Подать событие может участник чата резидентов.")
            return
        draft = self._prepare.start(uuid4().hex, str(user.id))
        state = IntakeDraft(draft.proposal_id, 0, {})
        await self._advance(message, bot, text, state)

    async def reply(self, message: Message, bot: Bot) -> None:
        parent, user = message.reply_to_message, message.from_user
        if parent is None or user is None or user.is_bot:
            return
        text = message.text or message.caption or ""
        target = self._approval_target(message)
        if target is not None and target.action.startswith(
            ("amend_request:", "amend_author:", "amend_admin:")
        ):
            await self._approve.amendment_reply(message, bot, target)
            return
        if target is not None and target.action == "admin":
            decision = await self._extract.admin_decision(
                text, self._clock().astimezone(_ALMATY).isoformat()
            )
            await self._approve.apply_admin_decision(
                target, user.id, message.chat_id, bot, text, decision
            )
            return
        state = self._replies.get(message.chat_id, parent.message_id)
        if state is not None and text.strip().casefold().rstrip(".!") in {
            "отозвать заявку",
            "отзываю заявку",
        }:
            await self._approve.apply(
                EventApprovalReply("withdraw", state.proposal_id, state.revision),
                str(user.id),
                message.chat_id,
                bot,
            )
            return
        neutral_cover = (
            state is not None
            and not message.photo
            and text.strip().casefold().rstrip(".!") in {"убери фото", "нейтральная обложка"}
        )
        if (
            target is not None
            and text.strip()
            and not message.photo
            and not neutral_cover
            and await self._extract.approves(text, target.action)
        ):
            await self._approve.apply(target, str(user.id), message.chat_id, bot)
            return
        if state is None:
            await message.reply_text("Для одобрения ответьте на карточку или нажмите кнопку.")
            return
        if target is not None and target.action == "author":
            try:
                draft = self._prepare.begin_revision(
                    state.proposal_id, str(user.id), state.revision
                )
            except ValueError:
                await message.reply_text("Эта карточка устарела. Откройте последнюю версию.")
                return
            state = IntakeDraft(state.proposal_id, draft.revision, state.fields)
        else:
            latest = self._replies.draft_fields(state.proposal_id, state.revision)
            if latest:
                state = IntakeDraft(state.proposal_id, state.revision, latest)
        if neutral_cover:
            fields = dict(state.fields)
            fields.pop("cover_photo_id", None)
            state = IntakeDraft(state.proposal_id, state.revision, fields)
            text = ""
        await self._advance(message, bot, text, state)

    async def _advance(self, message: Message, bot: Bot, text: str, state: IntakeDraft) -> None:
        user = message.from_user
        assert user is not None
        previous = {key: value for key, value in state.fields.items() if key != "cover_photo_id"}
        fields = (
            await self._extract.extract(
                text, previous, self._clock().astimezone(_ALMATY).isoformat()
            )
            if text.strip()
            else previous
        )
        cover_photo = state.fields.get("cover_photo_id")
        if message.photo:
            cover_photo = message.photo[-1].file_id
        elif self._approval_target(message) is None and state.revision == 0:
            parent = message.reply_to_message
            if parent is not None and parent.photo:
                cover_photo = parent.photo[-1].file_id
        continuation = dict(fields)
        if feedback := state.fields.get("review_feedback"):
            continuation["review_feedback"] = feedback
        if isinstance(cover_photo, str):
            continuation["cover_photo_id"] = cover_photo
        missing = _missing_fields(fields)
        channel = fields.get("channel")
        if isinstance(channel, str) and channel not in self._channels:
            available = ", ".join(_CHANNEL_LABELS[key] for key in sorted(self._channels))
            missing.append(f"доступный канал для согласования ({available})")
        if missing:
            sent = await message.reply_text(
                "Уточните, пожалуйста: " + ", ".join(missing) + ".",
                reply_markup=ForceReply(selective=True),
            )
            self._replies.save(
                sent.chat_id,
                sent.message_id,
                IntakeDraft(state.proposal_id, state.revision, continuation),
            )
            return
        try:
            event = _public_event(fields)
        except ValueError:
            sent = await message.reply_text(
                "Проверьте время начала, окончания и стоимость.",
                reply_markup=ForceReply(selective=True),
            )
            self._replies.save(
                sent.chat_id,
                sent.message_id,
                IntakeDraft(state.proposal_id, state.revision, continuation),
            )
            return
        assert isinstance(channel, str)
        if event.starts_at <= self._clock():
            await message.reply_text("Событие уже началось. Обратитесь к админу.")
            return
        caption = _caption(event)
        if not fits_photo_caption(caption):
            sent = await message.reply_text(
                "Подпись не помещается под фото. "
                "Ответьте на это сообщение с более коротким описанием.",
                reply_markup=ForceReply(selective=True),
            )
            self._replies.save(
                sent.chat_id,
                sent.message_id,
                IntakeDraft(state.proposal_id, state.revision, continuation),
            )
            return
        color = fields.get("cover_date_color")
        photo = None
        if isinstance(cover_photo, str):
            attachment = await bot.get_file(cover_photo)
            photo = bytes(await attachment.download_as_bytearray())
        image = await self._render(event, color if isinstance(color, str) else None, photo)
        first = await bot.send_photo(
            chat_id=message.chat_id, photo=image, caption=caption, parse_mode="HTML"
        )
        draft = self._prepare.set_preview(
            state.proposal_id,
            str(user.id),
            state.revision,
            EventPreview(event, channel, caption, first.photo[-1].file_id),
        )
        self._replies.save_approval(
            first.chat_id,
            first.message_id,
            EventApprovalReply("author", draft.proposal_id, draft.revision),
        )
        await first.edit_reply_markup(
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"На проверку · {_CHANNEL_LABELS[channel]}",
                            callback_data=f"event:author:{draft.proposal_id}:{draft.revision}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "Отозвать заявку",
                            callback_data=f"event:withdraw:{draft.proposal_id}:{draft.revision}",
                        )
                    ],
                ]
            )
        )
        self._replies.save(
            first.chat_id,
            first.message_id,
            IntakeDraft(draft.proposal_id, draft.revision, continuation),
        )


def _participation(fields: dict[str, Json]) -> Participation:
    mode = fields.get("participation")
    return Participation(mode) if isinstance(mode, str) else Participation.PAID


def _missing_fields(fields: dict[str, Json]) -> list[str]:
    reported = fields.get("missing")
    reported = reported if isinstance(reported, list) else []
    missing = [label for key, label in _FIELDS.items() if not fields.get(key) or key in reported]
    if not isinstance(fields.get("channel"), str) or "channel" in reported:
        missing.append("канал для анонса")
    if "weekly_count" in reported or (
        "weekly_count" in fields and type(fields["weekly_count"]) is not int
    ):
        missing.append("сколько встреч в еженедельной серии, включая первую")
    if "participation" in reported:
        return [*missing, "можно ли прийти без оплаты"]
    if _participation(fields).requires_payment:
        if not fields.get("fee_kzt") or "fee_kzt" in reported:
            missing.append("цена")
        if not fields.get("payment_instructions") or "payment_instructions" in reported:
            missing.append("способ оплаты")
    return missing


def _public_event(fields: dict[str, Json]) -> PublicEvent:
    participation = _participation(fields)
    fee = fields.get("fee_kzt") if participation is not Participation.FREE else None
    if fee is not None and type(fee) is not int:
        raise ValueError("expected price in whole tenge")

    def text(key: str) -> str:
        value = fields.get(key)
        if not isinstance(value, str):
            raise ValueError(f"invalid {key}")
        return value.strip()

    weekly_count = fields.get("weekly_count", 1)
    if type(weekly_count) is not int:
        raise ValueError("the weekly series needs a meeting count")
    contact = fields.get("public_contact")
    payment = (
        fields.get("payment_instructions") if participation is not Participation.FREE else None
    )
    return PublicEvent(
        text("title"),
        text("description"),
        datetime.fromisoformat(text("starts_at")),
        datetime.fromisoformat(text("ends_at")),
        text("venue"),
        fee,
        payment.strip() if isinstance(payment, str) else None,
        contact if isinstance(contact, str) else None,
        text("venue_code"),
        participation,
        weekly_count,
    )


def _caption(event: PublicEvent) -> str:
    start, end = event.starts_at.astimezone(_ALMATY), event.ends_at.astimezone(_ALMATY)
    interval = f"{start:%d.%m.%Y %H:%M} – {end:%H:%M}"
    if end.date() != start.date():
        interval = f"{start:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}"
    lines = [
        f"<b>{escape(event.title)}</b>",
        "",
        escape(event.description),
        "",
        f"<b>{interval}</b>",
        escape(event.venue),
        f"<b>{escape(event.participation_label)}</b>",
    ]
    if event.weekly_count > 1:
        dates = ", ".join(
            f"{meeting.starts_at.astimezone(_ALMATY):%d.%m.%Y}"
            for _, meeting in event.meetings("series")
        )
        lines.insert(5, f"Еженедельно, {event.weekly_count} встреч · {dates}")
    if event.payment_instructions:
        lines[-1] += f" · {escape(event.payment_instructions)}"
    if event.public_contact:
        lines.append(escape(event.public_contact))
    return "\n".join(lines)
