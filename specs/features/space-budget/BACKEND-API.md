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
case. The accountant chooses the donation month, agrees the full allocation, and
confirms receipt through separate typed operations. These may occur in one turn.
An accountant turn can target a case by replying to its backend-bound card. When
there is no binding, the backend supplies candidates and resolves the actor's explicit
selection; an amount alone must not silently bind a case.

The resident can propose a split. The accountant assigns the donation month and
agrees the allocation. Only the accountant can record the receipt decision.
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

## Ordinary expenses

The accountant can record an actual expense with its payment date, target month,
amount, article and category. Supplies, purchases and one-off payments also need
a short explanation. The expense is immediately factual in the backend. The
journal exporter publishes it as «Расход / Факт» on its next successful cycle.
The cash movement has a negative sign. Replaying the same source does not create
another expense.
