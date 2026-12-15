from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

MAX_WEEKLY_MEETINGS = 26

VENUE_CODES = (
    "hall",
    "meetup-room",
    "dnd-room",
    "museum",
    "kitchen",
    "snack-bar",
    "whole-space",
    "off-site",
)

_VENUE_ALIASES = {
    "холл": "hall",
    "холл с телевизором": "hall",
    "митапхана": "meetup-room",
    "дндшная": "dnd-room",
    "музей": "museum",
    "кухня": "kitchen",
    "закусочная": "snack-bar",
    "весь хакерспейс": "whole-space",
    "весь спейс": "whole-space",
}


class Participation(StrEnum):
    PAID = "paid"
    MINIMUM = "minimum"
    FREE = "free"
    DONATION = "donation"

    @property
    def requires_payment(self) -> bool:
        return self in (Participation.PAID, Participation.MINIMUM)


@dataclass(frozen=True)
class PublicEvent:
    """The public facts of an event or of the first meeting in a weekly series."""

    title: str
    description: str
    starts_at: datetime
    ends_at: datetime
    venue: str
    fee_kzt: int | None
    payment_instructions: str | None
    public_contact: str | None = None
    venue_code: str | None = None
    participation: Participation = Participation.PAID
    weekly_count: int = 1
    speaker: str | None = None
    game_system: str | None = None
    difficulty: str | None = None
    preparation: str | None = None
    open_seats: int | None = None
    venue_url: str | None = None
    description_highlight: str | None = None
    dnd_emoji: dict[str, str] | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("title", self.title),
            ("description", self.description),
            ("venue", self.venue),
        ):
            if not value.strip():
                raise ValueError(f"event {name} must not be blank")
        if self.starts_at.utcoffset() is None or self.ends_at.utcoffset() is None:
            raise ValueError("event times must include a timezone")
        if self.ends_at <= self.starts_at:
            raise ValueError("event must end after it starts")
        if self.venue_code is not None and self.venue_code not in VENUE_CODES:
            raise ValueError("unknown event venue code")
        if self.fee_kzt is not None and (type(self.fee_kzt) is not int or self.fee_kzt <= 0):
            raise ValueError("event price must be a positive amount in whole tenge")
        if self.participation.requires_payment and self.fee_kzt is None:
            raise ValueError("paid event requires a price")
        if self.participation is Participation.FREE and (
            self.fee_kzt is not None or self.payment_instructions
        ):
            raise ValueError("free event cannot have payment terms")

        if type(self.weekly_count) is not int or not 1 <= self.weekly_count <= MAX_WEEKLY_MEETINGS:
            raise ValueError("weekly series needs a supported finite meeting count")
        if self.weekly_count > 1 and self.ends_at - self.starts_at > timedelta(days=7):
            raise ValueError("meetings in a weekly series cannot overlap")

    def meetings(self, event_id: str) -> tuple[tuple[str, "PublicEvent"], ...]:
        return (
            (event_id, replace(self, weekly_count=1)),
            *(
                (
                    f"{event_id}:occurrence:{index + 1}",
                    replace(
                        self,
                        starts_at=self.starts_at + timedelta(weeks=index),
                        ends_at=self.ends_at + timedelta(weeks=index),
                        weekly_count=1,
                    ),
                )
                for index in range(1, self.weekly_count)
            ),
        )

    @property
    def participation_label(self) -> str:
        if self.participation is Participation.FREE:
            return "Бесплатно"
        if self.participation is Participation.DONATION:
            label = "Вход свободный, донат по желанию"
            if self.fee_kzt is not None:
                label += f" · Рекомендуемый донат {self.fee_kzt} ₸"
            return label
        prefix = "Вход от" if self.participation is Participation.MINIMUM else "Вход"
        return f"{prefix} {self.fee_kzt} ₸"

    @property
    def participation_text(self) -> str:
        if not self.payment_instructions:
            return self.participation_label
        return f"{self.participation_label} · {self.payment_instructions}"

    @property
    def reservation_venue(self) -> str | None:
        if self.venue_code == "off-site":
            return None
        if self.venue_code is not None:
            return self.venue_code
        venue = " ".join(self.venue.casefold().split())
        return _VENUE_ALIASES.get(venue, venue)


@dataclass(frozen=True)
class EventPreview:
    event: PublicEvent
    channel: str
    caption: str
    cover_ref: str

    def __post_init__(self) -> None:
        if not (self.channel.strip() and self.caption.strip() and self.cover_ref.strip()):
            raise ValueError("event preview requires a channel, caption and cover")


@dataclass(frozen=True)
class ApprovedEvent:
    proposal_id: str
    revision: int
    preview: EventPreview


@dataclass(frozen=True)
class EventProposalDraft:
    proposal_id: str
    author_id: str
    revision: int = 0
    preview: EventPreview | None = None
    author_approved: bool = False
    returned_feedback: str | None = None

    def with_preview(self, preview: EventPreview) -> "EventProposalDraft":
        return replace(
            self,
            revision=self.revision + 1,
            preview=preview,
            author_approved=False,
            returned_feedback=None,
        )

    def _preview_at(self, revision: int) -> EventPreview:
        if self.preview is None or revision != self.revision or self.returned_feedback is not None:
            raise ValueError("select the latest preview version")
        return self.preview

    def approve_author(self, actor_id: str, revision: int) -> "EventProposalDraft":
        if actor_id != self.author_id:
            raise ValueError("only the proposal author can approve the preview")
        self._preview_at(revision)
        return replace(self, author_approved=True)

    def approve_admin(
        self, actor_id: str, revision: int, channel_admins: Mapping[str, str]
    ) -> ApprovedEvent:
        preview = self._preview_at(revision)
        if not self.author_approved:
            raise ValueError("author approval is required before admin review")
        if channel_admins.get(preview.channel) != actor_id:
            raise ValueError("only the selected channel admin can approve the event")
        return ApprovedEvent(self.proposal_id, self.revision, preview)
