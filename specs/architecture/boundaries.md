# Dependency boundaries

Production imports must follow these rules:

- `src.domain` imports only the standard library and never another `src` package.
- `src.application` may import `src.domain`, but not adapters or infrastructure.
- `src.adapters` may import domain and application, but not infrastructure.
- `src.infrastructure` may import all layers and is the composition root.
- Vendor SDKs are confined to adapters/infrastructure and hidden behind application ports.

The automated architecture test scans Python imports and rejects inward-layer violations.

Telegram messages, GitHub commits, calendar records, Instagram media, HTTP requests, database
records, and AI-provider responses are adapter concerns, never domain entities. A transport adapter
authenticates the external message and emits a provider-neutral external identity claim. An
application-owned resolver maps that claim to a resident identity, and application policy decides
whether that resident may perform the use case. An adapter may supply configured permission facts
through a narrow application-owned port, but it never makes the operation-specific authorization
decision. Commands that create domain objects carry only the authorized resident identity and
provider-neutral provenance.

The hosted agent binds tool calls to the authenticated Telegram actor and chat context.
It validates tool arguments before invoking backend operations. Operation-specific authorization
remains in the backend. Provider SDK types and prompts stay in the agent. See
[ADR 0009](adr/0009-agent-runtime-and-explicit-tool-exposure.md) for tool selection and scheduled jobs.

Telegram SDK imports, update filtering, sender extraction, message replies, polling/webhook
lifecycle, and Telegram API failures stay in adapters or infrastructure. The event-ingestion adapter constructs
`ConversationalInput` and presents `ConversationalIngestionResult`. The budget adapter binds the
Telegram actor and conversation context before dispatching to the agent or a direct handler.
