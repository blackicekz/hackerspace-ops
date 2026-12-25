import os
from collections.abc import Mapping
from dataclasses import dataclass


class ConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class BotConfig:
    telegram_bot_token: str
    test_chat_id: int
    log_level: str


def load_bot_config(env: Mapping[str, str] | None = None) -> BotConfig:
    source = env if env is not None else os.environ
    token = _require(source, "TELEGRAM_BOT_TOKEN")
    chat_id = _require_int(source, "HACKERSPACE_TEST_CHAT_ID")
    log_level = source.get("HACKERSPACE_LOG_LEVEL") or "INFO"
    return BotConfig(telegram_bot_token=token, test_chat_id=chat_id, log_level=log_level)


def _require(source: Mapping[str, str], name: str) -> str:
    value = source.get(name)
    if not value:
        raise ConfigurationError(f"Missing required environment variable: {name}")
    return value


def _require_int(source: Mapping[str, str], name: str) -> int:
    value = _require(source, name)
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {name} must be an integer") from exc


@dataclass(frozen=True)
class BudgetConfig:
    accountant_id: int
    administrator_id: int
    events_lead_id: int
    resident_chat_id: int
    recipient_refs: frozenset[str]
    sqlite_path: str
    model: str
    oauth_cache: str
    oauth_account: str
    tariffs_json: str = "[]"
    journal_spreadsheet_id: str | None = None
    sheets_access_token_file: str | None = None
    sheets_service_account_file: str | None = None
    journal_catalog_file: str | None = None
    analytics_enabled: bool = False
    contribution_posts_enabled: bool = False
    fundraising_enabled: bool = False
    expense_recorder_id: int | None = None


def load_budget_config(env: Mapping[str, str] | None = None) -> BudgetConfig | None:
    source = env if env is not None else os.environ
    enabled = source.get("HACKERSPACE_BUDGET_ENABLED", "0")
    if enabled == "0":
        return None
    if enabled != "1":
        raise ConfigurationError("HACKERSPACE_BUDGET_ENABLED must be 0 or 1")
    recipient_refs = frozenset(
        ref.strip()
        for ref in _require(source, "HACKERSPACE_BUDGET_RECIPIENTS").split(",")
        if ref.strip()
    )
    if not recipient_refs:
        raise ConfigurationError("HACKERSPACE_BUDGET_RECIPIENTS must contain a recipient")
    expense_recorder_key = "HACKERSPACE_EXPENSE_RECORDER_ID"
    expense_recorder_id = (
        _require_int(source, expense_recorder_key) if source.get(expense_recorder_key) else None
    )
    if expense_recorder_id is not None and expense_recorder_id <= 0:
        raise ConfigurationError(f"{expense_recorder_key} must be a positive Telegram user ID")
    return BudgetConfig(
        expense_recorder_id=expense_recorder_id,
        accountant_id=_require_int(source, "HACKERSPACE_ACCOUNTANT_ID"),
        administrator_id=_require_int(source, "HACKERSPACE_BOT_ADMIN_ID"),
        events_lead_id=_require_int(source, "HACKERSPACE_EVENTS_LEAD_ID"),
        resident_chat_id=_require_int(source, "HACKERSPACE_RESIDENT_CHAT_ID"),
        recipient_refs=recipient_refs,
        sqlite_path=_require(source, "HACKERSPACE_BUDGET_DB"),
        model=source.get("HACKERSPACE_BUDGET_MODEL") or "gpt-6-luna",
        oauth_cache=_require(source, "HACKERSPACE_CODEX_CREDENTIAL_CACHE"),
        oauth_account=_require(source, "HACKERSPACE_CODEX_ACCOUNT_ID"),
        tariffs_json=source.get("HACKERSPACE_BUDGET_TARIFFS", "[]"),
        journal_spreadsheet_id=source.get("HACKERSPACE_BUDGET_SHEET_ID") or None,
        sheets_access_token_file=source.get("HACKERSPACE_SHEETS_ACCESS_TOKEN_FILE") or None,
        sheets_service_account_file=source.get("HACKERSPACE_SHEETS_SERVICE_ACCOUNT_FILE") or None,
        journal_catalog_file=source.get("HACKERSPACE_JOURNAL_CATALOG_FILE") or None,
        analytics_enabled=source.get("HACKERSPACE_BUDGET_ANALYTICS_ENABLED") == "1",
        contribution_posts_enabled=source.get("HACKERSPACE_CONTRIBUTION_POSTS_ENABLED") == "1",
        fundraising_enabled=source.get("HACKERSPACE_FUNDRAISING_ENABLED") == "1",
    )


@dataclass(frozen=True)
class EventConfig:
    resident_chat_id: int
    admin_id: int
    destination_id: int
    calendar_id: str
    calendar_key_file: str
    sqlite_path: str
    poster_cli: str
    model: str
    oauth_cache: str
    oauth_account: str
    dnd_admin_id: int | None = None
    dnd_destination_id: int | None = None


def load_event_config(env: Mapping[str, str] | None = None) -> EventConfig | None:
    source = env if env is not None else os.environ
    enabled = source.get("HACKERSPACE_EVENT_PUBLICATION_ENABLED", "0")
    if enabled == "0":
        return None
    if enabled != "1":
        raise ConfigurationError("HACKERSPACE_EVENT_PUBLICATION_ENABLED must be 0 or 1")
    dnd_admin = source.get("HACKERSPACE_EVENT_DND_ADMIN_ID")
    dnd_destination = source.get("HACKERSPACE_EVENT_DND_CHANNEL_ID")
    if bool(dnd_admin) != bool(dnd_destination):
        raise ConfigurationError("Configure both D&D event admin and destination")
    return EventConfig(
        resident_chat_id=_require_int(source, "HACKERSPACE_RESIDENT_CHAT_ID"),
        admin_id=_require_int(source, "HACKERSPACE_EVENT_MAIN_ADMIN_ID"),
        destination_id=_require_int(source, "HACKERSPACE_EVENT_MAIN_CHANNEL_ID"),
        calendar_id=_require(source, "HACKERSPACE_EVENT_CALENDAR_ID"),
        calendar_key_file=_require(source, "HACKERSPACE_EVENT_CALENDAR_KEY_FILE"),
        sqlite_path=_require(source, "HACKERSPACE_EVENT_DB"),
        poster_cli=source.get("HACKERSPACE_EVENT_POSTER_CLI")
        or "/opt/blackice-poster/poster-generator/local-generate.js",
        dnd_admin_id=_require_int(source, "HACKERSPACE_EVENT_DND_ADMIN_ID") if dnd_admin else None,
        dnd_destination_id=(
            _require_int(source, "HACKERSPACE_EVENT_DND_CHANNEL_ID") if dnd_destination else None
        ),
        model=source.get("HACKERSPACE_EVENT_MODEL") or "gpt-6-luna",
        oauth_cache=_require(source, "HACKERSPACE_CODEX_CREDENTIAL_CACHE"),
        oauth_account=_require(source, "HACKERSPACE_CODEX_ACCOUNT_ID"),
    )
