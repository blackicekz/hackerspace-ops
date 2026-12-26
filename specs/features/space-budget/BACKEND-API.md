# Backend boundary for the first budget slice

The [data model](DATA-MODEL.md) governs business behavior. This contract identifies
the minimum operations for B12/A09 and the places where subsequent scenarios extend it.

## Actor and case

Trusted ingress supplies a Telegram user ID, chat ID and source message reference.
Telegram membership evidence comes from the configured resident chat. A successful
lookup classifies active members as residents and everyone else as nonresidents.
An unavailable membership lookup cannot grant resident capabilities. Explicit role IDs
are configured independently and the backend derives their roles from the trusted ID.

The model proposes only business parameters. It cannot choose the effective actor,
administrator destination, or the target case binding. The agent keeps temporary
turn context. The backend resolves continuation from trusted source references or
returns the permitted candidates for an explicit clarification.

| Operation | Input | Observable backend result |
|---|---|---|
| Read context | Trusted turn reference | Actor capabilities, relevant tariffs, the referenced case or bounded candidates and unresolved facts |
| Record assertion | Structured receipt facts, statement and selected case, if any | A new or existing claimed payment with its recorded amount. Cash unchanged |
| Record allocation | Case and proposed rows with purpose, amount, credited resident if required and target month | Candidate or agreed allocation according to the case, or specific missing facts. The full set validates against the applicable amount. Until confirmation results remain planned |
| Record receipt decision | Selected receipt, confirmation or nonreceipt, and actual amount/date when confirmed | Decision recorded only for the configured accountant. Changes cash once under the lifecycle. The period report uses only the full agreed set on the confirmed amount |
| Report inability | Turn or case reference and reason such as unsupported request, forbidden operation or failed execution | Notification to the configured administrator via the transport boundary. An ordinary clarification or wait for the accountant is a normal supported outcome |

The implementation adds the approved refund and status views in the next slices.
A financial refusal cannot be translated into a successful result by the agent.
Synthetic integration tests observe the notification destination and actual recorded
effect. They do not send messages to the operator or operate on a live spreadsheet.

For B12, the resident's answer records a provisional contribution and donation on the
case. The backend uses the payment month for donations. The accountant agrees the full allocation and
confirms receipt through separate typed operations. These may occur in one turn.
An accountant turn can target a case by replying to its backend-bound card. When
there is no binding, the backend supplies candidates and resolves the actor's explicit
selection; an amount alone must not silently bind a case.

The resident can propose a split and select the contribution month. The backend
sets the donation month from the payment date. The accountant agrees the allocation. Only the accountant can record the receipt decision.
For a terminal inability the backend owns a single notification request for the
turn. The Telegram adapter delivers it to the configured administrator. Tests
exercise a resident attempting to confirm a claimed receipt. The backend refuses,
leaves the payment and cash unchanged, and produces one administrator notification
with the original source or case reference and the reason. Normal clarification
and waiting for the accountant produce no notification.

## Batch receipt confirmation

The accountant can confirm multiple receipts in one message. The agent resolves
the intended set against pending cases. An unqualified “всё подтверждаю” refers
to the pending set read for that request. When several sets match the description,
the agent asks which payments are intended.

The backend accepts concrete payment IDs, applies the accountant's decision
per payment, and reports each result. It uses the recorded amount and date for
items confirmed as reported. Confirmation affects cash once per receipt.
Allocation agreement remains a separate operation.

### Receipt progress in Telegram

The accountant's button or successful conversational receipt action reports receipt,
allocation and journal visibility separately from saved state. A confirmed receipt
without a complete agreed allocation says what still needs to be done, and does not
imply the journal contains a factual row. The submitter's private confirmation uses
those same facts and is sent at most once through the existing notice path. Neither
reply uses model-generated wording to assert a financial result.

The immediate reply does not wait for Sheets. In `/budget_case PAYMENT_ID`, after
checking the accountant's access, the bot can verify factual journal markers for
all agreed rows of a confirmed payment. It reports found, not yet found, or could
not verify. A failed or unconfigured read does not change the receipt or show the
payment as published. This verifies the bot's row markers, not manual spreadsheet
edits. Selecting or rechecking a case does not confirm it or send a new notice.

## Ordinary expenses

The primary accountant and the configured expense recorder can record a completed
expense with its payment date, amount, article and category. Supplies, purchases
and one-off payments also need a short explanation. A target month is optional:
the backend defaults it to the payment month and preserves an explicit month.
The expense is immediately factual in the backend. The journal exporter publishes
it as «Расход / Факт» on its next successful cycle. The cash movement has a
negative sign. Replaying the same source with the same normalized details returns
the original record; different details for that source are rejected without changes.

## Model tool inventory

