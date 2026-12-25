# Hackerspace Ops

Hackerspace Ops is an open-source operations bot for community hackerspaces. Its planned
capabilities are publishing event announcements and past-event articles/photos to a GitHub Pages
site, producing Instagram reels, managing calendar events, and posting upcoming events to Telegram.
Events may originate in the hackerspace Telegram chat or from direct instructions by authorized
residents.

The Telegram bot hosts a conversational agent for space-budget workflows. The agent interprets
messages and presents results. The backend applies business rules and authorization and calculates
financial reports. Commands and accountant buttons also handle specific operations. The event
ingestion slice uses a structured command and an application persistence port.

See [ADR 0009](specs/architecture/adr/0009-agent-runtime-and-explicit-tool-exposure.md) for runtime and tool boundaries.

## Requesting features and reporting bugs

Feature requests and bug reports go to this repository's GitHub Issues, using the issue templates.
Issues are the single intake: describe the problem and the observable result you expect; you do
not need to propose an implementation. Do not put tokens, passwords, or personal data into an
Issue.

An Issue is triaged into a specification when its observable behaviour requires one, implemented by
a contributor — a human developer with or without AI help, or a coding agent — reviewed by a human,
merged, and deployed. The states, labels, and who does what are in
[`docs/development/issue-lifecycle.md`](docs/development/issue-lifecycle.md).

## Development

Docker is the sole host prerequisite. Python, Make, pip, and project package managers are neither
required nor used on the host.

```sh
docker compose build
docker compose run --rm app check
docker compose run --rm app test
docker compose run --rm app shell
```

The `check` command is canonical: it runs formatting verification, linting, strict type checks,
architecture boundary checks, and all test suites inside Docker. Compose mounts the checkout for a
fast development loop. Run `docker compose build --no-cache` when validating toolchain changes.

The development process is agent-neutral: the same specifications, Definition of Done, and
canonical check apply to human developers and to coding agents. Humans start with
[`CONTRIBUTING.md`](CONTRIBUTING.md); coding agents start with [`AGENTS.md`](AGENTS.md) (or the
[`CLAUDE.md`](CLAUDE.md) adapter). Both lead to the same canonical documents under `docs/` and
`specs/`.

Enable the repository's pre-commit hook once per checkout:

```sh
git config --local core.hooksPath .githooks
```

With Docker running, the hook runs the same checks as CI against the staged files and
blocks the commit if any check fails.

## Running the bot

Copy `.env.example` to `.env`, fill in real values, and never commit `.env`:

```sh
docker compose up -d bot
```

The current bot is a minimal deployment bootstrap that only answers `/start` and `/help` in one
configured test group; see [`specs/features/bot-bootstrap/`](specs/features/bot-bootstrap/README.md).

## Architecture

Dependencies point inward:

```text
infrastructure -> adapters -> application -> domain
```

Application ports describe required external behavior. As capabilities are specified, independently
replaceable adapters will implement ports for platforms such as Telegram, GitHub, calendars, and
Instagram. The current in-memory adapter implements event storage for the first slice. See
`specs/architecture/` for the complete rules.
Infrastructure wires concrete adapters, configuration, and the deployable process together.

