import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hackerspace_backend.application.event_store import (
    CalendarClaim,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.domain.event_amendment import AmendmentKind, EventAmendment
from hackerspace_backend.domain.event_proposal import (
    EventPreview,
    EventProposalDraft,
    Participation,
    PublicEvent,
)


class SqliteEventProposalStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS event_proposal ("
                "id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS event_reservation ("
                "id TEXT PRIMARY KEY, venue TEXT NOT NULL, starts_at TEXT NOT NULL, "
                "ends_at TEXT NOT NULL)"
            )

    def claim_calendar(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> CalendarClaim:
        preview = proposal.draft.preview
        assert preview is not None
        event = preview.event
        proposal_id = proposal.draft.proposal_id
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not _is_current(db, expected):
                return CalendarClaim.CHANGED
            for meeting_id, meeting in event.meetings(proposal_id):
                if not _reserve(db, meeting_id, meeting, excluding=meeting_id):
                    db.rollback()
                    return CalendarClaim.VENUE_BUSY
            db.execute(
                "UPDATE event_proposal SET snapshot = ? WHERE id = ?",
                (_encode(proposal), proposal_id),
            )
        return CalendarClaim.CLAIMED

    def claim_amendment(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> CalendarClaim:
        package = expected.pending_amendment
        assert package is not None
        event_id = expected.draft.proposal_id
        meeting_id, _, _ = expected.selected_event(package.occurrence_index)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not _is_current(db, expected):
                return CalendarClaim.CHANGED
            if package.replacement is not None and not _reserve(
                db, f"amendment:{meeting_id}", package.replacement.event, excluding=meeting_id
            ):
                return CalendarClaim.VENUE_BUSY
            db.execute(
                "UPDATE event_proposal SET snapshot = ? WHERE id = ?", (_encode(proposal), event_id)
            )
        return CalendarClaim.CLAIMED

    def confirm_amendment(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> bool:
        return self._finish_reservation(proposal, expected, confirmed=True)

    def release_amendment(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> bool:
        return self._finish_reservation(proposal, expected, confirmed=False)

    def _finish_reservation(
        self, proposal: StoredEventProposal, expected: StoredEventProposal, *, confirmed: bool
    ) -> bool:
        event_id = expected.draft.proposal_id
        package = expected.pending_amendment
        assert package is not None
        meeting_id, _, _ = expected.selected_event(package.occurrence_index)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not _is_current(db, expected):
                return False
            provisional_key = f"amendment:{meeting_id}"
            if confirmed:
                db.execute("DELETE FROM event_reservation WHERE id = ?", (meeting_id,))
                db.execute(
                    "UPDATE event_reservation SET id = ? WHERE id = ?",
                    (meeting_id, provisional_key),
                )
            else:
                db.execute("DELETE FROM event_reservation WHERE id = ?", (provisional_key,))
            db.execute(
                "UPDATE event_proposal SET snapshot = ? WHERE id = ?", (_encode(proposal), event_id)
            )
        return True

    def handoff_series(
        self, proposal: StoredEventProposal, *, expected: StoredEventProposal
    ) -> bool:
        preview = expected.draft.preview
        assert preview is not None
        event_id = expected.draft.proposal_id
        meetings = preview.event.meetings(event_id)
        attempted = len(expected.series_calendar_refs) + int(expected.series_write_pending)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not _is_current(db, expected):
                return False
            db.executemany(
                "DELETE FROM event_reservation WHERE id = ?",
                ((meeting_id,) for meeting_id, _ in meetings[attempted:]),
            )
            db.execute(
                "UPDATE event_proposal SET snapshot = ? WHERE id = ?", (_encode(proposal), event_id)
            )
        return True

    def due(self, now: datetime) -> list[StoredEventProposal]:
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                "SELECT snapshot FROM event_proposal "
                "WHERE json_extract(snapshot, '$.status') "
                "IN ('calendar_pending', 'calendar_confirmed') "
                "AND json_extract(snapshot, '$.publish_at') <= ? "
                "ORDER BY json_extract(snapshot, '$.publish_at'), id",
                (now.astimezone(UTC).isoformat(timespec="microseconds"),),
            ).fetchall()
        return [_decode(row[0]) for row in rows]

    def confirmed_scheduled(self) -> list[StoredEventProposal]:
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                "SELECT snapshot FROM event_proposal "
                "WHERE json_extract(snapshot, '$.status') = 'published' "
                "AND json_extract(snapshot, '$.scheduled_post_revision') "
                "= json_extract(snapshot, '$.draft.revision') "
                "AND json_extract(snapshot, '$.pending_amendment') IS NULL"
            ).fetchall()
        return [_decode(row[0]) for row in rows]

    def calendar_events(self) -> list[StoredEventProposal]:
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                "SELECT snapshot FROM event_proposal "
                "WHERE json_extract(snapshot, '$.calendar_ref') IS NOT NULL"
            ).fetchall()
        return [_decode(row[0]) for row in rows]

    def get(self, proposal_id: str) -> StoredEventProposal | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT snapshot FROM event_proposal WHERE id = ?", (proposal_id,)
            ).fetchone()
        return _decode(row[0]) if row is not None else None

    def save(self, proposal: StoredEventProposal, *, expected: StoredEventProposal | None) -> bool:
        proposal_id = proposal.draft.proposal_id
        with closing(sqlite3.connect(self._path)) as db, db:
            if expected is None:
                cursor = db.execute(
                    "INSERT INTO event_proposal (id, snapshot) VALUES (?, ?) "
                    "ON CONFLICT DO NOTHING",
                    (proposal_id, _encode(proposal)),
                )
            else:
                if expected.draft.proposal_id != proposal_id:
                    raise ValueError("cannot change the proposal identity")
                cursor = db.execute(
                    "UPDATE event_proposal SET snapshot = ? WHERE id = ? AND snapshot = ?",
                    (_encode(proposal), proposal_id, _encode(expected)),
                )
            return cursor.rowcount == 1


def _is_current(db: sqlite3.Connection, expected: StoredEventProposal) -> bool:
    row = db.execute(
        "SELECT snapshot FROM event_proposal WHERE id = ?", (expected.draft.proposal_id,)
    ).fetchone()
    return row is not None and row[0] == _encode(expected)


def _reserve(db: sqlite3.Connection, key: str, event: PublicEvent, *, excluding: str) -> bool:
    venue = event.reservation_venue
    if venue is None:
        return True
    start = event.starts_at.astimezone(UTC).isoformat(timespec="microseconds")
    end = event.ends_at.astimezone(UTC).isoformat(timespec="microseconds")
    blocked = db.execute(
        "SELECT 1 FROM event_reservation WHERE id != ? AND starts_at < ? "
        "AND ends_at > ? AND (venue = ? OR venue = 'whole-space' OR ? = 'whole-space')",
        (excluding, end, start, venue, venue),
    ).fetchone()
    if blocked is not None:
        return False
    db.execute("INSERT INTO event_reservation VALUES (?, ?, ?, ?)", (key, venue, start, end))
    return True


def _encode(proposal: StoredEventProposal) -> str:
    data = asdict(proposal)
    if proposal.draft.returned_feedback is None:
        data["draft"].pop("returned_feedback")
    if proposal.draft.preview is not None:
        _encode_preview_dates(data["draft"]["preview"], proposal.draft.preview)
    if proposal.publish_at is None:
        data.pop("publish_at")
    else:
        data["publish_at"] = proposal.publish_at.astimezone(UTC).isoformat(timespec="microseconds")
    if proposal.open_question is None:
        data.pop("open_question")
    if not proposal.needs_new_time:
        data.pop("needs_new_time")
    if proposal.pending_amendment is None:
        data.pop("pending_amendment")
    elif proposal.pending_amendment.replacement is not None:
        _encode_preview_dates(
            data["pending_amendment"]["replacement"], proposal.pending_amendment.replacement
        )
    for key in (
        "amendment_draft_id",
        "amendment_review_context",
        "amendment_feedback",
        "amendment_author_approved",
        "amendment_calendar_pending",
        "amendment_calendar_applied",
        "amendment_original_marked",
        "amendment_notice_pending",
        "last_amendment_id",
        "last_amendment_kind",
        "last_notice_ref",
        "series_calendar_refs",
        "series_write_pending",
        "scheduled_post_revision",
    ):
        if not data[key]:
            data.pop(key)
    if proposal.amendment_draft_occurrence is None:
        data.pop("amendment_draft_occurrence")
    if not proposal.series_overrides:
        data.pop("series_overrides")
    else:
        for index, event in proposal.series_overrides.items():
            if event is not None:
                _encode_event(data["series_overrides"][index], event)
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _decode(snapshot: str) -> StoredEventProposal:
    data = json.loads(snapshot)
    draft = data["draft"]
    if draft["preview"] is not None:
        draft["preview"] = _decode_preview(draft["preview"])
    pending = data.get("pending_amendment")
    if pending is not None:
        pending["kind"] = AmendmentKind(pending["kind"])
        if pending["replacement"] is not None:
            pending["replacement"] = _decode_preview(pending["replacement"])
        pending = EventAmendment(**pending)
    return StoredEventProposal(
        draft=EventProposalDraft(**draft),
        status=PublicationStatus(data["status"]),
        calendar_ref=data["calendar_ref"],
        post_ref=data["post_ref"],
        approved_by=data.get("approved_by"),
        publish_at=datetime.fromisoformat(data["publish_at"]) if data.get("publish_at") else None,
        open_question=data.get("open_question"),
        needs_new_time=data.get("needs_new_time", False),
        pending_amendment=pending,
        amendment_draft_id=data.get("amendment_draft_id"),
        amendment_draft_occurrence=data.get("amendment_draft_occurrence"),
        amendment_review_context=data.get("amendment_review_context"),
        amendment_feedback=data.get("amendment_feedback"),
        amendment_author_approved=data.get("amendment_author_approved", False),
        amendment_calendar_pending=data.get("amendment_calendar_pending", False),
        amendment_calendar_applied=data.get("amendment_calendar_applied", False),
        amendment_original_marked=data.get("amendment_original_marked", False),
        amendment_notice_pending=data.get("amendment_notice_pending", False),
        last_amendment_id=data.get("last_amendment_id"),
        last_amendment_kind=(
            AmendmentKind(data["last_amendment_kind"]) if data.get("last_amendment_kind") else None
        ),
        last_notice_ref=data.get("last_notice_ref"),
        series_calendar_refs=tuple(data.get("series_calendar_refs", ())),
        series_write_pending=data.get("series_write_pending", False),
        scheduled_post_revision=data.get("scheduled_post_revision"),
        series_overrides={
            int(index): _decode_event(event) if event is not None else None
            for index, event in data.get("series_overrides", {}).items()
        },
    )


def _encode_preview_dates(snapshot: dict[str, Any], preview: EventPreview) -> None:
    _encode_event(snapshot["event"], preview.event)


def _encode_event(public: dict[str, Any], event: PublicEvent) -> None:
    if event.participation is Participation.PAID:
        public.pop("participation")
    if event.venue_code is None:
        public.pop("venue_code")
    if event.weekly_count == 1:
        public.pop("weekly_count")
    public["starts_at"] = event.starts_at.isoformat()
    public["ends_at"] = event.ends_at.isoformat()


def _decode_event(event: dict[str, Any]) -> PublicEvent:
    event["participation"] = Participation(event.get("participation", "paid"))
    event["starts_at"] = datetime.fromisoformat(event["starts_at"])
    event["ends_at"] = datetime.fromisoformat(event["ends_at"])
    return PublicEvent(**event)


def _decode_preview(snapshot: dict[str, Any]) -> EventPreview:
    return EventPreview(
        event=_decode_event(snapshot["event"]),
        channel=snapshot["channel"],
        caption=snapshot["caption"],
        cover_ref=snapshot["cover_ref"],
    )
