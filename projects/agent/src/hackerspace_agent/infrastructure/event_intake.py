from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from html import escape
from logging import getLogger
from re import IGNORECASE, search
from re import escape as regex_escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from hackerspace_backend.application.prepare_event import EventDraftForbidden, PrepareEvent
from hackerspace_backend.domain.event_proposal import EventPreview, Participation, PublicEvent
from telegram import (
    Bot,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)
from telegram.error import TelegramError

from hackerspace_agent.adapters.event_codex import DND_EMOJI_DEFAULTS, CodexEventExtractor
from hackerspace_agent.budget_loop import Json
from hackerspace_agent.infrastructure.event_caption import (
    editorial_warnings,
    fits_photo_caption,
    map_url,
)
from hackerspace_agent.infrastructure.event_dialogue_store import (
    EventApprovalReply,
    EventDialogueStore,
    IntakeDraft,
)
from hackerspace_agent.infrastructure.event_telegram import TelegramEventApproval
from hackerspace_agent.resources import BLACK_ICE_STREET_ADDRESS

_OPTIONAL_DONATION_QUESTION = "Уточните, пожалуйста: можно ли прийти без оплаты."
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
_BLACK_ICE_DIRECTIONS = "https://t.me/blackicehackerspace/115"
_EDITORIAL_OVERRIDE = r"как есть|оставь(?:те)? так|так и задумано|игнорир|несмотря на замечания"


