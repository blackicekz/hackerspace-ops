from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from hackerspace_backend.adapters.event_google_calendar import GoogleEventCalendar
from hackerspace_backend.adapters.event_sqlite import SqliteEventProposalStore
from hackerspace_backend.adapters.google_sheets_auth import GoogleServiceAccountToken
from hackerspace_backend.application.apply_event_amendment import ApplyEventAmendment
from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.application.prepare_event_amendment import PrepareEventAmendment
from hackerspace_backend.application.publish_event import PublishEvent
from hackerspace_backend.application.read_public_event import upcoming_events
from hackerspace_backend.domain.event_proposal import VENUE_CODES, PublicEvent
from telegram import Bot

from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.adapters.event_codex import CodexEventExtractor
from hackerspace_agent.infrastructure.config import EventConfig
from hackerspace_agent.infrastructure.event_amendment_telegram import TelegramEventAmendments
from hackerspace_agent.infrastructure.event_dialogue_store import EventDialogueStore
from hackerspace_agent.infrastructure.event_intake import TelegramEventIntake, _caption
from hackerspace_agent.infrastructure.event_poster import EventPosterRenderer
from hackerspace_agent.infrastructure.event_telegram import (
    TelegramEventAnnouncements,
    TelegramEventApproval,
)


def build_events(
    config: EventConfig, bot: Bot
) -> tuple[TelegramEventApproval, TelegramEventIntake, Callable[[], list[PublicEvent]]]:
    database = Path(config.sqlite_path)
    store = SqliteEventProposalStore(database)
    replies = EventDialogueStore(database)
    prepare = PrepareEvent(store)

    def now() -> datetime:
        return datetime.now(UTC)

    calendar_token = GoogleServiceAccountToken(
        Path(config.calendar_key_file), "https://www.googleapis.com/auth/calendar.events"
    )
    oauth = CodexOAuth(Path(config.oauth_cache), config.oauth_account)
    admins = {"main": config.admin_id}
    destinations = {"main": config.destination_id}
    if config.dnd_admin_id is not None and config.dnd_destination_id is not None:
        admins["dnd"] = config.dnd_admin_id
        destinations["dnd"] = config.dnd_destination_id
    roles = {channel: str(admin) for channel, admin in admins.items()}
    calendar = GoogleEventCalendar(config.calendar_id, calendar_token, clock=now)
    announcements = TelegramEventAnnouncements(bot, destinations)
    publish = PublishEvent(calendar, announcements, roles, now, store)
    extractor = CodexEventExtractor(config.model, oauth.respond, VENUE_CODES)
    renderer = EventPosterRenderer(Path(config.poster_cli))
    amendments = TelegramEventAmendments(
        PrepareEventAmendment(store, roles, now),
        ApplyEventAmendment(store, calendar, roles, now, announcements),
        extractor,
        renderer,
        _caption,
        admins,
        replies,
        now,
        publish,
    )
    approval = TelegramEventApproval(prepare, publish, admins, replies, amendments)
    intake = TelegramEventIntake(
        prepare,
        approval,
        extractor,
        renderer,
        config.resident_chat_id,
        now,
        replies,
        frozenset(admins),
    )
    return approval, intake, lambda: upcoming_events(store.calendar_events(), now())
