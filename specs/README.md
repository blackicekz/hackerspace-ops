# Specifications

Specifications are executable design inputs, not retrospective documentation. For each change,
write observable acceptance criteria first, encode them in `tests/acceptance`, and only then change
implementation. Architecture decisions with long-lived consequences belong in
`architecture/adr/`.

Every feature specification should state its purpose, terminology, inputs, behavior, invariants,
concrete acceptance criteria, relevant failures, and — for any feature that adds or changes a use
case — whether it is exposed to the agent. For exposed tools, state the name, when to invoke it,
the arguments, side effects, retry semantics and result variants. Tests
should cite or clearly correspond to the acceptance criteria. A behavior change is incomplete
until its specification and tests agree.

Feature work normally starts from a GitHub Issue; the mapping from an Issue to a specification is
in [`docs/workflows/triage-issue.md`](../docs/workflows/triage-issue.md).

## Language

Specifications, architecture documents, code, tests, and development documentation are written in
English. Issue templates and the bot's replies to residents are in the residents' language
(currently Russian). Triage translates an Issue's wording into the specification's English terms
and keeps the Issue as the record of the original request.

## Glossary

Terms below are used with exactly these meanings across `specs/`, `docs/`, and code.

- **Resident**: a member of the hackerspace community, identified inside the bot by a
  `ResidentIdentity`. Residents are the bot's users and the actors recorded on domain objects.
- **Operator**: the person who runs the deployment and manages its configuration and secrets.
- **Bot** (Hackerspace Ops): this system — deterministic capabilities implemented as application
  use cases, reachable through transports.
- **Capability / use case**: one operation the bot performs, defined by a typed command and a
  typed result in the application layer. Features choose which operations to expose to the agent.
- **Tool**: a capability as seen by a caller through a transport: a name, a description, a command
  schema, and result variants. The runtime wires tools for each supported context.
- **Transport**: an adapter that authenticates external input, translates it into provider-neutral
  application values, invokes a use case, and presents its result. Telegram commands and the
  assistant tool interface are both transports.
- **Assistant** (AI assistant): the model-driven conversation loop hosted by the bot. It calls
  exposed backend operations through bound tool adapters and presents their results
  ([ADR 0009](architecture/adr/0009-agent-runtime-and-explicit-tool-exposure.md)).
- **Contributor**: a human developer or a coding agent making a change to this repository.