class TelegramEventIntake:
    def __init__(
        self,
        prepare: PrepareEvent,
        approve: TelegramEventApproval,
        extract: CodexEventExtractor,
        render: Callable[
            [PublicEvent, str | None, bytes | None, str, str | None], Awaitable[bytes]
        ],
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

    async def route_group(self, message: Message, bot: Bot) -> bool:
        if message.chat_id != self._resident_chat_id:
            return False
        user = message.from_user
        if user is None or user.is_bot:
            return False
        if self.matches(message):
            await self.reply(message, bot)
            return True
        text = (message.text or "").strip()
        mention = search(rf"(?<!\w)@{regex_escape(bot.username)}(?!\w)", text, IGNORECASE)
        if mention is None:
            return False
        text = (text[: mention.start()] + text[mention.end() :]).strip(" ,")
        try:
            is_event = await self._extract.wants_new_event(text)
        except (OSError, ValueError):
            getLogger(__name__).warning("Could not classify group event intake")
            return False
        if not is_event:
            return False
        await self.start(message, bot, text)
        return True

    async def route_private(self, message: Message, bot: Bot) -> bool:
        user = message.from_user
        text = (message.text or "").strip()
        if user is None or user.is_bot or not text or message.effective_attachment:
            return False
        if message.chat_id == user.id and message.reply_to_message is None:
            now = self._clock().astimezone(_ALMATY)
            reviews = self._approve.active_reviews(user.id, now)
            if reviews:
                decision = await self._extract.admin_decision(
                    text, now.isoformat(), [context for _, context in reviews]
                )
                action = decision.get("action")
                if action != "other":
                    if len(reviews) > 1:
                        await message.reply_text(
                            "На проверке несколько анонсов. Ответьте на нужную карточку."
                        )
                    else:
                        target, context = reviews[0]
                        if action == "unclear":
                            await message.reply_text(
                                f"Речь об анонсе «{context['title']}». Что с ним сделать?"
                            )
                        else:
                            await self._approve.apply_admin_decision(
                                target, user.id, message.chat_id, bot, text, decision
                            )
                    return True
        state = self._replies.latest(message.chat_id)
        draft = (
            self._prepare.current_author_draft(state.proposal_id, str(user.id))
            if state is not None
            else None
        )
        if state is not None and draft is not None and state.revision != draft.revision:
            state = None
        try:
            if state is not None and draft is not None:
                fields = {
                    key: value
                    for key, value in state.fields.items()
                    if key not in {"cover_photo_id", "editorial_warnings"}
                }
                intent = await self._extract.draft_intent(text, fields)
            else:
                intent = "new" if await self._extract.wants_new_event(text) else "other"
        except (OSError, ValueError):
            getLogger(__name__).warning("Could not classify event intake")
            return False
        if state is not None and draft is not None and intent == "approve":
            if (
                draft.preview is not None
                and state.fields.get("editorial_warnings")
                and search(_EDITORIAL_OVERRIDE, text.casefold())
            ):
                await self._approve.apply(
                    EventApprovalReply("author", state.proposal_id, state.revision),
                    str(user.id),
                    message.chat_id,
                    bot,
                )
            else:
                await message.reply_text("Для одобрения ответьте на карточку или нажмите кнопку.")
            return True
        if state is not None and draft is not None and intent == "continue":
            if draft.preview is not None:
                revised = self._prepare.begin_revision(
                    state.proposal_id, str(user.id), state.revision
                )
                state = IntakeDraft(state.proposal_id, revised.revision, state.fields)
            if text.casefold().rstrip(".!") in {"убери фото", "нейтральная обложка"}:
                fields = dict(state.fields)
                fields.pop("cover_photo_id", None)
                state = IntakeDraft(state.proposal_id, state.revision, fields)
                text = ""
            await self._advance(message, bot, text, state)
            return True
        if intent != "new":
            return False
        await self.start(message, bot, text)
        return True

    async def start(self, message: Message, bot: Bot, text: str) -> None:
        user = message.from_user
        if user is None or user.is_bot:
            return
        try:
            member = await bot.get_chat_member(self._resident_chat_id, user.id)
            verified = member.status in {"member", "administrator", "creator"}
        except TelegramError:
            getLogger(__name__).warning("Could not verify event submitter membership")
            verified = False
        try:
            draft = self._prepare.start(uuid4().hex, str(user.id), verified_resident=verified)
        except EventDraftForbidden:
            await message.reply_text("Подать событие может участник чата резидентов.")
            return
        state = IntakeDraft(draft.proposal_id, 0, {})
        if message.chat_id == self._resident_chat_id:
            self._replies.save(message.chat_id, message.message_id, state)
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
        in_group = message.chat_id == self._resident_chat_id
        draft = None
        if in_group and state is not None:
            draft = self._prepare.current_author_draft(state.proposal_id, str(user.id))
            if draft is None:
                return
            reply_revision = state.revision
            fields = self._replies.draft_fields(state.proposal_id, draft.revision) or state.fields
            state = IntakeDraft(state.proposal_id, draft.revision, fields)
            target = None
            if (
                draft.preview is not None
                and draft.returned_feedback is None
                and reply_revision == draft.revision
                and parent.from_user is not None
                and parent.from_user.id == bot.id
            ):
                target = EventApprovalReply("author", draft.proposal_id, draft.revision)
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
            if (
                target.action == "author"
                and state is not None
                and state.fields.get("editorial_warnings")
                and not search(_EDITORIAL_OVERRIDE, text.casefold())
            ):
                await message.reply_text(
                    "Есть замечания к оформлению. Если это задумано, ответьте на афишу "
                    "«Отправь на проверку как есть» или нажмите соответствующую кнопку."
                )
                return
            await self._approve.apply(target, str(user.id), message.chat_id, bot)
            return
        if state is None:
            await message.reply_text("Для одобрения ответьте на карточку или нажмите кнопку.")
            return
        if (target is not None and target.action == "author") or (
            in_group and draft is not None and draft.preview is not None
        ):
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
        if in_group:
            self._replies.save(message.chat_id, message.message_id, state)
        await self._advance(message, bot, text, state)

    async def _advance(self, message: Message, bot: Bot, text: str, state: IntakeDraft) -> None:
        user = message.from_user
        assert user is not None
        previous = {
            key: value
            for key, value in state.fields.items()
            if key not in {"cover_photo_id", "editorial_warnings"}
        }
        parent = message.reply_to_message
        if (
            parent is not None
            and parent.from_user is not None
            and parent.from_user.id == bot.id
            and parent.text == _OPTIONAL_DONATION_QUESTION
            and _missing_fields(previous) == ["можно ли прийти без оплаты"]
            and text.strip().casefold().rstrip(".!") == "да"
        ):
            fields = previous | {"participation": Participation.DONATION.value, "missing": []}
        else:
            if (
                parent is not None
                and parent.from_user is not None
                and parent.from_user.id == bot.id
                and parent.text == _OPTIONAL_DONATION_QUESTION
                and text.strip()
            ):
                text = f"Вопрос бота: можно ли прийти без оплаты? Ответ организатора: {text}"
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
        elif (
            message.chat_id != self._resident_chat_id
            and self._approval_target(message) is None
            and state.revision == 0
            and parent is not None
            and parent.photo
        ):
            cover_photo = parent.photo[-1].file_id
        fields = _resolve_event_times(fields)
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
                _OPTIONAL_DONATION_QUESTION
                if missing == ["можно ли прийти без оплаты"]
                else "Уточните, пожалуйста: " + ", ".join(missing) + ".",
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
        caption = _caption(event, channel)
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
        highlight = event.description_highlight
        warnings = (
            editorial_warnings(
                caption, has_emphasis=bool(highlight and highlight in event.description)
            )
            if channel == "main"
            else []
        )
        if warnings:
            continuation["editorial_warnings"] = True
        color = fields.get("cover_date_color")
        font = fields.get("cover_font")
        photo = None
        if isinstance(cover_photo, str):
            attachment = await bot.get_file(cover_photo)
            photo = bytes(await attachment.download_as_bytearray())
        image = await self._render(
            event,
            color if isinstance(color, str) else None,
            photo,
            channel,
            font if isinstance(font, str) else None,
        )
        in_group = message.chat_id == self._resident_chat_id
        card = self._replies.group_card(state.proposal_id) if in_group else None
        if card is None:
            first = await bot.send_photo(
                chat_id=message.chat_id,
                message_thread_id=message.message_thread_id if in_group else None,
                reply_parameters=ReplyParameters(message.message_id) if in_group else None,
                photo=image,
                caption=caption,
                parse_mode="HTML",
            )
            if in_group:
                self._replies.save_group_card(state.proposal_id, first.chat_id, first.message_id)
        else:
            edited = await bot.edit_message_media(
                chat_id=card[0],
                message_id=card[1],
                media=InputMediaPhoto(image, caption=caption, parse_mode="HTML"),
            )
            if not isinstance(edited, Message):
                raise ValueError("group announcement edit returned no message")
            first = edited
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
                            f"На проверку как есть · {_CHANNEL_LABELS[channel]}"
                            if warnings
                            else f"На проверку · {_CHANNEL_LABELS[channel]}",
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
        if in_group:
            self._replies.save(
                message.chat_id,
                message.message_id,
                IntakeDraft(draft.proposal_id, draft.revision, continuation),
            )
        if warnings:
            try:
                notice = await (message if in_group else first).reply_text(
                    "Замечания к анонсу:\n"
                    + "\n".join(f"• {warning}" for warning in warnings)
                    + "\n\nМожно поправить их или отправить афишу на проверку как есть."
                )
                if in_group:
                    self._replies.save(
                        notice.chat_id,
                        notice.message_id,
                        IntakeDraft(draft.proposal_id, draft.revision, continuation),
                    )
            except TelegramError:
                getLogger(__name__).warning("Could not deliver announcement lint warnings")
        elif in_group:
            notice = await message.reply_text("Карточка обновлена." if card else "Карточка готова.")
            self._replies.save(
                notice.chat_id,
                notice.message_id,
                IntakeDraft(draft.proposal_id, draft.revision, continuation),
            )


def _participation(fields: dict[str, Json]) -> Participation:
    mode = fields.get("participation")
    return Participation(mode) if isinstance(mode, str) else Participation.PAID


def _resolve_event_times(fields: dict[str, Json]) -> dict[str, Json]:
    local_date = fields.get("local_date")
    if not isinstance(local_date, str):
        return fields
    try:
        day = date.fromisoformat(local_date)
    except ValueError:
        return fields
    resolved: dict[str, Json] = {}
    for field, clock_field in (("starts_at", "start_local_time"), ("ends_at", "end_local_time")):
        clock = fields.get(clock_field)
        if fields.get(field) or not isinstance(clock, str):
            continue
        try:
            instant = datetime.combine(day, time.fromisoformat(clock), _ALMATY)
            start = resolved.get("starts_at", fields.get("starts_at"))
            if field == "ends_at" and isinstance(start, str):
                parsed_start = datetime.fromisoformat(start)
                if parsed_start.tzinfo is not None and instant < parsed_start:
                    instant += timedelta(days=1)
        except ValueError:
            continue
        resolved[field] = instant.isoformat()
    if not resolved:
        return fields
    missing = fields.get("missing")
    return (
        fields
        | resolved
        | {
            "missing": [
                key
                for key in missing
                if isinstance(key, str) and key not in resolved and key != "local_date"
            ]
            if isinstance(missing, list)
            else [],
        }
    )


def _missing_fields(fields: dict[str, Json]) -> list[str]:
    reported = fields.get("missing")
    reported = reported if isinstance(reported, list) else []
    missing = [label for key, label in _FIELDS.items() if not fields.get(key) or key in reported]
    if not fields.get("local_date") and (
        "local_date" in reported
        or (
            fields.get("start_local_time")
            and fields.get("end_local_time")
            and not fields.get("starts_at")
        )
    ):
        missing = [label for label in missing if label not in {"начало", "окончание"}]
        missing.append("дату события")
    if not isinstance(fields.get("channel"), str) or "channel" in reported:
        missing.append("канал для анонса")
    if "weekly_count" in reported or (
        "weekly_count" in fields and type(fields["weekly_count"]) is not int
    ):
        missing.append("сколько встреч в еженедельной серии, включая первую")
    if "participation" in reported:
        return [*missing, "можно ли прийти без оплаты"]
    if _participation(fields).requires_payment and (
        not fields.get("fee_kzt") or "fee_kzt" in reported
    ):
        missing.append("цена")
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

    def optional_text(key: str) -> str | None:
        value = fields.get(key)
        return value.strip() or None if isinstance(value, str) else None

    seats = fields.get("open_seats")
    if seats is not None and (type(seats) is not int or seats < 0):
        raise ValueError("invalid number of open seats")
    contact = fields.get("public_contact")
    payment = (
        fields.get("payment_instructions") if participation is not Participation.FREE else None
    )
    emoji = fields.get("dnd_emoji")
    emoji_overrides = {}
    if isinstance(emoji, dict):
        emoji_overrides = {
            key: value.strip()
            for key, value in emoji.items()
            if key in DND_EMOJI_DEFAULTS and isinstance(value, str) and value.strip()
        }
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
        speaker=optional_text("speaker"),
        game_system=optional_text("game_system"),
        difficulty=optional_text("difficulty"),
        preparation=optional_text("preparation"),
        open_seats=seats,
        venue_url=map_url(fields.get("venue_url")),
        description_highlight=optional_text("description_highlight"),
        dnd_emoji=emoji_overrides or None,
    )


