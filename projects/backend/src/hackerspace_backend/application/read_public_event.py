from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from hackerspace_backend.application.event_store import (
    EventProposalStore,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.domain.event_proposal import PublicEvent


@dataclass(frozen=True)
class PublicEventView:
    event_id: str
    event: PublicEvent
    calendar_ref: str
    cancelled: bool = False
    meetings: tuple[PublicEvent, ...] = ()


class ReadPublicEvent:
    def __init__(self, store: EventProposalStore) -> None:
        self._store = store

    def execute(self, event_id: str) -> PublicEventView | None:
        return _project(self._store.get(event_id))


def upcoming_events(entries: Iterable[StoredEventProposal], now: datetime) -> list[PublicEvent]:
    meetings: list[PublicEvent] = []
    for entry in entries:
        view = _project(entry)
        if view is None or view.cancelled:
            continue
        meetings.extend(event for event in (view.meetings or (view.event,)) if event.ends_at > now)
    return sorted(meetings, key=lambda event: (event.starts_at, event.title))


def _project(current: StoredEventProposal | None) -> PublicEventView | None:
    if current is None or current.calendar_ref is None or current.draft.preview is None:
        return None
    event_id = current.draft.proposal_id
    event = current.draft.preview.event
    cancelled = current.status is PublicationStatus.CANCELLED
    package = current.pending_amendment if current.amendment_calendar_applied else None
    if event.weekly_count > 1:
        overrides = current.series_overrides.copy()
        if package is not None and package.occurrence_index is not None:
            overrides[package.occurrence_index] = (
                package.replacement.event if package.replacement else None
            )
        meetings = tuple(
            meeting
            for index, (_, original) in enumerate(event.meetings(event_id))
            if (meeting := overrides.get(index, original)) is not None
        )
        return PublicEventView(event_id, event, current.calendar_ref, not meetings, meetings)
    if current.amendment_calendar_applied and current.pending_amendment is not None:
        replacement = current.pending_amendment.replacement
        if replacement is None:
            cancelled = True
        else:
            event = replacement.event
    return PublicEventView(event_id, event, current.calendar_ref, cancelled)