Callers sit on the outside of that picture: Telegram commands and the assistant tool interface are
both transports that authenticate a resident, invoke a use case, and present its result. Use cases
carry typed commands and typed result unions so that the same capability serves both. Terms such as
resident, transport, tool, assistant, and coding agent are defined in the
[glossary](specs/README.md#glossary).

## Adding a capability

1. Start from a `ready` Issue (see the [issue lifecycle](docs/development/issue-lifecycle.md)).
2. Add a feature directory and acceptance criteria under `specs/features/`, including the
   capability's tool exposure.
3. Add an acceptance test before production code.
4. Put business concepts in `src/domain` and orchestration plus ports in `src/application`.
5. Implement external details in `src/adapters`; wire deployable configuration in
   `src/infrastructure`.
6. Run `docker compose run --rm app check` and update architecture decisions when introducing a
   lasting tradeoff.

The full procedure is [`docs/workflows/implement-feature.md`](docs/workflows/implement-feature.md).

### Space budget bot

Set `HACKERSPACE_BUDGET_ENABLED=1` to enable the budget handler. Configure the
Telegram user IDs for the accountant, bot administrator and events lead. Optionally set
`HACKERSPACE_EXPENSE_RECORDER_ID` in the operator's deployment environment to a second
Telegram user ID. Both users can record completed expenses in private chat; the second
user does not receive payment cards or get other accountant permissions. Set
`HACKERSPACE_RESIDENT_CHAT_ID` to the membership chat and make the bot an
administrator of that chat for membership lookups. Set
`HACKERSPACE_BUDGET_RECIPIENTS` to the comma-separated references that identify
the space as the recipient on supported receipts.

For receipt destination checks, configure the receiving phone and known display
name as comma-separated references. The full phone or account printed on a
receipt takes precedence over the name. A mismatch prompts the user to check
the receipt before any claim can be recorded.

The budget agent calls Codex directly with the bot's own OAuth credential
cache. Set `HACKERSPACE_CODEX_CREDENTIAL_CACHE` to a private JSON file with
`access`, `refresh`, `expires` (Unix milliseconds) and `account_id`, and set
`HACKERSPACE_CODEX_ACCOUNT_ID` to the matching account. Mount the cache's
directory read/write so refresh can replace the file atomically. Keep the cache
outside the checkout. `HACKERSPACE_BUDGET_MODEL` defaults to `gpt-6-luna`.
The agent sends structured budget operations to the backend, which enforces permissions and
accounting rules. The Docker image includes `pdftoppm` for PDF receipts.

For Compose, set `HACKERSPACE_CODEX_CREDENTIAL_DIR` to the external directory
containing `codex.json` and use `docker compose -f compose.yaml -f compose.budget.yaml`.
The override supplies the cache path inside the container.
In private chat the bot explains how it processes payment messages and attachments.
Participants can activate that
workflow with `/budget_accept`. After acceptance, the bot keeps the latest 30
dialogue messages per private chat in SQLite and sends the preceding window
with each new request. Consecutive entries from the same speaker are grouped in
model context. Attachment contents are passed for the current request only.
The accountant and administrator need to start
a private chat with the bot to receive payment cards and alerts. The accountant
gets the original message with a plan card when the bot can copy it. Use «Да»
to confirm the amount and date shown on the card and agree the full allocation
when present. Use «Нет» to mark nonreceipt. Reply to the card in text when the
amount, date or allocation needs clarification.

Keep `HACKERSPACE_BUDGET_DB` on durable storage. Compose mounts a named volume
at `/var/lib/hackerspace` for the path shown in `.env.example`.

To publish a factual snapshot, create a dedicated projection tab in a test
spreadsheet. The exporter replaces the values in columns A through I on that
tab. Use a tab reserved for generated rows. Keep the catalog outside the repo.
It is a JSON object with `counterparties` keyed by payment case ID and
`period_labels` keyed by first-of-month ISO dates. Each value is the display
label agreed with the accountant. Run with a Sheets OAuth access token in
`GOOGLE_SHEETS_ACCESS_TOKEN` and numeric tab ID as the last argument.

```sh
python -m hackerspace_backend.infrastructure.budget_export \
  /var/lib/hackerspace/budget.sqlite /run/budget-catalog.json SPREADSHEET_ID TAB_ID
```

This exports the current incoming journal and linked refund reversals. Keep
historical and manual rows on separate tabs.

The accountant receives separate receipt, allocation and journal statuses.
Use `/budget_case` to list recent claims or `/budget_case PAYMENT_ID` to check
an exact payment and reply with a decision or clarification. For a confirmed,
allocated payment, the exact lookup checks whether its factual markers are in
the journal. An immediate receipt confirmation does not wait for Sheets.

For automatic sync, run one exporter per projection tab and add
`--watch 30 --access-token-file /run/secrets/sheets-access-token`. The token
file should be refreshed by the credential process. The exporter polls the
same SQLite database, retries failed writes, and records successful snapshots
in SQLite. Restarting the exporter resumes from that checkpoint. Run without
`--watch` to explicitly republish the current snapshot.

For an existing journal with manual rows, add `--append-journal` and set the
numeric tab ID to the ID of «Движения ДС». This mode inserts new rows before the unique «Текущий баланс» row and uses
notes in column H to identify rows it owns. It only changes the status of its
planned rows to «Факт» or «Не подтверждено». Correct historical factual rows
manually. Run a single exporter for the tab.

To run the append exporter with a Google service account, set
`HACKERSPACE_BUDGET_EXPORT_SHEET_ID`, `HACKERSPACE_BUDGET_JOURNAL_TAB_ID`,
`HACKERSPACE_GOOGLE_SERVICE_ACCOUNT_FILE` and `HACKERSPACE_BUDGET_CATALOG`
in the ignored local `.env` file. Use absolute paths for the two files. The
service account needs edit access to the spreadsheet. Start the exporter from
the same Compose project and volume as the bot.

```sh
docker compose -f compose.yaml -f compose.budget.yaml -f compose.sheets.yaml up -d --build
```

The exporter checks for changes every ten seconds, retries failed writes, and
refreshes its own access token. Check `docker compose -f compose.yaml -f
compose.sheets.yaml logs budget-exporter` for sync results.


### Local budget CLI

Install both Python packages and Poppler as for the bot. The installed
`hackerspace-budget` command (or
`python -m hackerspace_agent.infrastructure.budget_cli`) uses the same receipt
reader, model loop and backend as Telegram. Supply a separate SQLite path for
the test. This CLI sends the supplied message and receipt to Codex. Its output
includes the case ID, tool outcomes and the payment's confirmed and planned
amounts. It does not call Telegram or publish journal rows.

```sh
hackerspace-budget --db /tmp/budget-cli.sqlite --role resident --actor-id 601 \
  --recipient EXPECTED_RECIPIENT --receipt /path/to/test-receipt.pdf
hackerspace-budget --db /tmp/budget-cli.sqlite --role resident --actor-id 601 \
  --recipient EXPECTED_RECIPIENT --case PAYMENT_ID 'Взнос за декабрь'
hackerspace-budget --db /tmp/budget-cli.sqlite --role accountant \
  --recipient EXPECTED_RECIPIENT --case PAYMENT_ID 'Перевод получен 2 декабря 2026'
```

The default privileged test IDs are 202 (accountant), 203 (administrator) and
204 (events lead). Override them with `--accountant-id`, `--admin-id` and
`--events-id`. Use the same mapping across turns. Without `--role`, the CLI
looks up privileges using `--actor-id` and treats other actors as guests.

### Journal screen

The `compose.sheets.yaml` override also configures the bot to read the same
journal with a read-only Sheets OAuth scope. For a standalone bot, set
`HACKERSPACE_BUDGET_SHEET_ID` and either `HACKERSPACE_SHEETS_SERVICE_ACCOUNT_FILE`
or `HACKERSPACE_SHEETS_ACCESS_TOKEN_FILE`. The bot
and journal exporter should use the same SQLite database so completed writes
invalidate the reader's ten-minute cache across processes. Changes made
outside the exporter become visible on the next refresh. The journal screen
is available to residents, the accountant and the bot administrator.


### Questions in the resident chat

Tag the bot in the configured resident chat to ask about Black Ice or the
shared budget journal. Members can ask for balances, transactions by calendar
month, and contribution counts and names from the journal. The group agent
has read-only tools. Reply to one of the bot's answers to continue the
discussion without another mention. The bot stores its conversation tree for
the resident chat in SQLite and passes the ancestor path back to the original
mention, excluding sibling replies and private chat history. For an older
answer without a stored path, start a new thread by mentioning the bot.
To submit a receipt or report a contribution, the sender uses the bot's
private chat. Group model answers use the same `/budget_accept` opt-in.

### Budget reports and charts

Set `HACKERSPACE_BUDGET_ANALYTICS_ENABLED=1` for reports in private chat and the
resident group. Ask for income, expenses, net change or transaction count by
transaction date or target month. Bar charts can compare income and expenses
side by side, or show a single measure. Grouping by month, purpose or expense
article supports up to 370 groups per chart. Dense charts label a subset of marks. The report and chart use the same
cached journal snapshot. Use the balance command for the current cash balance.

### Contribution announcements

Set `HACKERSPACE_CONTRIBUTION_POSTS_ENABLED=1` to thank the original sender in the
configured resident group. The bot waits until the confirmed payment has been
exported as fact. It tags the sender, reports the full confirmed payment including any donation, and reads
the current balance from the same journal response. Donations alone do not create
a group post.

### Budget bot logs

Set `HACKERSPACE_FUNDRAISING_ENABLED=1` to enable scheduled rent appeals and the
month-end budget report in the configured residents' chat. The administrator and
accountant can trigger an appeal with `/fundraise`. The schedule uses Asia/Almaty.
Ordinary group context requires Telegram to deliver ordinary messages to the bot.

Use `docker compose logs --timestamps bot` and search for the reference in the
administrator notification, for example `source=telegram:123:19`. At
`HACKERSPACE_LOG_LEVEL=INFO`, logs show Telegram handling, receipt extraction,
model steps, backend tool outcomes, reply and notification delivery. A
`turn.inability` event distinguishes `model_declined`, `unknown_tool`,
`backend_outcome`, `model_unavailable`, `permission_denied` and `step_limit`.
Callback events include the linked payment ID when available. Codex failures
show the HTTP status, stream event type or a safe exception type and location.
Follow `journal.report_start`, `journal.report_ready` and
`telegram.report_photo_delivered` for an analytics request. Report, render and
photo delivery errors have distinct events under the same message reference.

Trace entries contain Telegram message references and internal payment IDs.
Keep access to the logs limited to operators. Entries omit message and receipt
contents, tool arguments, provider response bodies and exception messages.
Compose rotates the bot logs at 10 MB and keeps up to five files per container.
Recreating the container starts a new log history.

### Event staging

Use the [event pilot runbook](docs/workflows/event-pilot.md) for isolated configuration, staging
checks, activation and recovery. Event publication defaults to disabled. The
[event execution plan](docs/plans/event-lifecycle-execplan.md) tracks the rollout gates.
