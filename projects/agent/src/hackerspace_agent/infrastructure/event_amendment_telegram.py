import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import datetime
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from hackerspace_backend.application.apply_event_amendment import ApplyEventAmendment
from hackerspace_backend.application.event_store import PublicationStatus, StoredEventProposal
from hackerspace_backend.application.prepare_event_amendment import PrepareEventAmendment
from hackerspace_backend.application.publish_event import PublishEvent
from hackerspace_backend.domain.event_amendment import AmendmentKind, EventAmendment
from hackerspace_backend.domain.event_proposal import EventPreview, PublicEvent
from telegram import Bot, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import TelegramError

from hackerspace_agent.adapters.event_codex import CodexEventExtractor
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

_LOG = logging.getLogger(__name__)
_ALMATY = ZoneInfo("Asia/Almaty")


class TelegramEventAmendments:
    def __init__(
        self,
        prepare: PrepareEventAmendment,
        apply: ApplyEventAmendment,
        extractor: CodexEventExtractor,
        render: Callable[
            [PublicEvent, str | None, bytes | None, str, str | None], Awaitable[bytes]
        ],
        caption: Callable[[PublicEvent, str], str],
        admins: Mapping[str, int],
        replies: EventDialogueStore,
        clock: Callable[[], datetime],
        publish: PublishEvent,
    ) -> None:
        self._prepare = prepare
        self._apply = apply
        self._extractor = extractor
        self._render = render
        self._caption = caption
        self._admins = admins
        self._replies = replies
        self._clock = clock
        self._publish = publish

    async def offer(
        self, bot: Bot, event_id: str, revision: int, admin_id: str, summary: str
    ) -> None:
        try:
            current = self._prepare.inspect(event_id, revision, admin_id)
        except ValueError:
            return
        if current.draft.preview is None:
            return
        await self.notify_author(bot, current, summary, can_change=True)
        if current.draft.author_id == admin_id:
            return
        key = (event_id, revision, f"admin-management:{admin_id}:{summary}")
        if self._replies.author_notified(*key):
            return
        try:
            await bot.send_message(
                int(admin_id),
                summary,
                reply_markup=_button("Перенести или отменить", "change", event_id, str(revision)),
            )
        except TelegramError:
            _LOG.warning("Could not deliver event management card")
            return
        self._replies.save_author_notice(*key)

    async def notify_author(
        self,
        bot: Bot,
        current: StoredEventProposal,
        summary: str,
        *,
        can_change: bool = False,
    ) -> None:
        draft = current.draft
        key = (draft.proposal_id, draft.revision, summary)
        if self._replies.author_notified(*key):
            return
        markup = (
            _button("Перенести или отменить", "change", draft.proposal_id, str(draft.revision))
            if can_change
            else None
        )
        try:
            await bot.send_message(int(draft.author_id), summary, reply_markup=markup)
        except TelegramError:
            _LOG.warning("Could not deliver event status to author")
            return
        self._replies.save_author_notice(*key)

    async def notify_scheduled(
        self, bot: Bot, current: StoredEventProposal, admin_id: str, summary: str
    ) -> None:
        draft = current.draft
        try:
            self._prepare.inspect(draft.proposal_id, draft.revision, admin_id)
        except ValueError:
            await self.notify_author(bot, current, summary)
        else:
            await self.notify_author(bot, current, summary, can_change=True)

    async def notify_calendar(
        self, bot: Bot, event_id: str, revision: int, admin_id: str, summary: str
    ) -> None:
        try:
            current = self._publish.inspect_approved(event_id, revision, admin_id)
        except ValueError:
            return
        if current.draft.author_id != admin_id:
            await self.notify_author(bot, current, summary)

    async def callback(self, query: CallbackQuery, bot: Bot) -> None:
        if query.message is None or query.data is None:
            return
        _, action, event_id, token = query.data.split(":")
        actor = str(query.from_user.id)
        chat_id = query.message.chat.id
        if str(chat_id) != actor:
            return
        await query.answer()
        await self._handle_action(bot, action, event_id, token, actor, chat_id)

    async def _handle_action(
        self, bot: Bot, action: str, event_id: str, token: str, actor: str, chat_id: int
    ) -> None:
        try:
            if action in {"change", "ms"}:
                revision_text, _, index_text = token.partition("-")
                revision = int(revision_text)
                occurrence_index = int(index_text) if index_text else None
                existing = self._prepare.inspect(event_id, revision, actor)
                draft_id = existing.amendment_draft_id
                active_occurrence = (
                    existing.pending_amendment.occurrence_index
                    if existing.pending_amendment is not None
                    else existing.amendment_draft_occurrence
                )
                if (
                    action == "ms"
                    and existing.pending_amendment_id is not None
                    and occurrence_index != active_occurrence
                ):
                    await bot.send_message(
                        chat_id,
                        "По другой дате уже открыта заявка. Сначала завершите или отзовите её.",
                    )
                    return
                if draft_id is None:
                    if (
                        existing.pending_amendment is not None
                        and existing.draft.preview is not None
                    ):
                        await self._show(
                            bot,
                            chat_id,
                            _selected_preview(existing, existing.pending_amendment),
                            existing.pending_amendment,
                            admin=existing.amendment_author_approved
                            and self._admins.get(existing.draft.preview.channel) == chat_id,
                        )
                        return
                    preview = existing.draft.preview
                    assert preview is not None
                    if preview.event.weekly_count > 1 and occurrence_index is None:
                        await self._pick_meeting(bot, chat_id, existing)
                        return
                    draft_id = uuid4().hex[:12]
                    existing = self._prepare.start(
                        event_id, revision, actor, draft_id, occurrence_index=occurrence_index
                    )
                await self._prompt(
                    bot,
                    chat_id,
                    event_id,
                    revision,
                    draft_id,
                    feedback=existing.amendment_feedback,
                    meeting=_draft_meeting(existing),
                )
            elif action == "ma":
                current = self._prepare.active(event_id, token, actor)
                package = current.pending_amendment
                preview = current.draft.preview
                if package is None or preview is None:
                    raise ValueError("the draft still needs a proposal")
                self._prepare.approve_author(package, actor)
                await self._show(
                    bot,
                    self._admins[preview.channel],
                    _selected_preview(current, package),
                    package,
                    admin=True,
                )
                await bot.send_message(chat_id, "Передал изменение админу канала.")
            elif action == "mw":
                current = self._prepare.active(event_id, token, actor)
                if current.pending_amendment is not None:
                    restored = self._prepare.withdraw(current.pending_amendment, actor)
                else:
                    restored = self._prepare.withdraw_draft(
                        event_id, current.draft.revision, actor, token
                    )
                text = "Заявка отозвана."
                if restored.needs_new_time:
                    text += " Админу нужно выбрать новое время выхода анонса."
                await bot.send_message(chat_id, text)
                if restored.needs_new_time and restored.draft.preview is not None:
                    admin_chat = self._admins[restored.draft.preview.channel]
                    sent = await bot.send_message(
                        admin_chat, "Заявка отозвана. Ответьте, когда теперь публиковать анонс."
                    )
                    self._replies.save_approval(
                        sent.chat_id,
                        sent.message_id,
                        EventApprovalReply("admin", event_id, restored.draft.revision),
                    )
            elif action == "mc":
                result = await self._apply.execute(event_id, token, actor)
                if result.last_amendment_id == token:
                    text = (
                        "Событие отменено."
                        if result.status is PublicationStatus.CANCELLED
                        else "Перенос внесён в календарь."
                    )
                    if (
                        result.last_amendment_kind is AmendmentKind.CANCEL
                        and result.status is not PublicationStatus.CANCELLED
                    ):
                        text = "Встреча отменена. Остальные даты серии остаются в календаре."
                    if result.last_notice_ref:
                        text += f" Сообщение в канале: {result.last_notice_ref}"
                    if result.needs_new_time:
                        text += " Для анонса нужно выбрать новое время."
                elif result.open_question is not None:
                    text = "Публикация на паузе до закрытия уточнений."
                elif result.amendment_calendar_applied:
                    text = "Календарь обновлён. Действия в канале требуют проверки."
                else:
                    text = "Изменение в календаре пока не подтверждено."
                sent = await bot.send_message(chat_id, text)
                if result.last_amendment_id == token and result.needs_new_time:
                    self._replies.save_approval(
                        sent.chat_id,
                        sent.message_id,
                        EventApprovalReply("admin", event_id, result.draft.revision),
                    )
                if result.last_amendment_id == token:
                    if result.status is not PublicationStatus.CANCELLED:
                        await self.offer(bot, event_id, result.draft.revision, actor, text)
                    elif result.draft.author_id != actor:
                        await self.notify_author(bot, result, text)
                elif result.amendment_calendar_applied and result.draft.author_id != actor:
                    await self.notify_author(
                        bot,
                        result,
                        "Календарь обновлён. Сообщение в канале ещё не подтверждено.",
                    )
        except ValueError:
            await bot.send_message(
                chat_id, "Изменение недоступно. Проверьте карточку и время события."
            )

    async def reply(self, message: Message, bot: Bot, target: EventApprovalReply) -> None:
        user = message.from_user
        if user is None:
            return
        actor = str(user.id)
        role, token = target.action.split(":", 1)
        if role != "amend_request":
            await self._review_reply(message, bot, target, role, token, actor)
            return
        try:
            current = self._prepare.active(target.proposal_id, token, actor)
            original = current.draft.preview
            if current.amendment_draft_id != token or original is None:
                raise ValueError("this draft is no longer editable")
            occurrence = current.amendment_draft_occurrence
            _, event, _ = current.selected_event(occurrence)
            previous = self._replies.draft_fields(token, target.revision).get("request")
            if previous is None and current.amendment_review_context is not None:
                previous = current.amendment_review_context
            request = message.text or message.caption or ""
            if isinstance(previous, str):
                request = f"{previous}\n{request}"
            request = request[-8000:]
            facts = await self._extractor.amendment(
                request,
                self._clock().astimezone(_ALMATY).isoformat(),
                {
                    "starts_at": event.starts_at.isoformat(),
                    "ends_at": event.ends_at.isoformat(),
                    "venue": event.venue,
                    "venue_code": event.venue_code,
                    "venue_url": event.venue_url,
                },
            )
            scope = facts.get("scope")
            if scope in ("series", "different"):
                await bot.send_message(
                    message.chat_id,
                    "Здесь можно изменить только выбранную встречу. "
                    "Ответьте на карточку с уточнением или отзовите заявку и выберите другую дату.",
                )
                return
            kind_value = facts.get("kind")
            if (
                scope != "selected"
                or not isinstance(kind_value, str)
                or kind_value not in ("move", "cancel")
            ):
                await self._prompt(
                    bot,
                    message.chat_id,
                    target.proposal_id,
                    target.revision,
                    token,
                    request,
                    meeting=_draft_meeting(current),
                )
                return
            kind = AmendmentKind(kind_value)
            replacement = None
            if kind is AmendmentKind.MOVE:
                changed = _changed_event(event, facts)
                caption = self._caption(changed, original.channel)
                cover_ref = original.cover_ref
                if current.post_ref is None and occurrence is None:
                    if not fits_photo_caption(caption):
                        raise ValueError("updated caption exceeds the Telegram limit")
                    image = await self._render_cover(bot, current, changed)
                    photo = await bot.send_photo(
                        chat_id=message.chat_id, photo=image, caption=caption, parse_mode="HTML"
                    )
                    cover_ref = photo.photo[-1].file_id
                replacement = EventPreview(changed, original.channel, caption, cover_ref)
            marker = "Перенесено" if replacement is not None else "Отменено"
            notice = None
            marked_caption = None
            if current.post_ref is not None:
                marked_label = marker if occurrence is None else f"{marker}: {_when(event)}"
                stamp = f"<b>{escape(marked_label)}</b>"
                marked_caption = f"{stamp}\n\n{original.caption}"
                if not fits_photo_caption(marked_caption):
                    marked_caption = f"{stamp}\n\n{escape(event.title)}"
                if not fits_photo_caption(marked_caption):
                    raise ValueError("marked caption exceeds the Telegram limit")
                notice = f"{marker}: «{event.title}». Было: {_when(event)}."
                if replacement is not None:
                    notice += f" Теперь: {_when(replacement.event)}."
            series_caption = series_cover = None
            if occurrence is not None and current.post_ref is None:
                series_caption, series_cover = await self._series_package(
                    bot, message.chat_id, current, occurrence, replacement
                )
            package = EventAmendment(
                token,
                target.proposal_id,
                target.revision,
                kind,
                replacement,
                marked_caption,
                notice,
                occurrence_index=occurrence,
                series_caption=series_caption,
                series_cover_ref=series_cover,
            )
            self._prepare.hold(package, actor)
            await self._show(
                bot,
                int(current.draft.author_id),
                replace(original, event=event),
                package,
                admin=False,
            )
        except ValueError:
            await bot.send_message(message.chat_id, "Проверьте время, место и версию события.")

    async def _review_reply(
        self,
        message: Message,
        bot: Bot,
        target: EventApprovalReply,
        role: str,
        token: str,
        actor: str,
    ) -> None:
        text = message.text or message.caption or ""
        if role == "amend_author":
            if await self._extractor.approves(text, "author"):
                await self._handle_action(
                    bot, "ma", target.proposal_id, token, actor, message.chat_id
                )
                return
            await message.reply_text("Подтвердите согласованный вариант или отзовите заявку.")
            return
        try:
            current = self._prepare.active(target.proposal_id, token, actor)
            preview = current.draft.preview
            if preview is None or str(self._admins.get(preview.channel)) != actor:
                raise ValueError("the selected channel admin is required")
            decision = await self._extractor.admin_decision(
                text, self._clock().astimezone(_ALMATY).isoformat()
            )
            action = decision.get("action")
            if action == "publish_now":
                await self._handle_action(
                    bot, "mc", target.proposal_id, token, actor, message.chat_id
                )
                return
            if action == "return":
                package = current.pending_amendment
                if package is None:
                    raise ValueError("the amendment is no longer current")
                revised_token = uuid4().hex[:12]
                replacement = package.replacement
                if replacement is None:
                    previous_proposal = "Предыдущий вариант: отмена."
                else:
                    event = replacement.event
                    previous_proposal = (
                        f"Предыдущий вариант: перенос на {event.starts_at.isoformat()} – "
                        f"{event.ends_at.isoformat()}, {event.venue} ({event.venue_code})."
                    )
                context = f"{previous_proposal}\nЗамечания админа: {text}"
                returned = self._prepare.return_for_revision(
                    package, actor, revised_token, text, context
                )
                try:
                    await self._prompt(
                        bot,
                        int(returned.draft.author_id),
                        target.proposal_id,
                        target.revision,
                        revised_token,
                        feedback=text,
                        meeting=_draft_meeting(returned),
                    )
                except TelegramError:
                    await message.reply_text(
                        "Вернул на доработку. Автора пока не удалось уведомить. "
                        "Он может открыть черновик из карточки события."
                    )
                    return
                await message.reply_text("Вернул изменение автору на доработку.")
                return
            if action in ("pause", "close"):
                self._publish.set_question(
                    target.proposal_id, actor, target.revision, text if action == "pause" else None
                )
                status = (
                    "Публикация на паузе."
                    if action == "pause"
                    else "Уточнения закрыты. Примените изменение с карточки."
                )
                sent = await message.reply_text(status)
                self._replies.save_approval(sent.chat_id, sent.message_id, target)
                return
        except ValueError:
            await message.reply_text("Изменение недоступно для этой версии.")
            return
        await message.reply_text("Одобрите изменение или сообщите, что нужно уточнить.")

    async def _pick_meeting(self, bot: Bot, chat: int, current: StoredEventProposal) -> None:
        preview = current.draft.preview
        assert preview is not None
        buttons = []
        for index in range(preview.event.weekly_count):
            if index in current.series_overrides and current.series_overrides[index] is None:
                continue
            _, meeting, _ = current.selected_event(index)
            if meeting.starts_at <= self._clock():
                continue
            buttons.append(
                [
                    InlineKeyboardButton(
                        _when(meeting),
                        callback_data=f"event:ms:{current.draft.proposal_id}:{current.draft.revision}-{index}",
                    )
                ]
            )
        if buttons:
            await bot.send_message(
                chat, "Какую встречу меняем?", reply_markup=InlineKeyboardMarkup(buttons)
            )
        else:
            await bot.send_message(chat, "В этой серии нет будущих встреч.")

    async def _series_package(
        self,
        bot: Bot,
        chat: int,
        current: StoredEventProposal,
        index: int,
        replacement: EventPreview | None,
    ) -> tuple[str, str]:
        original = current.draft.preview
        assert original is not None
        events = [
            current.selected_event(i)[1]
            for i in range(original.event.weekly_count)
            if i != index
            and (i not in current.series_overrides or current.series_overrides[i] is not None)
        ]
        if replacement is not None:
            events.append(replacement.event)
        if not events:
            return "Все встречи серии отменены.", original.cover_ref
        events.sort(key=lambda event: event.starts_at)
        first = events[0]
        groups: dict[str, list[str]] = {}
        for event in events:
            start, end = event.starts_at.astimezone(_ALMATY), event.ends_at.astimezone(_ALMATY)
            end_label = f"{end:%H:%M}" if start.date() == end.date() else f"{end:%d.%m %H:%M}"
            group = f"{start:%H:%M} – {end_label}, {event.venue}"
            groups.setdefault(group, []).append(f"{start:%d.%m.%Y}")
        schedule = "\n".join(
            f"{', '.join(dates)} · {time_and_place}" for time_and_place, dates in groups.items()
        )
        schedule_block = f"<b>Расписание серии</b>\n{escape(schedule)}"
        caption = f"{self._caption(first, original.channel)}\n\n{schedule_block}"
        if not fits_photo_caption(caption):
            brief = [
                f"<b>{escape(first.title)}</b>",
                schedule_block,
                escape(first.participation_text),
            ]
            if first.public_contact:
                brief.append(escape(first.public_contact))
            caption = "\n\n".join(brief)
        if not fits_photo_caption(caption):
            raise ValueError("updated series caption exceeds the Telegram limit")
        image = await self._render_cover(bot, current, first)
        photo = await bot.send_photo(chat, image)
        return caption, photo.photo[-1].file_id

    async def _render_cover(
        self, bot: Bot, current: StoredEventProposal, event: PublicEvent
    ) -> bytes:
        preferences = self._replies.draft_fields(current.draft.proposal_id)
        color = preferences.get("cover_date_color")
        font = preferences.get("cover_font")
        photo_id = preferences.get("cover_photo_id")
        photo = None
        if isinstance(photo_id, str):
            attachment = await bot.get_file(photo_id)
            photo = bytes(await attachment.download_as_bytearray())
        assert current.draft.preview is not None
        return await self._render(
            event,
            color if isinstance(color, str) else None,
            photo,
            current.draft.preview.channel,
            font if isinstance(font, str) else None,
        )

    async def _prompt(
        self,
        bot: Bot,
        chat: int,
        event_id: str,
        revision: int,
        token: str,
        request: str | None = None,
        *,
        feedback: str | None = None,
        meeting: PublicEvent | None = None,
    ) -> None:
        text = (
            "Ответьте на это сообщение. Для переноса укажите новое время или место. "
            "Для отмены напишите «Отмени событие»."
        )
        if feedback is not None:
            text = f"Админ вернул изменение на доработку. Ответьте с правками.\n\n{feedback}"
            if len(text.encode("utf-16-le")) > 8192:
                text = feedback
        if meeting is not None and len(text.encode("utf-16-le")) < 7600:
            text = f"Выбрана встреча: {_when(meeting)}.\n\n{text}"
        sent = await bot.send_message(
            chat,
            text,
            reply_markup=_button("Отозвать заявку", "mw", event_id, token),
        )
        self._replies.save_approval(
            sent.chat_id,
            sent.message_id,
            EventApprovalReply(f"amend_request:{token}", event_id, revision),
        )
        if request is not None:
            self._replies.save(
                sent.chat_id, sent.message_id, IntakeDraft(token, revision, {"request": request})
            )

    async def _show(
        self, bot: Bot, chat: int, original: EventPreview, package: EventAmendment, *, admin: bool
    ) -> None:
        revised = package.replacement
        summary = f"<b>{'Перенос' if revised else 'Отмена'}</b> · {escape(original.event.title)}"
        summary += f"\nБыло: {escape(_when(original.event))}"
        if revised is not None:
            summary += f"\nСтанет: {escape(_when(revised.event))}"
            if package.original_post_caption is None and package.series_caption is None:
                summary += f"\n\n<b>Новый анонс</b>\n{revised.caption}"
        if package.series_caption is not None:
            summary += f"\n\n<b>Новый анонс серии</b>\n{package.series_caption}"
        if package.original_post_caption and package.notice:
            summary += f"\n\n<b>Правка исходного поста</b>\n{package.original_post_caption}"
            summary += f"\n\n<b>Отдельное сообщение</b>\n{escape(package.notice)}"
        warnings = []
        if revised is not None and revised.channel == "main":
            phrase = revised.event.description_highlight
            warnings = editorial_warnings(
                package.series_caption or revised.caption,
                has_emphasis=bool(phrase and phrase in revised.event.description),
            )
        if warnings:
            summary += "\n\n<b>Замечания к оформлению</b>\n" + "\n".join(
                f"• {escape(warning)}" for warning in warnings
            )
        action = "mc" if admin else "ma"
        label = "Применить изменение" if admin else "Передать на согласование"
        if warnings:
            label += " как есть"
        approval = InlineKeyboardButton(
            label,
            callback_data=f"event:{action}:{package.event_id}:{package.amendment_id}",
        )
        withdraw = InlineKeyboardButton(
            "Отозвать заявку", callback_data=f"event:mw:{package.event_id}:{package.amendment_id}"
        )
        markup = InlineKeyboardMarkup([[approval], [withdraw]])
        cover_ref = package.series_cover_ref
        if revised is not None and package.original_post_caption is None and cover_ref is None:
            cover_ref = revised.cover_ref
        if cover_ref is not None and len(summary.encode("utf-16-le")) <= 1900:
            sent = await bot.send_photo(
                chat, cover_ref, caption=summary, parse_mode="HTML", reply_markup=markup
            )
        else:
            if cover_ref is not None:
                await bot.send_photo(chat, cover_ref)
            sent = await bot.send_message(chat, summary, parse_mode="HTML", reply_markup=markup)
        role = "amend_admin" if admin else "amend_author"
        self._replies.save_approval(
            sent.chat_id,
            sent.message_id,
            EventApprovalReply(
                f"{role}:{package.amendment_id}", package.event_id, package.base_revision
            ),
        )


