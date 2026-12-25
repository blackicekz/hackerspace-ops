# ADR 0006: CD deployment via the existing self-hosted runner and Docker Compose

Status: accepted

Deploy the bot and budget exporter with Compose on the target host through the `deploy` workflow
and its self-hosted GitHub Actions runner.
For this bootstrap stage (see `specs/features/bot-bootstrap/`) the workflow trigger is manual
(`workflow_dispatch`) rather than automatic on push to `master`, so the first pipeline runs can be
verified deliberately before any automatic deployment is wired up.

The `check` workflow
(GitHub-hosted runner) and `deploy` workflow (self-hosted runner) stay separate: `check` verifies
every push and pull request, while `deploy`, in this stage, is invoked independently once a change
is ready to reach the target host.

The deployed working copy lives at a fixed path, `/opt/hackerspace-ops`, rather than in the
runner's own workspace (`_work/`). The runner workspace belongs to the CI agent: its location
depends on the runner's installation and the repository name, and `actions/checkout` cannot place
code outside it. A fixed directory gives operators and developers a stable place to read the
deployed code, run `docker compose logs`, and inspect the service, independent of the runner. The
`deploy` workflow therefore does not use `actions/checkout`; it clones the repository into
`/opt/hackerspace-ops` on its first run and afterwards fetches and force-checks-out the dispatched
commit (`$GITHUB_SHA`) there, removing untracked files but keeping git-ignored ones. The operator
creates `/opt/hackerspace-ops` once, empty and writable by the runner's user; the runner cannot
create directories under `/opt` itself. The directory is a deployment target, not a development
working copy: each deploy discards uncommitted edits made there.

GitHub Actions supplies `TELEGRAM_BOT_TOKEN` and `GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON` to the
credential installation step. The workflow combines the Telegram token with operator settings from
`/opt/github-actions-runner/secrets/hackerspace-ops.env` and writes the Compose `.env` with mode
`0600`. It writes the Sheets JSON with mode `0600` to the existing private
`/opt/github-actions-runner/secrets/hackerspace-budget` directory. The optional `EXPENSE_RECORDER_ID` Actions secret overrides
`HACKERSPACE_EXPENSE_RECORDER_ID` for the deployment without changing the primary accountant.
If the secret is absent, the operator's environment file remains authoritative for this setting.
Run `deploy` after updating an Actions secret so both containers pick up the new settings.

The operator provisions the budget catalog, the writable Codex OAuth cache directory, and the
existing SQLite volume before the first deployment. The bot replaces its OAuth cache when it
refreshes the token, so the cache lives on the host across deploys. The workflow checks the
required files and existing journal before recreating both services.

This makes the target host, its self-hosted runner, and Docker Compose (already the toolchain per
[ADR 0002](0002-docker-toolchain.md)) the concrete deployment mechanism referenced as deferred in
[system.md](../system.md#major-decisions). A later change may switch `deploy` to trigger
automatically after `check` succeeds on `master`; that is a workflow-trigger change, not a change to
the deployment mechanism itself.
