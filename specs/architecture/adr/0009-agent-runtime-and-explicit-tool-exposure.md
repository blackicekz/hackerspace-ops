# ADR 0009: The bot hosts an agent with an explicit tool surface

Status: accepted

Supersedes [ADR 0007](0007-use-cases-as-tool-surface.md).

## Context

The budget workflow shipped in PR #9 with a Telegram-hosted agent. In this workflow the bot
handles a conversation, interprets receipts, asks for missing information and presents results
from backend operations. Some resident-facing workflows depend on the agent. Explicit commands,
accountant buttons, the local CLI and the journal exporter have their own entry points.

## Decision

The bot can host a model-driven conversation loop. The agent owns conversation context, prompts,
model integration, selection of tools and presentation of results. The backend owns domain rules,
payment state, operation-specific authorization and financial calculations. It accesses persistence
and Google Sheets through adapters. Model output crosses the backend boundary as validated
operation arguments. Backend results, including computed amounts, are the source for the agent's
reply.

A tool is an explicit agent-facing adapter contract for an operation or read workflow. A feature
specification states how each changed use case is exposed. For exposed tools it documents the
arguments, applicable contexts, results, side effects and retry semantics. The application
contract should describe the operation independently of its Telegram or model presentation.
Resident-facing access can be conversational, command-based or button-based according to the
feature. A backend operation need not have both a dedicated human command and an agent tool.

## Runtime and authority

The budget runtime composes the agent and backend Python packages in-process. The private and
resident-group tool lists are explicitly wired in the agent, with a read-only tool list in the
group. The Telegram transport binds the sender, chat and relevant case context before tool calls.
The model supplies operation arguments within that bound context. The backend checks the actor's
authority for business operations. The model has no independent permission to confirm payments,
edit the journal or publish to Telegram. This preserves the separation in
[ADR 0004](0004-transport-authentication-and-application-authorization.md) without introducing a
separate assistant-session authentication or network delegation protocol.

Scheduled fundraising and month-end reports run as configured jobs. A job decides eligibility,
reads the journal and controls delivery to the configured chat. The model may supply text.
Manually triggered fundraising checks the configured administrator or accountant. The journal
exporter is a separately runnable backend worker.

The current provider is Codex OAuth behind an agent adapter. Telegram and provider SDK details
remain outside the domain. The packaging direction and broader event work are described in
[ADR 0008](0008-agent-backend-monorepo.md). The implemented budget interface is documented in
[the budget specification](../../features/space-budget/BACKEND-API.md).

## Rationale

A conversation can span several messages and mix receipt interpretation, clarifications and
several backend operations. Hosting that conversation in the bot lets the runtime select tools by
context and preserve continuity. Explicit tool lists make the exposed operations visible at the
integration point. Keeping financial rules and authorization in code lets tests exercise them
through either a scripted model or a direct application call.
