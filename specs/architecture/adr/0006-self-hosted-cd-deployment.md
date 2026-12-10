# ADR 0006: CD deployment via the existing self-hosted runner and Docker Compose

Status: accepted

Deploy the bot to the target host by running `docker compose build bot` and `docker compose up -d
bot` on the self-hosted GitHub Actions runner already registered there, from a `deploy` workflow.
For this bootstrap stage (see `specs/features/bot-bootstrap/`) the workflow trigger is manual
(`workflow_dispatch`) rather than automatic on push to `master`, so the first pipeline runs can be
verified deliberately before any automatic deployment is wired up.

Secrets (`TELEGRAM_BOT_TOKEN`) and the test chat ID stay in an operator-managed `.env` file on the
host, read by Compose via `env_file`; the workflow never generates, edits, or prints this file's
contents, matching the repository's no-secrets-in-git norm
([contribution-norms.md](../../../docs/development/contribution-norms.md)). The `check` workflow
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

The operator-managed `.env` lives at a fixed path outside the deployed working copy —
`/opt/github-actions-runner/secrets/hackerspace-ops.env` on the target host — so the secret is kept
apart from code that developers may read. The `deploy` workflow copies that file into
`/opt/hackerspace-ops/.env` with owner-only permissions (`install -m 600`) after syncing the code
and before building the image; this is a copy of existing operator content, not workflow-authored
configuration.

This makes the target host, its self-hosted runner, and Docker Compose (already the toolchain per
[ADR 0002](0002-docker-toolchain.md)) the concrete deployment mechanism referenced as deferred in
[system.md](../system.md#major-decisions). A later change may switch `deploy` to trigger
automatically after `check` succeeds on `master`; that is a workflow-trigger change, not a change to
the deployment mechanism itself.