def _draft_meeting(current: StoredEventProposal) -> PublicEvent | None:
    index = current.amendment_draft_occurrence
    return current.selected_event(index)[1] if index is not None else None


def _selected_preview(current: StoredEventProposal, package: EventAmendment) -> EventPreview:
    original = current.draft.preview
    assert original is not None
    return replace(original, event=current.selected_event(package.occurrence_index)[1])


def _button(label: str, action: str, event_id: str, token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"event:{action}:{event_id}:{token}")]]
    )


def _when(event: PublicEvent) -> str:
    start = event.starts_at.astimezone(_ALMATY)
    end = event.ends_at.astimezone(_ALMATY)
    until = f"{end:%H:%M}" if end.date() == start.date() else f"{end:%d.%m.%Y в %H:%M}"
    return f"{start:%d.%m.%Y в %H:%M} – {until}, {event.venue}"


def _changed_event(original: PublicEvent, fields: Mapping[str, object]) -> PublicEvent:
    start = fields.get("starts_at")
    end = fields.get("ends_at")
    venue = fields.get("venue")
    code = fields.get("venue_code")
    same_venue = venue in (None, original.venue) and code in (None, original.venue_code)
    venue_url = map_url(fields.get("venue_url")) or (original.venue_url if same_venue else None)
    starts_at = datetime.fromisoformat(start) if isinstance(start, str) else original.starts_at
    ends_at = (
        datetime.fromisoformat(end)
        if isinstance(end, str)
        else starts_at + (original.ends_at - original.starts_at)
    )
    if isinstance(venue, str) and venue != original.venue and not isinstance(code, str):
        raise ValueError("a new venue needs a booking code")
    return replace(
        original,
        starts_at=starts_at,
        ends_at=ends_at,
        venue=venue if isinstance(venue, str) else original.venue,
        venue_code=code if isinstance(code, str) else original.venue_code,
        venue_url=venue_url,
    )
