# ADR 0008: Agent and backend projects in one trusted runtime

Status: proposed until implemented and verified.

Separate the agent and backend into independently packaged projects. The agent owns Telegram,
model calls and conversation state. The backend owns event validation, authorization and a Google
Sheets adapter. They are composed in one trusted process initially; no network identity delegation
or multi-host writer is supported. [ADR 0009](0009-agent-runtime-and-explicit-tool-exposure.md) now governs the implemented budget runtime and tool exposure.

The full proposed behavior, data boundaries, durable operation journal, recovery rules and
acceptance are in [the target design](../../../docs/plans/monorepo-target-design.md) and
[implementation plan](../../../docs/plans/monorepo-implementation-plan.md). These describe the
intended change, not existing behavior. Creation of a record does not authorize publication.
