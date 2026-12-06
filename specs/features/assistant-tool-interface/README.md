# Assistant tool interface

The budget runtime exposes tools through private-chat and resident-group adapters under
[ADR 0009](../../architecture/adr/0009-agent-runtime-and-explicit-tool-exposure.md). They bind calls to the Telegram actor.
See [the budget backend contract](../space-budget/BACKEND-API.md) for supported operations.
Agent-driven event creation remains a proposal in the
[target design](../../../docs/plans/monorepo-target-design.md) and
[implementation plan](../../../docs/plans/monorepo-implementation-plan.md).

The user authorized runtime storage of Telegram identifiers and message text needed for
conversation and recovery. Real personal data and credentials must not be committed. Runtime
provider calls and external spreadsheet changes require separately configured credentials and
resources; implementing this feature is not authorization to operate them.
