from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime

from hackerspace_backend.application.event_store import (
    EventProposalStore,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.domain.event_amendment import EventAmendment


class PrepareEventAmendment:
    def __init__(
        self,
        store: EventProposalStore,
        channel_admins: Mapping[str, str],
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._admins = channel_admins
        self._clock = clock

    def start(
        self,
        event_id: str,
        revision: int,
        actor_id: str,
        draft_id: str,
        *,
        occurrence_index: int | None = None,
    ) -> StoredEventProposal:
        current = self.inspect(event_id, revision, actor_id)
        _, selected, _ = current.selected_event(occurrence_index)
        if self._clock() >= selected.starts_at:
            raise ValueError("the chosen meeting has already started")
        if current.pending_amendment_id is not None:
            raise ValueError("another amendment is already open for this event")
        return self._save(
            current,
            replace(
                current, amendment_draft_id=draft_id, amendment_draft_occurrence=occurrence_index
            ),
        )

    def withdraw_draft(
        self, event_id: str, revision: int, actor_id: str, draft_id: str
    ) -> StoredEventProposal:
        current = self.inspect(event_id, revision, actor_id)
        if current.amendment_draft_id != draft_id or current.pending_amendment is not None:
            raise ValueError("this draft is no longer current")
        return self._restore_schedule(current)

    def hold(self, amendment: EventAmendment, actor_id: str) -> StoredEventProposal:
        current = self.inspect(amendment.event_id, amendment.base_revision, actor_id)
        if current.pending_amendment == amendment:
            return current
        if current.pending_amendment is not None or (
            current.amendment_draft_id is not None
            and (
                current.amendment_draft_id != amendment.amendment_id
                or current.amendment_draft_occurrence != amendment.occurrence_index
            )
        ):
            raise ValueError("another amendment is already open for this event")
        preview = current.draft.preview
        assert preview is not None
        if (
            amendment.replacement is not None
            and self._clock() >= amendment.replacement.event.starts_at
        ):
            raise ValueError("the replacement time has already started")
        _, selected, _ = current.selected_event(amendment.occurrence_index)
        if self._clock() >= selected.starts_at:
            raise ValueError("the chosen meeting has already started")
        amendment.validate_against(
            replace(preview, event=selected), has_post=current.post_ref is not None
        )
        return self._save(
            current,
            replace(
                current,
                pending_amendment=amendment,
                amendment_draft_id=None,
                amendment_draft_occurrence=None,
                amendment_review_context=None,
                amendment_feedback=None,
            ),
        )

    def approve_author(self, amendment: EventAmendment, actor_id: str) -> StoredEventProposal:
        current = self.inspect(amendment.event_id, amendment.base_revision, actor_id)
        if actor_id != current.draft.author_id or current.pending_amendment != amendment:
            raise ValueError("the event author must approve the exact amendment package")
        return self._save(current, replace(current, amendment_author_approved=True))

    def return_for_revision(
        self, amendment: EventAmendment, actor_id: str, draft_id: str, feedback: str, context: str
    ) -> StoredEventProposal:
        current = self.inspect(amendment.event_id, amendment.base_revision, actor_id)
        preview = current.draft.preview
        assert preview is not None
        if self._admins.get(preview.channel) != actor_id or not current.amendment_author_approved:
            raise ValueError("the selected channel admin must return an approved package")
        if current.pending_amendment != amendment or draft_id == amendment.amendment_id:
            raise ValueError("the amendment is no longer current")
        if current.amendment_calendar_pending or current.amendment_calendar_applied:
            raise ValueError("the calendar change has already started")
        returned = replace(
            current,
            pending_amendment=None,
            amendment_draft_id=draft_id,
            amendment_draft_occurrence=amendment.occurrence_index,
            amendment_author_approved=False,
            amendment_review_context=context,
            amendment_feedback=feedback,
        )
        return self._save(current, returned)

    def withdraw(self, amendment: EventAmendment, actor_id: str) -> StoredEventProposal:
        current = self.inspect(amendment.event_id, amendment.base_revision, actor_id)
        if current.amendment_calendar_pending or current.amendment_calendar_applied:
            raise ValueError("the calendar change has already started")
        if current.pending_amendment != amendment:
            raise ValueError("this amendment no longer holds the event")
        return self._restore_schedule(current)

    def _restore_schedule(self, current: StoredEventProposal) -> StoredEventProposal:
        missed_slot = current.publish_at is not None and current.publish_at <= self._clock()
        restored = replace(
            current,
            pending_amendment=None,
            amendment_draft_id=None,
            amendment_draft_occurrence=None,
            amendment_review_context=None,
            amendment_feedback=None,
            amendment_author_approved=False,
            publish_at=None if missed_slot else current.publish_at,
            needs_new_time=current.needs_new_time or missed_slot,
        )
        return self._save(current, restored)

    def active(self, event_id: str, draft_id: str, actor_id: str) -> StoredEventProposal:
        current = self._store.get(event_id)
        if current is None or current.pending_amendment_id != draft_id:
            raise ValueError("this amendment is no longer current")
        return self.inspect(event_id, current.draft.revision, actor_id)

    def inspect(self, event_id: str, revision: int, actor_id: str) -> StoredEventProposal:
        current = self._store.get(event_id)
        if current is None or current.draft.preview is None:
            raise ValueError("the event was not found")
        if current.draft.revision != revision:
            raise ValueError("the event has changed since the amendment was prepared")
        preview = current.draft.preview
        calendar_ready = current.status in (
            PublicationStatus.CALENDAR_CONFIRMED,
            PublicationStatus.PUBLISHED,
        )
        series_ready = (
            current.status is PublicationStatus.MANUAL
            and preview.event.weekly_count > 1
            and len(current.series_calendar_refs) == preview.event.weekly_count
        )
        if not (calendar_ready or series_ready):
            raise ValueError("an amendment requires a confirmed calendar event")
        if actor_id not in (current.draft.author_id, self._admins.get(preview.channel)):
            raise ValueError("only the event author or channel admin can propose an amendment")
        if preview.event.weekly_count == 1 and self._clock() >= preview.event.starts_at:
            raise ValueError("the event has already started")
        return current

    def _save(
        self, expected: StoredEventProposal, updated: StoredEventProposal
    ) -> StoredEventProposal:
        if not self._store.save(updated, expected=expected):
            raise ValueError("the event changed while updating the amendment")
        return updated
