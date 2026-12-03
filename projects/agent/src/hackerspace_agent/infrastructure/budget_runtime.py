import json
from datetime import date
from pathlib import Path
from uuid import uuid4

from hackerspace_backend.adapters.budget_sheets import GoogleSheetsJournalReader
from hackerspace_backend.adapters.budget_sqlite import SqliteBudgetStore
from hackerspace_backend.application.budget import Budget, BudgetRoles
from hackerspace_backend.application.budget_journal import JournalView
from hackerspace_backend.domain.budget_tariff import TariffVersion

from hackerspace_agent.adapters.budget_codex import CodexBudget
from hackerspace_agent.adapters.codex_oauth import CodexOAuth
from hackerspace_agent.budget_loop import BudgetLoop
from hackerspace_agent.infrastructure.budget_bridge import BUDGET_TOOLS
from hackerspace_agent.infrastructure.budget_telegram import TelegramBudget
from hackerspace_agent.infrastructure.config import BudgetConfig, ConfigurationError


class UuidIdentifierGenerator:
    def new_id(self) -> str:
        return uuid4().hex


def build_budget_components(config: BudgetConfig) -> tuple[Budget, SqliteBudgetStore, CodexBudget]:
    database = Path(config.sqlite_path)
    database.parent.mkdir(parents=True, exist_ok=True)
    store = SqliteBudgetStore(database)
    roles = BudgetRoles(config.accountant_id, config.administrator_id, config.events_lead_id)
    journal = None
    if config.journal_spreadsheet_id:
        if not config.sheets_access_token_file:
            raise ConfigurationError("HACKERSPACE_SHEETS_ACCESS_TOKEN_FILE is required")
        token_path = Path(config.sheets_access_token_file)
        reader = GoogleSheetsJournalReader(
            config.journal_spreadsheet_id, lambda: token_path.read_text(encoding="utf-8").strip()
        )
        journal = JournalView(reader.load, store.journal_revision)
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
    return TelegramBudget(
        service,
        store,
        BudgetLoop(provider, BUDGET_TOOLS),
        provider,
        config.resident_chat_id,
        config.accountant_id,
    )