| Tool | Runtime boundary and effect |
|---|---|
| `show_resources` | Returns the static Black Ice directory. |
| `read_journal` | Reads the Google Sheets balance and recent rows for residents, the accountant or the admin. |
| `record_claim` | Records a provisional receipt, using attached facts when present. Can link the onward transfer from an intermediary. |
| `record_cash_claim` | Records actual cash handed to the accountant as a resident's claim. |
| `record_intermediary_transfer` | Creates or reuses a route for a resident's transfer to an intermediary, without recording funds received by Black Ice. If the current receipt identifies a configured space recipient, or its trusted message source, attachment fingerprint or explicitly bound payment identifies a direct bank receipt, the backend refuses the route. Recognising a configured recipient records the source and any trusted fingerprint as routing evidence even before a receipt case is saved. A retry without the file, or from a new source with the same file bytes, still cannot create or reuse a route. This records no receipt or money. `record_claim` and `record_known_receipt` likewise retain the trusted file's direct-routing fact before payment-specific checks, including when the sender has no right to link an onward route. Before the agent chooses a tool or validates arguments, the bridge forwards the trusted recipient, any available fingerprint, and the trusted payment context. A fingerprint already known to identify a direct bank receipt (or a bound bank payment) marks the current source as direct even if the recipient is not parsed and no tool is called. Direct calls to `record_intermediary` retain these facts before intermediary argument validation as well; an invalid input cannot make the same source eligible on a later retry. A recognised recipient alone is sufficient to remember the trusted source: a replay from that same source without attachment remains direct. Without a fingerprint, that observation does not classify a different source. A malformed date, incomplete bank evidence or a reply without a tool call does not discard these routing facts. Telegram's fallback to the resident's only pending claim is a context hint rather than an explicit binding. It cannot classify an unrelated message as direct and is not stored as a message-to-payment binding unless the turn successfully selects or updates that case. This applies to both the incoming message and outgoing text, chart and chart-fallback replies. The observation alone does not retire a route, attach the file to a payment, grant permission or change a receipt decision. The tool returns `direct_space_receipt` and directs the agent to `record_claim`. No route is created, even when a new Telegram message contains the same bytes and the receipt reader cannot extract its recipient again. Once a stored bank receipt has been matched by fingerprint to a route attempt or to a provisional route that it replaces, the matched source is retained for routing only. This reconciliation also runs when the current attachment already identifies a configured space recipient; recognising the recipient does not bypass a match to the stored receipt. If the refused attempt identifies an existing same-owner unlinked route by source or by a recognised fingerprint, the backend retires it as part of the refusal. Linked routes are not erased; a foreign-owned unlinked route that matches direct evidence remains for manual review and cannot be linked as a new onward receipt. Replaying the identified source without an attachment or after a download failure still returns `direct_space_receipt`; the retained source does not bind a Telegram message to a payment or change any payment decision. If an intermediary report was recorded first, saving the submitter's verified direct bank receipt replaces unlinked provisional routes that match its trusted source or recorded attachment fingerprint in the same transaction. This also applies when the same bytes are recognised only in a later message. A replay of the original claim source with matching bank evidence can attach a newly supplied trusted fingerprint to the existing receipt without changing the payment or its decisions; the binding and provisional-route replacement are atomic. The next intermediary attempt with those bytes is refused. A fingerprint already bound to another payment cannot be reassigned. If source replay returns a stored cash claim or a bank case with different evidence, it does not bind the new file to that case, change its method or decisions, or delete provisional routes based on the new file. A trusted file whose recipient identifies the space is still retained as separate routing evidence; it cannot be reused for a new intermediary transfer or automatic onward link. Bank text without a file does not add a file marker. A route already linked to a receipt, a conflicting owner or an explicit onward-route reference to the provisional route requires manual reconciliation. In this case `record_claim` or `record_known_receipt` rolls back the receipt, decision and route changes but retains any verified direct recipient's routing source and compatible fingerprint. The same distinction applies when a direct file identifies the space but its bank evidence conflicts with an existing case, when the new submitter is ineligible to reuse a matched case, or when `record_known_receipt` would otherwise change its final `not_received` decision. Matching file evidence can still prevent an intermediary route without changing the nonreceipt decision, cash or case linkage. No new route can reuse that evidence and an affected unlinked route cannot be attached to a different payment while it awaits reconciliation. Earlier routes without a stored fingerprint can still be matched by source. |
| `record_allocation` | Proposes a split or records the accountant's agreement. For an explicitly self-directed contribution from the payment submitter, pass `resident_id: "self"`. The backend binds this to the authenticated submitter even when membership lookup is unavailable. This does not verify membership, grant any other capability, or bypass accountant confirmation. Do not use `self` when the beneficiary is unclear or on another person's payment. |
| `record_known_receipt` | Records the accountant's report of a received transfer. A repeated attachment can resolve the existing claim. |
| `select_payment` | Allows the accountant to bind an explicit payment ID to the current turn without changing payment status. |
| `confirm_receipt` | Records the accountant's confirmation for the bound payment. |
| `list_pending_receipts` | Lists pending cases for the accountant. |
| `confirm_receipts` | Records receipt for the selected pending cases, leaving agreement on allocation as a separate operation. |
| `mark_not_received` | Resolves a pending claim as not received at the accountant's direction. |
| `record_dnd_collection` | Accountant only. Saves one complete D&D report as factual income rows, with the master in the comment for funds held by the master. An identical replay of the same source returns the saved batch. Does not settle funds held by the master. |
| `record_expense` | Records a completed expense in the private budget workflow. See the tool contract below. |
| `record_refund` | Records an actual refund and returns its reference. |
| `set_refund_limit` | Records the accountant's limit for an identified factual contribution line. |
| `allocate_refund` | Validates and allocates an actual refund against factual contribution lines. |

