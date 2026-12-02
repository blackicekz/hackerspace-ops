# Software development lifecycle

Adapted from Chipmoney2's coding harness SDLC. This is the contributor workflow. The
Hackerspace Ops specifications, architecture decisions and contribution rules govern the product
and repository. Earlier implementation plans explain prior decisions. Where a new instruction
changes product scope, identify the superseded plan before working on the affected slice.

## Choose the next slice

Inspect the actual worktree, specs, tests, open questions and current checkpoint. Deliver one
connected user outcome at a time. Prioritize the happy path, then the remaining core paths, then
corner cases. Record observed defects and missing behavior in the plan or backlog, and review
concerns once in the risk register. Resolve current blockers and continue independent work.

Keep mechanisms only when a current requirement or an actual consumer justifies them.
Preserve approved behavior when simplifying. Do not copy infrastructure from another project
without a demonstrated need. Business decisions live with the product requirements. Architecture,
tests and execution notes must not silently change them.

## Features and refactoring

1. **Proof of concept.** Name the question, actual consumer, concrete input and expected observable
   outcome. Identify any substituted boundary. Use the cheapest experiment that answers that
   question. A controlled model response proves the downstream behavior only.
2. **System design and contracts.** Identify owners, boundaries, observable outcomes and neighboring
   contracts. Use the evidence from the experiment to choose the design. Specify which information
   crosses each boundary and who decides its meaning.
3. **Implementation plan.** Write the ordered changes, dependencies, acceptance tests, evidence
   gates and rollout or migration constraints. Name an owner and a continuation checkpoint.
4. **Red team.** Review the happy path and its contracts before stable implementation. Record
   concrete findings and affected scenarios, fix blockers, defer unrelated risks with reasons.
   Review conclusions complement runtime evidence.
5. **Stable implementation.** Implement and verify the selected path. Free text interpretation
   belongs to the model through structured output. Code may decode explicit wire formats and
   validate typed inputs. The backend owns business rules, calculations and authoritative effects.

## Repairs

Describe the failing observable outcome and a testable hypothesis. Challenge the hypothesis before
a broad change. Locate the first failed boundary with a minimal reliable reproducer, fix the cause
at its owner and rerun the original scenario. If a repair needs a new cross-owner contract, return
to the feature route for that contract. Preserve scenario fixtures and oracles.

## Verification and handoff

Record the exact entry point, inputs, selected configuration, expected outcome and actual evidence
in the plan. Test deterministic backend effects through production composition with fake external
boundaries where appropriate. Use transcript evaluations to measure the live model's
interpretation separately. Report unrun checks as NOT RUN and describe the evidence limits.
Use the canonical Docker check and verify acceptance at the relevant revision. Remove unused
prototype code and artifacts, inspect the final diff, and rerun checks made stale by changes.

Keep checkpoints in the existing plan, including last verified result, outstanding work and next
step. Continue within the authorized scope. Follow the Issue and PR workflow for publication and
maintainer review. Deployment and operations against live accounts require separate authority.
