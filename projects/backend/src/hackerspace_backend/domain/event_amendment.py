from dataclasses import dataclass
from enum import StrEnum

from hackerspace_backend.domain.event_proposal import EventPreview


class AmendmentKind(StrEnum):
    MOVE = "move"
    CANCEL = "cancel"


@dataclass(frozen=True)
class EventAmendment:
    amendment_id: str
    event_id: str
    base_revision: int
    kind: AmendmentKind
    replacement: EventPreview | None = None
    original_post_caption: str | None = None
    notice: str | None = None
    occurrence_index: int | None = None
    series_caption: str | None = None
    series_cover_ref: str | None = None

    def validate_against(self, original: EventPreview, *, has_post: bool) -> None:
        if (
            self.occurrence_index is not None
            and not has_post
            and not ((self.series_caption or "").strip() and (self.series_cover_ref or "").strip())
        ):
            raise ValueError("an unpublished series needs an updated caption and cover")
        if self.kind is AmendmentKind.MOVE:
            if self.replacement is None:
                raise ValueError("move requires a replacement announcement")
            if self.replacement.event.weekly_count != 1:
                raise ValueError("a move must describe one replacement meeting")
            if self.replacement.channel != original.channel:
                raise ValueError("an amendment keeps the original channel")
            old = original.event
            new = self.replacement.event
            if (old.starts_at, old.ends_at, old.venue, old.venue_code) == (
                new.starts_at,
                new.ends_at,
                new.venue,
                new.venue_code,
            ):
                raise ValueError("move must change the event time or venue")
        elif self.replacement is not None:
            raise ValueError("cancellation does not have a replacement announcement")

        if has_post:
            marker = "Перенесено" if self.kind is AmendmentKind.MOVE else "Отменено"
            if not self.original_post_caption or marker not in self.original_post_caption:
                raise ValueError("the original post needs an explicit amendment marker")
            if not (self.notice or "").strip():
                raise ValueError("the channel needs a separate amendment notice")
        elif self.original_post_caption is not None or self.notice is not None:
            raise ValueError("an unpublished announcement has no public post to amend")