The private agent context identifies the additional recorder with the `expense_recorder`
role. This grants expense recording only: it does not grant access to another user's
payment cases, confirmation of incoming payments, D&D collections or refunds. Incoming
payment cards still go to the primary accountant. Without a configured recorder,
only the primary accountant can record expenses.

#### Expense tool contract

- **Context:** private budget workflow. The agent calls the tool only for a reported
  completed expense. The backend checks the authenticated actor, not a model claim.
- **Arguments:** `amount` in whole KZT and `paid_on` as an ISO date may be omitted if
  the current KZT receipt supplies them. Pass `article` and `purpose`; use `comment`
  when required by the expense category. An explicit `target_month` is an ISO date
  on the first of a month. Actor and source are bound by the transport.
- **Results and effects:** success includes the saved expense ID, amount, payment date,
  target month and factual status. The bot confirms the write from that result and
  does not claim Sheets has already been updated. Missing or invalid details produce
  a clarification, unauthorized actors are refused, and storage failures do not
  produce a success reply. After an expense tool call, the bot uses its result for
  the write acknowledgement rather than asking the model to confirm the write.
- **Repeat:** an identical source and normalized payload return the same expense ID;
  a conflicting payload leaves the original expense unchanged.

An attached receipt supplies the bank facts directly. A text-only claim or
accountant's report requires the applicable facts in the tool arguments.
Refund tools use the factual contribution positions returned by the backend.

The stats tools are available with the journal access policy. `read_resident_count`
returns current resident chat member count excluding this bot. `read_monthly_contributions`
takes `month` as YYYY-MM and reads factual contributions from the complete journal
by target period. Users with journal access can request `include_names` in private
and in the resident chat. The `read_journal` tool also accepts `month` as YYYY-MM
to filter by transaction date. Historical free-text
names are grouped by normalized spelling, without assuming identity across aliases.

### Journal reports

With `HACKERSPACE_BUDGET_ANALYTICS_ENABLED=1`, `report_journal` is available to
the same audiences as the journal. Pass `start` and exclusive `end` as ISO
dates, and choose `paid_on` or `target_month`. Target-month boundaries must
be the first day of a month. The default status is `Факт`. Reports accept a
purpose and a grouping of `total`, `month`, `purpose`, `expense_article` or `resident`.
For `resident`, supply up to 20 explicit Telegram handles in `residents`.
This grouping matches handles case-insensitively and totals contribution rows
by the resident credited in the journal, including contribution reversals. Set `purpose=Донат` with explicit handles to total
donations for the same period separately. Named comparisons accept `Взнос`, `Донат`,
`Спонсор` and `D&D`. Use `purposes` instead of `purpose` for combined
totals and the `by_resident_purpose` breakdown. Date axis, range and status apply to
every category.
The result includes a zero group for each requested handle without matching rows.
Use `target_month` to report credit for the month it applies to.
Expense-article grouping uses expense rows and groups unrecognized article
labels under their journal purpose.

The result contains totals, group breakdowns, transaction counts and any
rows with unmapped target periods. Monetary values are returned in integer
tiyn and as formatted KZT strings. Optional `chart_measure` accepts
`income_expense`, `income`, `expense`, `net` or `count`. Telegram can attach
one chart per reply. The report tool checks a common limit of 370 groups before
rendering. An oversized chart returns complete totals and allows a revised
request in the same turn. The group list sent to the model is a preview of up
to 24 groups. The chart uses the complete selected series. The chart pipeline sends no rows or PNG bytes to the model.

For a contribution leaderboard, pass `group=resident` without `residents`.
The default is three leaders. Set `top=5` for five. Only rows with Telegram
handles are eligible. The ranking includes positive net credited contributions
after reversals, in descending order. Equal amounts are ordered by Telegram handle.


### Credit for residents without a private bot session

The Telegram adapter indexes sender identity metadata from the configured residents' chat
and applies membership updates. Accepting the model-provider notice is required for personal
conversation, not for accountant attribution. In the accountant’s private chat, the adapter
automatically checks membership for a visible author of a forwarded message or a linked user
mention, including when the accountant replies to a forward. A bare unseen username does
not carry the numerical identity needed for a membership lookup.

On the first private message, the bot checks current membership using the sender's Telegram
ID. A verified member gets an automatic exemption, an informational reply naming the model
provider, and processing of the original request. Explicit acceptance and automatic access
are stored separately. Nonmembers and users whose membership could not be verified follow
the explicit notice flow. Chat membership updates alone do not enable access.
