from dataclasses import replace

from hackerspace_backend.application.event_store import (
    EventProposalStore,
    PublicationStatus,
    StoredEventProposal,
)
from hackerspace_backend.domain.event_proposal import EventPreview, EventProposalDraft


class EventDraftForbidden(PermissionError):
    """Draft creation requires verified resident membership."""


class PrepareEvent:
    def __init__(self, store: EventProposalStore) -> None:
        self._store = store

    def start(
        self, proposal_id: str, author_id: str, *, verified_resident: bool
    ) -> EventProposalDraft:
        if not verified_resident:
            raise EventDraftForbidden("draft creation requires a verified resident")
        draft = EventProposalDraft(proposal_id, author_id)
        if not self._store.save(StoredEventProposal(draft), expected=None):
            raise ValueError("event proposal already exists")
        return draft

    def is_author(self, proposal_id: str, actor_id: str) -> bool:
        current = self._store.get(proposal_id)
        return current is not None and current.draft.author_id == actor_id

    def current_author_draft(self, proposal_id: str, author_id: str) -> EventProposalDraft | None:
        current = self._store.get(proposal_id)
        if current is None or current.status is not PublicationStatus.DRAFT:
            return None
        draft = current.draft
        if draft.author_id != author_id or draft.author_approved:
            return None
        return draft

    def set_preview(
        self, proposal_id: str, actor_id: str, revision: int, preview: EventPreview
    ) -> EventProposalDraft:
        current = self._editable(proposal_id, revision)
        if actor_id != current.draft.author_id:
            raise ValueError("only the proposal author can change the preview")
        return self._save(current, current.draft.with_preview(preview))

    def begin_revision(self, proposal_id: str, actor_id: str, revision: int) -> EventProposalDraft:
        current = self._editable(proposal_id, revision)
        if actor_id != current.draft.author_id:
            raise ValueError("only the proposal author can change the preview")
        draft = replace(current.draft, revision=revision + 1, preview=None, author_approved=False)
        return self._save(current, draft)

    def returned_preview(
        self, proposal_id: str, actor_id: str, revision: int
    ) -> tuple[EventProposalDraft, EventPreview]:
        draft = self._editable(proposal_id, revision).draft
        if draft.author_id != actor_id or draft.returned_feedback is None or draft.preview is None:
            raise ValueError("this revision is not available to the author")
        return draft, draft.preview

    def approve_preview(self, proposal_id: str, actor_id: str, revision: int) -> EventProposalDraft:
        current = self._editable(proposal_id, revision)
        return self._save(current, current.draft.approve_author(actor_id, revision))

    def withdraw(self, proposal_id: str, actor_id: str, revision: int) -> None:
        current = self._editable(proposal_id, revision)
        if actor_id != current.draft.author_id:
            raise ValueError("only the proposal author can withdraw the draft")
        withdrawn = replace(
            current,
            status=PublicationStatus.WITHDRAWN,
            draft=replace(current.draft, author_approved=False),
        )
        if not self._store.save(withdrawn, expected=current):
            raise ValueError("event proposal changed before withdrawal")

    def _editable(self, proposal_id: str, revision: int) -> StoredEventProposal:
        current = self._store.get(proposal_id)
        if current is None:
            raise ValueError("event proposal was not found")
        if current.draft.revision != revision:
            raise ValueError("select the latest preview version")
        if current.status is not PublicationStatus.DRAFT:
            raise ValueError("event publication has already started")
        return current

    def _save(self, current: StoredEventProposal, draft: EventProposalDraft) -> EventProposalDraft:
        if not self._store.save(replace(current, draft=draft), expected=current):
            raise ValueError("event proposal changed while preparing the preview")
        return draft
