# Contribution norms

These norms describe the expected shape and content of a change, independent of what the change
implements. They apply to any contributor — a human developer or a coding agent.

## Small changes

Prefer the smallest coherent change that satisfies a specification's acceptance criteria over a
larger change that also refactors unrelated code.

## Readable to hackerspace residents and contributors

Code and changes should be understandable to hackerspace residents and other contributors who may
not be deeply familiar with every implementation detail.

## No secrets or personal data

Secrets — tokens, credentials, API keys — must never be committed to the repository. Personal or
otherwise sensitive operational data must not enter the repository either. Configuration that
carries such values belongs in the operator's environment, never in tracked files.

## Specifications track observable behaviour

A change to observable product behaviour requires a corresponding change to the relevant
specification in [`specs/`](../../specs/README.md). See
[ADR 0003](../../specs/architecture/adr/0003-spec-driven-development.md) for why specifications
lead implementation in this repository, and
[`docs/workflows/implement-feature.md`](../workflows/implement-feature.md) for the procedure.

## Tool exposure

A specification states whether a new or changed use case is exposed to the agent. For exposed
operations, describe when to call the tool, arguments, results, side effects and retry semantics
([ADR 0009](../../specs/architecture/adr/0009-agent-runtime-and-explicit-tool-exposure.md)). Presentation
wording stays in transports; result semantics stay in the application layer.

## One process, written down

Development must stay equally accessible to humans and to coding agents. The test is simple: if a
step of the work depends on something a contributor would have to ask a person about, that
something belongs in the repository — in a specification, an ADR, a workflow, or this directory.
`AGENTS.md` and `CLAUDE.md` are navigation adapters only; they never hold rules that are absent
from the canonical documents.

## Language

Specifications, architecture documents, code, tests, and development documentation are written in
English. Issue templates and the bot's replies to residents use the residents' language (currently
Russian). Triage translates between the two ([`specs/README.md`](../../specs/README.md#language)).

## Review and accountability

Every Pull Request is reviewed by a human maintainer before it is merged, regardless of whether a
human, a human using an AI tool, or an autonomous coding agent authored it. The reviewer is
accountable for the merged change; the author — human or agent — is accountable for the accuracy
of the completion report in the Pull Request description. A Pull Request authored wholly or
mostly by a coding agent says so in its description. Coding agents do not merge, do not push to
`master`, and do not run deployment; those actions are reserved for maintainers (see
[`issue-lifecycle.md`](issue-lifecycle.md)).
