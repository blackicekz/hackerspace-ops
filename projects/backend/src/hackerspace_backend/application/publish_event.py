from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from hackerspace_backend.application.event_store import (
    CalendarClaim,
    EventProposalStore,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.domain.event_proposal import EventPreview, EventProposalDraft, PublicEvent


class EventCalendarWriter(Protocol):
    async def create(self, event_id: str, event: PublicEvent) -> str | None:
        """Return a calendar reference when creation is confirmed."""

    async def find(self, event_id: str, event: PublicEvent) -> str | None:
        """Return a matching existing Calendar event after an uncertain create."""


class EventAnnouncementWriter(Protocol):
    async def send(self, channel: str, caption: str, cover_ref: str) -> str | None:
        """Return a post reference when publication is confirmed."""


@dataclass(frozen=True)
class EventPublicationResult:
    calendar_ref: str | None
    post_ref: str | None
    manual_required: bool = False
    pending: bool = False
    venue_busy: bool = False
    publish_at: datetime | None = None
    paused: bool = False
    needs_new_time: bool = False
    cancelled: bool = False
    series_calendar_refs: tuple[str, ...] = ()


class PublishEvent:
    """Apply an immediate or scheduled publication for the approved version of a new event."""

    def __init__(
        self,
        calendar: EventCalendarWriter,
        announcements: EventAnnouncementWriter,
        channel_admins: Mapping[str, str],
        clock: Callable[[], datetime],
        store: EventProposalStore,
    ) -> None:
        self._calendar = calendar
        self._announcements = announcements
        self._channel_admins = channel_admins
        self._clock = clock
        self._store = store

    async def execute(
        self,
        proposal_id: str,
        actor_id: str,
        revision: int,
        *,
        publish_at: datetime | None = None,
        publish_now: bool = False,
    ) -> EventPublicationResult:
        current = self._get(proposal_id)
        approved = current.draft.approve_admin(actor_id, revision, self._channel_admins)
        preview = approved.preview
        if current.status is PublicationStatus.MANUAL and preview.event.weekly_count > 1:
            return self._result(await self._apply_series(current, preview.event))
        if (
            current.status is PublicationStatus.MANUAL
            and current.approved_by is not None
            and current.calendar_ref is None
            and preview.event.weekly_count == 1
        ):
            reference = await self._calendar.find(proposal_id, preview.event)
            if reference is not None:
                reconciled = replace(current, calendar_ref=reference)
                if self._store.save(reconciled, expected=current):
                    return self._result(reconciled)
            return self._result(self._get(proposal_id))
        if current.open_question is not None or current.pending_amendment_id is not None:
            return self._result(current)
        if current.needs_new_time and publish_at is None and not publish_now:
            return self._result(current)
        was_confirmed = current.status is PublicationStatus.CALENDAR_CONFIRMED
        if publish_at is not None and (
            publish_at.utcoffset() is None
            or not self._clock() < publish_at < current.next_publication_cutoff
        ):
            raise ValueError("publication must be scheduled before the event and after now")
        if current.status is PublicationStatus.CALENDAR_PENDING:
            if preview.event.weekly_count > 1:
                current = await self._apply_series(current, preview.event)
            else:
                calendar_ref = await self._calendar.find(proposal_id, preview.event)
                if calendar_ref is None:
                    return self._result(self._get(proposal_id))
                current = self._confirm_calendar(current, calendar_ref)
        elif current.status is PublicationStatus.DRAFT:
            if self._clock() >= preview.event.starts_at:
                return self._result(self._manual(current))
            pending = replace(
                current,
                status=PublicationStatus.CALENDAR_PENDING,
                approved_by=actor_id,
                publish_at=publish_at,
            )
            claim = self._store.claim_calendar(pending, expected=current)
            if claim is CalendarClaim.VENUE_BUSY:
                return EventPublicationResult(None, None, venue_busy=True)
            if claim is CalendarClaim.CHANGED:
                raise ValueError("event proposal changed before applying the approval")
            if preview.event.weekly_count > 1:
                current = await self._apply_series(pending, preview.event)
            else:
                calendar_ref = await self._calendar.create(proposal_id, preview.event)
                if calendar_ref is None:
                    return self._result(self._get(proposal_id))
                current = self._confirm_calendar(pending, calendar_ref)

        if (
            preview.event.weekly_count > 1
            and current.status is PublicationStatus.CALENDAR_PENDING
            and self._clock() >= preview.event.starts_at
        ):
            return self._result(self._manual(current))

        if (
            publish_at is not None
            and current.status is PublicationStatus.CALENDAR_CONFIRMED
            and (current.publish_at != publish_at or current.approved_by != actor_id)
        ):
            updated = replace(
                current, publish_at=publish_at, approved_by=actor_id, needs_new_time=False
            )
            if not self._store.save(updated, expected=current):
                return self._result(self._get(proposal_id))
            current = updated

        if (
            current.status is PublicationStatus.CALENDAR_CONFIRMED
            and current.publish_at is not None
            and not publish_now
        ):
            if self._clock() >= current.next_publication_cutoff:
                return self._result(self._manual(current))
            return self._result(current)
        return await self._send(current, scheduled=was_confirmed and publish_now)

    def return_for_revision(
        self, proposal_id: str, actor_id: str, revision: int, feedback: str
    ) -> tuple[EventProposalDraft, EventPreview]:
        current = self._get(proposal_id)
        draft = current.draft
        if current.status is not PublicationStatus.DRAFT:
            raise ValueError("event publication has already started")
        if (
            draft.revision == revision + 1
            and draft.returned_feedback == feedback
            and draft.preview is not None
            and self._channel_admins.get(draft.preview.channel) == actor_id
        ):
            if self._clock() >= draft.preview.event.starts_at:
                raise ValueError("the event has already started")
            return draft, draft.preview
        preview = draft.approve_admin(actor_id, revision, self._channel_admins).preview
        if self._clock() >= preview.event.starts_at:
            raise ValueError("the event has already started")
        revised = replace(
            draft, revision=revision + 1, author_approved=False, returned_feedback=feedback
        )
        if not self._store.save(replace(current, draft=revised), expected=current):
            raise ValueError("event proposal changed before returning it")
        return revised, preview

    async def publish_due(self) -> list[tuple[StoredEventProposal, EventPublicationResult]]:
        results = []
        for proposal in self._store.due(self._clock()):
            proposal_id = proposal.draft.proposal_id
            current = self._get(proposal_id)
            if current != proposal:
                continue
            preview = current.draft.preview
            assert preview is not None
            if current.approved_by != self._channel_admins.get(preview.channel):
                continue
            started = self._clock() >= current.next_publication_cutoff
            if current.pending_amendment_id is not None:
                if started and not current.amendment_calendar_pending:
                    results.append((current, self._result(self._manual(current))))
                continue
            if current.open_question is not None and not started:
                continue
            if current.status is PublicationStatus.CALENDAR_PENDING:
                if preview.event.weekly_count > 1:
                    current = await self._apply_series(current, preview.event)
                    if self._clock() >= preview.event.starts_at:
                        current = self._manual(current)
                    if current.publish_at is None or current.publish_at > self._clock():
                        continue
                    result = await self._send(current, scheduled=True)
                    results.append((current, result))
                    continue
                reference = await self._calendar.find(proposal_id, preview.event)
                if reference is not None:
                    current = self._confirm_calendar(current, reference)
                if self._clock() >= preview.event.starts_at:
                    results.append((current, self._result(self._manual(current))))
                    continue
                if (
                    reference is None
                    or current.publish_at is None
                    or current.publish_at > self._clock()
                ):
                    continue
                result = await self._send(current)
            elif started:
                result = self._result(self._manual(current))
            else:
                result = await self._send(current, scheduled=True)
            results.append((current, result))
        return results

    def set_question(
        self, proposal_id: str, actor_id: str, revision: int, question: str | None
    ) -> EventPublicationResult:
        current = self._get(proposal_id)
        current.draft.approve_admin(actor_id, revision, self._channel_admins)
        eligible = (
            current.status
            in (
                PublicationStatus.DRAFT,
                PublicationStatus.CALENDAR_PENDING,
                PublicationStatus.CALENDAR_CONFIRMED,
            )
            or current.status in (PublicationStatus.PUBLISHED, PublicationStatus.MANUAL)
            and current.pending_amendment is not None
            and current.calendar_ref is not None
        )
        if not eligible or current.amendment_notice_pending:
            raise ValueError("announcement is no longer editable")
        cutoff = current.next_publication_cutoff
        if current.pending_amendment is not None:
            _, selected, _ = current.selected_event(current.pending_amendment.occurrence_index)
            cutoff = selected.starts_at
        if self._clock() >= cutoff:
            if current.amendment_calendar_pending or current.amendment_calendar_applied:
                return replace(self._result(current), manual_required=True)
            return self._result(self._manual(current))
        expired = (
            question is None
            and current.open_question is not None
            and current.publish_at is not None
            and current.publish_at <= self._clock()
        )
        if question and current.open_question:
            previous = current.open_question
            question = previous if question in previous.splitlines() else f"{previous}\n{question}"
        updated = replace(
            current,
            open_question=question,
            publish_at=None if expired else current.publish_at,
            needs_new_time=current.needs_new_time or expired,
        )
        if not self._store.save(updated, expected=current):
            raise ValueError("announcement changed before updating the question")
        return self._result(updated)

    async def _send(
        self, current: StoredEventProposal, *, scheduled: bool = False
    ) -> EventPublicationResult:
        if (
            current.status is not PublicationStatus.CALENDAR_CONFIRMED
            or current.open_question is not None
            or current.pending_amendment_id is not None
        ):
            return self._result(current)
        preview = current.draft.preview
        assert preview is not None
        proposal_id = current.draft.proposal_id
        if self._clock() >= current.next_publication_cutoff:
            return self._result(self._manual(current))

        if scheduled:
            for meeting_id, meeting, expected in current.active_calendar_entries():
                calendar_ref = await self._calendar.find(meeting_id, meeting)
                if calendar_ref != expected:
                    return replace(self._result(current), pending=True)
            if self._clock() >= current.next_publication_cutoff:
                return self._result(self._manual(current))

        sending = replace(current, status=PublicationStatus.POST_PENDING, needs_new_time=False)
        if not self._store.save(sending, expected=current):
            return self._result(self._get(proposal_id))
        post_ref = await self._announcements.send(
            preview.channel, preview.caption, preview.cover_ref
        )
        if post_ref is None:
            return self._result(sending)
        published = replace(
            sending,
            status=PublicationStatus.PUBLISHED,
            post_ref=post_ref,
            scheduled_post_revision=current.draft.revision
            if current.publish_at is not None
            else None,
        )
        if not self._store.save(published, expected=sending):
            raise RuntimeError("could not record the confirmed announcement")
        return self._result(published)

    async def _apply_series(
        self, current: StoredEventProposal, event: PublicEvent
    ) -> StoredEventProposal:
        proposal_id = current.draft.proposal_id
        meetings = event.meetings(proposal_id)
        recoverable = (PublicationStatus.CALENDAR_PENDING, PublicationStatus.MANUAL)
        while current.status in recoverable:
            index = len(current.series_calendar_refs)
            if index == len(meetings):
                if current.status is PublicationStatus.MANUAL:
                    return current
                return self._confirm_calendar(current, current.series_calendar_refs[0])
            if current.status is PublicationStatus.MANUAL and not current.series_write_pending:
                return current
            meeting_id, meeting = meetings[index]
            if current.series_write_pending:
                reference = await self._calendar.find(meeting_id, meeting)
            else:
                if current.open_question is not None or self._clock() >= event.starts_at:
                    return current
                claimed = replace(current, series_write_pending=True)
                if not self._store.save(claimed, expected=current):
                    return self._get(proposal_id)
                current = claimed
                reference = await self._calendar.create(meeting_id, meeting)
            if reference is None:
                return self._get(proposal_id)
            while current.status in recoverable and (
                len(current.series_calendar_refs) == index and current.series_write_pending
            ):
                next_state = replace(
                    current,
                    series_calendar_refs=(*current.series_calendar_refs, reference),
                    series_write_pending=False,
                )
                if self._store.save(next_state, expected=current):
                    current = next_state
                    break
                current = self._get(proposal_id)
        return current

    def _confirm_calendar(
        self, pending: StoredEventProposal, calendar_ref: str
    ) -> StoredEventProposal:
        while pending.status is PublicationStatus.CALENDAR_PENDING:
            confirmed = replace(
                pending, status=PublicationStatus.CALENDAR_CONFIRMED, calendar_ref=calendar_ref
            )
            if self._store.save(confirmed, expected=pending):
                return confirmed
            pending = self._get(pending.draft.proposal_id)
        return pending

    def confirmed_scheduled(self) -> list[tuple[StoredEventProposal, EventPublicationResult]]:
        return [
            (proposal, self._result(proposal)) for proposal in self._store.confirmed_scheduled()
        ]

    def inspect_approved(
        self, proposal_id: str, revision: int, actor_id: str
    ) -> StoredEventProposal:
        current = self._get(proposal_id)
        current.draft.approve_admin(actor_id, revision, self._channel_admins)
        return current

    def _get(self, proposal_id: str) -> StoredEventProposal:
        stored = self._store.get(proposal_id)
        if stored is None:
            raise ValueError("event proposal was not found")
        return stored

    def _manual(self, current: StoredEventProposal) -> StoredEventProposal:
        if current.status not in (
            PublicationStatus.DRAFT,
            PublicationStatus.CALENDAR_PENDING,
            PublicationStatus.CALENDAR_CONFIRMED,
        ):
            return current
        manual = replace(current, status=PublicationStatus.MANUAL)
        preview = current.draft.preview
        series_incomplete = (
            preview is not None
            and preview.event.weekly_count > 1
            and current.status is PublicationStatus.CALENDAR_PENDING
        )
        save = self._store.handoff_series if series_incomplete else self._store.save
        if save(manual, expected=current):
            return manual
        latest = self._get(current.draft.proposal_id)
        if latest.draft.revision != current.draft.revision:
            raise ValueError("event proposal changed before manual handoff")
        return latest

    @staticmethod
    def _result(proposal: StoredEventProposal) -> EventPublicationResult:
        return EventPublicationResult(
            proposal.calendar_ref,
            proposal.post_ref,
            manual_required=proposal.status is PublicationStatus.MANUAL,
            publish_at=(
                proposal.publish_at
                if proposal.status is PublicationStatus.CALENDAR_CONFIRMED
                else None
            ),
            paused=proposal.open_question is not None or proposal.pending_amendment_id is not None,
            needs_new_time=proposal.needs_new_time,
            cancelled=proposal.status is PublicationStatus.CANCELLED,
            series_calendar_refs=proposal.series_calendar_refs,
            pending=proposal.status
            in (
                PublicationStatus.CALENDAR_PENDING,
                PublicationStatus.POST_PENDING,
            ),
        )
