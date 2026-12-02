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
belongs to the backend. Profiles, preferences, speaking style and agent-owned persistent
memory are outside this version. Role IDs and designated resident chat ID are deployment
configuration. Residency comes from current Telegram membership in that chat. The backend
enforces eligibility and owns all financial and role-specific decisions.

The event representative role does not enable announcement publication in this release.
