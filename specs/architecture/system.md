# System architecture

## Context

Hackerspace Ops supports space-budget operations and an initial event-creation slice. The
Telegram runtime hosts a conversational budget agent. Commands, callbacks and configured jobs
also have explicit entry points. See [ADR 0009](adr/0009-agent-runtime-and-explicit-tool-exposure.md).

```text
Telegram resident message --> agent loop --> bound tool adapter --> backend operation
Telegram command or button --> handler --------------------------> backend operation
Configured job -------------> read data / compose text / deliver
```

The domain contains stable community concepts. Application use cases coordinate domain objects via
ports. Input and output adapters translate protocols and vendor APIs. Infrastructure is the
composition root and owns configuration. Transport adapters authenticate external messages and
translate transport identities into provider-neutral identity claims. Application use cases own
operation-specific authorization decisions so the same policy applies to every transport. When a
decision needs configured facts, an application-owned port supplies only those facts; its adapter
does not own or interpret authorization policy.

## Ports and adapters

Input adapters translate authenticated external input into provider-neutral application commands.
Output ports are narrow interfaces owned by the application layer; adapters implement persistence
or platform behavior. The first slice has repository and identifier-generator ports plus an
in-memory output adapter and a normalized-message input adapter.

Conversational input is not itself an event-creation command. The conversational-ingestion use case
resolves an external identity to a resident, authorizes that resident, and uses an extraction port
to classify or structure the message. Only a complete, unambiguous proposal reaches the existing
event-creation use case. Identity mappings, permission facts, and extraction implementations are
replaceable adapters behind application-owned ports. The authorization policy itself remains in the
application layer.

The first concrete input transport is designed as a Telegram adapter. Infrastructure composes the
Telegram SDK, configuration-backed identity and permission-fact adapters, an explicitly configured
extractor, the application policies and use cases, and persistence adapters. Transport handlers
receive the fully composed `IngestConversationalEventProposal`; they do not construct authorization
policy or interpret permission configuration.

Planned integrations are separate boundaries: website repository publishing, Telegram channel
publishing, calendar synchronization, completed-event content publishing, and Instagram media
publishing. A feature adds its port only when its use case is
specified; there is no shared vendor integration service.

## Extension mechanism

Add a use case and the smallest ports it needs in the application layer. Add protocol translation
or vendor implementations as adapters, then wire them with configuration in infrastructure. New
event sources use the same commands and domain model rather than introducing transport objects into
the core.

Features choose their tool exposure explicitly. The agent declares schemas and binds approved
tools to backend operations in its composition root. Domain and application code remain independent
of prompts and model-provider protocols. A scoped extraction port remains an option for a feature
that needs language extraction inside an application workflow.

Changing Telegram update delivery from polling to webhook affects the transport wiring. The event
ingestion path continues to emit `ConversationalInput`. Backend operation contracts remain
independent of Telegram update delivery.

## Major decisions

Clean Architecture, specification-driven delivery, the Docker-owned toolchain, the separation of
transport authentication from application authorization, the initial Telegram runtime choice, the
self-hosted CD deployment, and the hosted agent and explicit tool surface are recorded in `adr/`.
