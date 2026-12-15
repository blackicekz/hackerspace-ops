from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from hackerspace_backend.domain.event_amendment import AmendmentKind, EventAmendment
from hackerspace_backend.domain.event_proposal import EventProposalDraft, PublicEvent


class PublicationStatus(StrEnum):
    DRAFT = "draft"
    WITHDRAWN = "withdrawn"
    CALENDAR_PENDING = "calendar_pending"
    CALENDAR_CONFIRMED = "calendar_confirmed"
    POST_PENDING = "post_pending"
    PUBLISHED = "published"
    MANUAL = "manual"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class StoredEventProposal:
    draft: EventProposalDraft
    status: PublicationStatus = PublicationStatus.DRAFT
    calendar_ref: str | None = None
    post_ref: str | None = None
    approved_by: str | None = None
    publish_at: datetime | None = None
    open_question: str | None = None
    needs_new_time: bool = False
    pending_amendment: EventAmendment | None = None
    amendment_draft_id: str | None = None
    amendment_draft_occurrence: int | None = None
    amendment_review_context: str | None = None
    amendment_feedback: str | None = None
    amendment_author_approved: bool = False
    amendment_calendar_pending: bool = False
    amendment_calendar_applied: bool = False
    amendment_original_marked: bool = False
    amendment_notice_pending: bool = False
    last_amendment_id: str | None = None
    last_amendment_kind: AmendmentKind | None = None
    last_notice_ref: str | None = None
    series_calendar_refs: tuple[str, ...] = ()
    series_write_pending: bool = False
    scheduled_post_revision: int | None = None

    series_overrides: dict[int, PublicEvent | None] = field(default_factory=dict)

    def selected_event(self, index: int | None) -> tuple[str, PublicEvent, str | None]:
        preview = self.draft.preview
        assert preview is not None
        if index is None:
            if preview.event.weekly_count != 1:
                raise ValueError("select a specific meeting in the series")
            return self.draft.proposal_id, preview.event, self.calendar_ref
        if preview.event.weekly_count == 1 or not 0 <= index < preview.event.weekly_count:
            raise ValueError("choose an existing meeting in the series")
        meeting_id, original = preview.event.meetings(self.draft.proposal_id)[index]
        event = self.series_overrides.get(index, original)
        if event is None:
            raise ValueError("that meeting was cancelled")
        return meeting_id, event, self.series_calendar_refs[index]

    def active_calendar_entries(self) -> tuple[tuple[str, PublicEvent, str | None], ...]:
        preview = self.draft.preview
        assert preview is not None
        if preview.event.weekly_count == 1:
            return (self.selected_event(None),)
        return tuple(
            self.selected_event(index)
            for index in range(preview.event.weekly_count)
            if index not in self.series_overrides or self.series_overrides[index] is not None
        )

    @property
    def next_publication_cutoff(self) -> datetime:
        preview = self.draft.preview
        assert preview is not None
        if not self.series_overrides:
            return preview.event.starts_at
        return min(
            (event.starts_at for _, event, _ in self.active_calendar_entries()),
            default=preview.event.starts_at,
        )

    @property
    def pending_amendment_id(self) -> str | None:
        return (
            self.pending_amendment.amendment_id
            if self.pending_amendment is not None
            else self.amendment_draft_id
        )


class CalendarClaim(StrEnum):
    CLAIMED = "claimed"
    CHANGED = "changed"
    VENUE_BUSY = "venue_busy"


class EventProposalStore(Protocol):
    def claim_calendar(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> CalendarClaim: ...

    def claim_amendment(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> CalendarClaim: ...

    def confirm_amendment(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> bool: ...

    def release_amendment(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> bool: ...

    def handoff_series(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> bool: ...

    def confirmed_scheduled(self) -> list[StoredEventProposal]: ...

    def due(self, now: datetime) -> list[StoredEventProposal]: ...

    def get(self, proposal_id: str) -> StoredEventProposal | None: ...

    def save(self, proposal: StoredEventProposal, *, expected: StoredEventProposal | None) -> bool:
        """Replace only the previously observed state, or insert if absent."""
