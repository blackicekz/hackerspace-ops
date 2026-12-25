import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from uuid import uuid4

from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournalReader
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.adapters.google_sheets_auth import GoogleSheetsToken
from hackerspace_backend.application.budget import Budget, BudgetRoles
from hackerspace_backend.application.budget_journal import JournalView
from hackerspace_backend.application.fundraising import FundraisingBudget
from hackerspace_backend.domain.budget_tariff import TariffVersion

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.budget_loop import BudgetLoop
from hackerspace_agent.infrastructure.budget_analytics import REPORT_TOOL
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_group import GROUP_TOOLS
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget
from hackerspace_agent.infrastructure.config import BudgetConfig, ConfigurationError
from hackerspace_agent.infrastructure.contribution_posts import ContributionPosts
from hackerspace_agent.infrastructure.fundraising import Fundraising


class UuidIdentifierGenerator:
    def new_id(self) -> str:
        return uuid4().hex


def _period_labels(catalog: Path) -> dict[date, str]:
    parsed = json.loads(catalog.read_text(encoding="utf-8"))
    return {
        date.fromisoformat(month): str(label) for month, label in parsed["period_labels"].items()
    }


def _journal_reader(config: BudgetConfig) -> GoogleSheetsJournalReader | None:
    if not config.journal_spreadsheet_id:
        return None
    access_token: Callable[[], str]
    if config.sheets_service_account_file:
        access_token = GoogleSheetsToken(Path(config.sheets_service_account_file), read_only=True)
    elif config.sheets_access_token_file:
        token_path = Path(config.sheets_access_token_file)

        def read_token_file() -> str:
            return token_path.read_text(encoding="utf-8").strip()

        access_token = read_token_file
    else:
        raise ConfigurationError("Set a Sheets service account file or OAuth token file")
    return GoogleSheetsJournalReader(config.journal_spreadsheet_id, access_token)


def build_budget_components(config: BudgetConfig) -> tuple[Budget, SqliteBudgetStore, CodexBudget]:
    database = Path(config.sqlite_path)
    database.parent.mkdir(parents=True, exist_ok=True)
    store = SqliteBudgetStore(database)
    roles = BudgetRoles(
        config.accountant_id,
        config.administrator_id,
        config.events_lead_id,
        expense_recorder_id=config.expense_recorder_id,
    )
    journal = None
    reader = _journal_reader(config)
    if reader is not None:
        catalog = Path(config.journal_catalog_file) if config.journal_catalog_file else None
        journal = JournalView(
            reader.load,
            store.journal_revision,
            period_labels=lambda: _period_labels(catalog) if catalog is not None else {},
        )
    try:
        tariffs = tuple(
            TariffVersion(
                item["id"],
                item["name"],
                item["amount"],
                date.fromisoformat(item["starts_on"]),
                date.fromisoformat(item["ends_before"]) if item.get("ends_before") else None,
            )
            for item in json.loads(config.tariffs_json)
        )
        service = Budget(
            store, UuidIdentifierGenerator(), store, roles, config.recipient_refs, tariffs, journal
        )
    except (ValueError, TypeError, KeyError) as error:
        raise ConfigurationError("Invalid HACKERSPACE_BUDGET_TARIFFS") from error
    oauth = CodexOAuth(Path(config.oauth_cache), config.oauth_account)
    return service, store, CodexBudget(config.model, oauth.respond)


def build_budget(config: BudgetConfig) -> TelegramBudget:
    service, store, provider = build_budget_components(config)
    report_tools = (REPORT_TOOL,) if config.analytics_enabled else ()
    loop = BudgetLoop(provider, (*BUDGET_TOOLS, *report_tools))
    reader = _journal_reader(config)
    posts = (
        ContributionPosts(store, loop, config.resident_chat_id, reader.published_payments)
        if reader is not None and config.contribution_posts_enabled
        else None
    )
    catalog = Path(config.journal_catalog_file) if config.journal_catalog_file else None
    fundraising = (
        Fundraising(
            store,
            loop,
            config.resident_chat_id,
            FundraisingBudget(
                reader.load,
                lambda: _period_labels(catalog) if catalog is not None else {},
                service.require_fundraising_access,
            ),
        )
        if reader is not None
        else None
    )
    return TelegramBudget(
        service,
        store,
        loop,
        provider,
        config.resident_chat_id,
        config.accountant_id,
        group_loop=BudgetLoop(provider, (*GROUP_TOOLS, *report_tools)),
        analytics_enabled=config.analytics_enabled,
        contribution_posts=posts,
        fundraising=fundraising,
        fundraising_enabled=config.fundraising_enabled,
        journal_has_payment=reader.has_factual_payment if reader is not None else None,
    )
