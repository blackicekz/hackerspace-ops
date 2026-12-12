from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Protocol

from hackerspace_backend.application.event_store import (
    CalendarClaim,
    EventProposalStore,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.domain.event_amendment import EventAmendment
from hackerspace_backend.domain.event_proposal import PublicEvent


class CalendarAmendmentRejected(ValueError):
    """Calendar definitively refused the amendment or its precondition."""


class EventCalendarAmendments(Protocol):
    async def apply(
        self, calendar_ref: str, amendment: EventAmendment, original: PublicEvent
    ) -> bool:
        """Return true when Calendar confirms the move or cancellation."""

    async def reconcile(
        self, calendar_ref: str, amendment: EventAmendment, original: PublicEvent
    ) -> bool:
        """Read Calendar to confirm an uncertain change without another write."""


class EventAmendmentAnnouncements(Protocol):
    async def mark(self, channel: str, post_ref: str, caption: str) -> bool: ...
    async def send_notice(self, channel: str, text: str) -> str | None: ...


class ApplyEventAmendment:
    def __init__(
        self,
        store: EventProposalStore,
        calendar: EventCalendarAmendments,
        channel_admins: Mapping[str, str],
        clock: Callable[[], datetime],
        announcements: EventAmendmentAnnouncements | None = None,
    ) -> None:
        self._store = store
        self._calendar = calendar
        self._admins = channel_admins
        self._clock = clock
        self._announcements = announcements

    async def execute(self, event_id: str, amendment_id: str, actor_id: str) -> StoredEventProposal:
        current = self._get(event_id)
        preview = current.draft.preview
        package = current.pending_amendment
        if preview is not None and current.last_amendment_id == amendment_id:
            if self._admins.get(preview.channel) != actor_id:
                raise ValueError("the selected channel admin is required")
            return current
        if preview is None or package is None or package.amendment_id != amendment_id:
            raise ValueError("the amendment is no longer current")
        if self._admins.get(preview.channel) != actor_id or not current.amendment_author_approved:
            raise ValueError("author approval and the selected channel admin are required")
        if package.base_revision != current.draft.revision:
            raise ValueError("the event has changed since amendment review")
        if current.open_question is not None and not current.amendment_calendar_pending:
            return current
        _, selected, reference = current.selected_event(package.occurrence_index)
        if current.amendment_calendar_applied:
            if self._started(current, package) or current.amendment_notice_pending:
                return current
            assert reference is not None
            if not await self._calendar.reconcile(reference, package, selected):
                return self._get(event_id)
            if current != self._get(event_id):
                return self._get(event_id)
            return await self._apply_channel(current, package)
        if reference is None:
            raise ValueError("the original event has no calendar reference")
        if current.amendment_calendar_pending:
            confirmed = await self._calendar.reconcile(reference, package, selected)
        else:
            if self._started(current, package):
                raise ValueError("an affected event has already started")
            pending = replace(current, amendment_calendar_pending=True)
            claim = self._store.claim_amendment(pending, expected=current)
            if claim is CalendarClaim.VENUE_BUSY:
                raise ValueError("the replacement venue is already booked")
            if claim is CalendarClaim.CHANGED:
                raise ValueError("the event changed while approving the amendment")
            current = pending
            try:
                confirmed = await self._calendar.apply(reference, package, selected)
            except CalendarAmendmentRejected:
                self._release_rejected_claim(current, package)
                raise
        if not confirmed:
            return self._get(event_id)
        while current.amendment_calendar_pending and current.pending_amendment == package:
            applied = self._confirmed(current, package)
            if self._store.confirm_amendment(applied, expected=current):
                if applied.amendment_calendar_applied:
                    return await self._apply_channel(applied, package)
                return applied
            current = self._get(event_id)
        return current

    def _release_rejected_claim(
        self, current: StoredEventProposal, package: EventAmendment
    ) -> None:
        while current.amendment_calendar_pending and current.pending_amendment == package:
            rejected = replace(
                current, amendment_calendar_pending=False, amendment_author_approved=False
            )
            if self._store.release_amendment(rejected, expected=current):
                return
            current = self._get(package.event_id)

    async def _apply_channel(
        self, current: StoredEventProposal, package: EventAmendment
    ) -> StoredEventProposal:
        writer = self._announcements
        if (
            writer is None
            or current.open_question is not None
            or current.amendment_notice_pending
            or self._started(current, package)
        ):
            return current
        original = current.draft.preview
        assert original is not None and current.post_ref is not None
        assert package.original_post_caption is not None and package.notice is not None
        _, selected, reference = current.selected_event(package.occurrence_index)
        assert reference is not None
        if not current.amendment_original_marked:
            if not await self._calendar.reconcile(reference, package, selected):
                return self._get(package.event_id)
            latest = self._get(package.event_id)
            if latest != current or self._started(current, package):
                return latest
            if not await writer.mark(
                original.channel, current.post_ref, package.original_post_caption
            ):
                return self._get(package.event_id)
            marked = replace(current, amendment_original_marked=True)
            if not self._store.save(marked, expected=current):
                return self._get(package.event_id)
            current = marked
        if not await self._calendar.reconcile(reference, package, selected):
            return self._get(package.event_id)
        if self._started(current, package):
            return current
        sending = replace(current, amendment_notice_pending=True)
        if not self._store.save(sending, expected=current):
            return self._get(package.event_id)
        notice_ref = await writer.send_notice(original.channel, package.notice)
        if notice_ref is None:
            return sending
        if package.occurrence_index is not None:
            complete = self._finish_series(sending, package, notice_ref)
        else:
            draft = replace(
                current.draft,
                revision=current.draft.revision + 1,
                preview=package.replacement or original,
            )
            complete = replace(
                sending,
                draft=draft,
                status=PublicationStatus.PUBLISHED
                if package.replacement
                else PublicationStatus.CANCELLED,
                pending_amendment=None,
                amendment_author_approved=False,
                amendment_calendar_applied=False,
                amendment_original_marked=False,
                amendment_notice_pending=False,
                last_amendment_id=package.amendment_id,
                last_amendment_kind=package.kind,
                last_notice_ref=notice_ref,
            )
        if not self._store.save(complete, expected=sending):
            raise RuntimeError("could not record the confirmed amendment notice")
        return complete

    def _started(self, current: StoredEventProposal, package: EventAmendment) -> bool:
        _, selected, _ = current.selected_event(package.occurrence_index)
        now = self._clock()
        return now >= selected.starts_at or (
            package.replacement is not None and now >= package.replacement.event.starts_at
        )

    def _confirmed(
        self, current: StoredEventProposal, package: EventAmendment
    ) -> StoredEventProposal:
        if current.post_ref is not None:
            return replace(
                current, amendment_calendar_pending=False, amendment_calendar_applied=True
            )
        if package.occurrence_index is not None:
            return self._finish_series(current, package, None)
        if package.replacement is None:
            return replace(
                current,
                status=PublicationStatus.CANCELLED,
                publish_at=None,
                needs_new_time=False,
                pending_amendment=None,
                amendment_author_approved=False,
                amendment_calendar_pending=False,
                last_amendment_id=package.amendment_id,
                last_amendment_kind=package.kind,
                last_notice_ref=None,
            )
        planned = current.publish_at
        if (
            planned is not None
            and not self._clock() < planned < package.replacement.event.starts_at
        ):
            planned = None
        draft = replace(
            current.draft, revision=current.draft.revision + 1, preview=package.replacement
        )
        return replace(
            current,
            draft=draft,
            publish_at=planned,
            needs_new_time=planned is None,
            pending_amendment=None,
            amendment_author_approved=False,
            amendment_calendar_pending=False,
            last_amendment_id=package.amendment_id,
            last_amendment_kind=package.kind,
            last_notice_ref=None,
        )

    def _finish_series(
        self, current: StoredEventProposal, package: EventAmendment, notice_ref: str | None
    ) -> StoredEventProposal:
        index = package.occurrence_index
        original = current.draft.preview
        assert index is not None and original is not None
        overrides = {
            **current.series_overrides,
            index: package.replacement.event if package.replacement else None,
        }
        caption = package.original_post_caption or package.series_caption or original.caption
        draft = replace(
            current.draft,
            revision=current.draft.revision + 1,
            preview=replace(
                original, caption=caption, cover_ref=package.series_cover_ref or original.cover_ref
            ),
        )
        updated = replace(
            current,
            draft=draft,
            series_overrides=overrides,
            pending_amendment=None,
            amendment_author_approved=False,
            amendment_calendar_pending=False,
            amendment_calendar_applied=False,
            amendment_original_marked=False,
            amendment_notice_pending=False,
            last_amendment_id=package.amendment_id,
            last_amendment_kind=package.kind,
            last_notice_ref=notice_ref,
        )
        if not updated.active_calendar_entries():
            return replace(
                updated, status=PublicationStatus.CANCELLED, publish_at=None, needs_new_time=False
            )
        if current.post_ref is None and (
            updated.publish_at is None
            or not self._clock() < updated.publish_at < updated.next_publication_cutoff
        ):
            return replace(updated, publish_at=None, needs_new_time=True)
        return updated

    def _get(self, event_id: str) -> StoredEventProposal:
        current = self._store.get(event_id)
        if current is None:
            raise ValueError("the event was not found")
        return current