def _highlight(description: str, phrase: str | None) -> str:
    if not phrase or phrase not in description:
        return escape(description)
    before, _, after = description.partition(phrase)
    return f"{escape(before)}<b>{escape(phrase)}</b>{escape(after)}"


def _caption(event: PublicEvent, channel: str = "main") -> str:
    start, end = event.starts_at.astimezone(_ALMATY), event.ends_at.astimezone(_ALMATY)
    weekdays = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
    months = (
        "января",
        "февраля",
        "марта",
        "апреля",
        "мая",
        "июня",
        "июля",
        "августа",
        "сентября",
        "октября",
        "ноября",
        "декабря",
    )
    date_label = f"{weekdays[start.weekday()]}, {start.day} {months[start.month - 1]} {start.year}"
    time_label = f"{start:%H:%M} – {end:%H:%M}"
    if end.date() != start.date():
        date_label = f"{start:%d.%m.%Y} – {end:%d.%m.%Y}"
        time_label = f"{start:%d.%m %H:%M} – {end:%d.%m %H:%M}"
    is_game = channel == "dnd"
    venue = event.venue
    if event.venue_code not in (None, "off-site") and "жибек" not in venue.casefold():
        venue += f", Алматы, {BLACK_ICE_STREET_ADDRESS}"
    title = " ".join(event.title.split())

    def icon(slot: str) -> str:
        custom = (event.dnd_emoji or {}).get(slot)
        return escape(custom or DND_EMOJI_DEFAULTS[slot])

    title_prefix = f"{icon('title')} " if is_game else ""
    lines = [
        f"{title_prefix}<b>{escape(title)}</b>",
        "",
        _highlight(event.description, event.description_highlight),
    ]
    location = escape(venue)
    link = map_url(event.venue_url) if event.venue_code == "off-site" else _BLACK_ICE_DIRECTIONS
    if link and (event.venue_code is not None or event.venue_url):
        location = f'<a href="{escape(link, quote=True)}">{location}</a>'

    preparation = event.preparation
    if preparation and preparation.rstrip(".!?").casefold() in event.description.casefold():
        preparation = None
    if is_game:
        schedule = f"{start:%d.%m.%Y} {time_label}"
        if end.date() != start.date():
            schedule = f"{start:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}"
        price = event.participation_label
        if event.participation in (Participation.PAID, Participation.MINIMUM):
            price = price.removeprefix("Вход ")
        lines.append("")
        for slot, label, value in (
            ("date", "Дата", schedule),
            ("gm", "ГМ", event.speaker),
            ("system", "Система", event.game_system),
            ("difficulty", "Сложность", event.difficulty),
            ("price", "Стоимость", price),
            ("seats", "Свободных мест", event.open_seats),
            ("preparation", "Подготовка", preparation),
        ):
            if value is not None:
                lines.append(f"{icon(slot)} <b>{label}: {escape(str(value))}</b>")
        lines.append(f"{icon('venue')} <b>Где:</b> {location}")
    else:
        for label, value in (
            ("Спикер", event.speaker),
            ("Система", event.game_system),
            ("Сложность", event.difficulty),
            ("Свободных мест", event.open_seats),
        ):
            if value is not None:
                lines.append(f"<b>{label}</b> · {escape(str(value))}")
        if preparation:
            lines.extend(("", f"<b>Подготовка</b> · {escape(preparation)}"))
        lines.extend(
            (
                "",
                f"🎟 Вход: <b>{escape(event.participation_label.removeprefix('Вход '))}</b>",
                f"📅 Когда: <b>{date_label}</b>",
                f"🕒 Время: <b>{time_label}</b>",
                f"📍 Где: {location}",
            )
        )
    if event.weekly_count > 1:
        dates = ", ".join(
            f"{meeting.starts_at.astimezone(_ALMATY):%d.%m.%Y}"
            for _, meeting in event.meetings("series")
        )
        lines.append(f"Еженедельно, {event.weekly_count} встреч · {dates}")
    if event.payment_instructions:
        lines.append(escape(event.payment_instructions))
    if event.public_contact:
        contact = escape(event.public_contact)
        if is_game:
            lines.extend(("", f"{icon('booking')} <b>Бронь мест:</b> {contact}"))
        else:
            lines.append(f"<b>Запись</b> · {contact}")
    return "\n".join(lines)
