# Agent screens for the space budget

These screens define what the agent needs to see to handle one request. The production
agent reads the screens through the backend API. The backend determines which information
and operations apply to the current actor and request.

| Screen | Contents | Behavior |
|---|---|---|
| Current request | Current Telegram message or attachment result, trusted actor reference, operative roles, resident membership, and relevant source reference | Interpret the request and use the available backend operations. Ask for missing business facts when the request is otherwise supported |
| Current payment | Backend case reference, relevant reported and confirmed amounts, receipt status, open question, permitted actions, and pertinent target periods or allocation rows | Resume only the case tied to this exchange. Present the backend's result, including whether a payment is expected, confirmed or not received |
| Unable to fulfill | Backend or runtime reason and a concise case or message reference | Tell the requester the limitation and send an admin notification through the configured path. A normal clarification for a supported action stays in the conversation |

The agent handles each turn with fresh context. Case state needed to resume a payment
belongs to the backend. User profiles, per-user preferences and agent-owned persistent
memory are outside this version. Role IDs and designated resident chat ID are deployment
configuration. Residency comes from current Telegram membership in that chat. The backend
enforces eligibility and owns all financial and role-specific decisions.

The event representative role does not enable announcement publication in this release.

## Journal

The agent can read the current balance and recent transactions from «Движения ДС».
The backend reads the sheet and caches its snapshot for ten minutes. A successful
journal write invalidates the cache through the shared SQLite database. The
default is 20 transactions ordered by operation date. The user can request 1–200
transactions or all transactions in the last 30 calendar days in Asia/Almaty.
The balance comes from «Текущий баланс» and covers the whole journal.

## Resources

The static Black Ice directory lists the budget spreadsheet, Telegram channel,
street address and the directions post. It also tells users that current events
are not yet available in the bot and will be added soon. The directory is
available via `/resources` and the agent's `show_resources` tool.

## Persona

Dialogue model instructions start with the shared Black Ice house-spirit persona,
followed by the static resources screen and the operational instructions. Receipt
extraction uses its own instructions. The house spirit normally replies in one
or two short sentences and uses occasional jokes grounded in the conversation.

In both private chat and the resident group, the house spirit briefly directs
general questions unrelated to Black Ice to ChatGPT or Claude. This is an
ordinary reply without a tool call or an administrator notification.
