# Budget agent tool contracts

The transport binds the actor, source and any existing case. The model must not supply
an actor or invent a payment ID. `private` means the private Telegram budget loop and
local CLI; `group` means the read-only resident-chat loop; `both` means private, CLI
and group. `telegram-both` means private and group Telegram loops only: the CLI has
no live Telegram member-count reader. `analytics` means both Telegram loops when
`HACKERSPACE_BUDGET_ANALYTICS_ENABLED=1`, not the CLI. Presence in a tool list is not an
authorization grant. Journal access requires a resident, primary accountant or bot
administrator; the additional expense role does not grant that access on its own.

Unless stated otherwise, write amounts are positive whole KZT, dates are ISO, and target
months are ISO first-of-month dates. `case view` includes the case ID, receipt status,
claimed/confirmed totals, payer, method, allocation state, allocation lines and factual
contribution positions. The tool bridge rejects undeclared arguments, including fields
inside allocation, collection and refund rows, before invoking the requested operation. No-argument tools
require `{}`. An undeclared argument returns `clarify` with `reason: undeclared_argument`
and the offending `field` path, without reading the requested journal or writing payment decisions.
Declared fields must also satisfy the exposed schema (type, required fields, ranges, enum values
array bounds and nonempty date, currency and payment-reference fields). An explicit `null`
or empty date is not omission. Missing optional fields still use their
operation defaults; if those facts are present but invalid, the bridge returns `clarify` before
dispatch. The existing operation-specific checks still handle missing or conflicting facts;
a permission failure produces
`forbidden`; reported I/O failures normally
produce `failed` (see report exception below). An unexpected exception may abort a turn.
None of those outcomes constitutes a successful financial write. Read-only tools do not update financial records. Permission refusals and terminal
failures can still persist an administrator notice, deduplicated by the trusted source,
as described in the [backend API](BACKEND-API.md#actor-and-case). The Telegram transport
can deliver those notices; the offline CLI does not send Telegram messages. These tools
operate on the budget or read journal data; they do not expose direct journal edits,
group publication, fundraising or event publication to the model.

### Bank replay and routing side effects

A trusted bank attachment with a configured space recipient is remembered for routing
separately from checking the authority to link an onward route, change a receipt or report
an intermediary transfer. An unauthorized attempt is still `forbidden`; its observation
does not attach or retire a route or issue any receipt notice, and a subsequent opaque
reupload cannot open an intermediary route. The bridge forwards the trusted recipient
and any available fingerprint before asking the model or validating receipt-tool arguments.
A known direct fingerprint or explicitly bound bank payment marks the current source as direct even
if the recipient is unreadable and no tool is called.
If there is no fingerprint, recipient recognition still blocks later attempts from the same
trusted source, but does not classify any other source. Invalid tool
arguments or incomplete payment fields still require clarification, but an opaque
reupload is refused even if the first turn only replied and did not call a tool.

For `record_claim` and `record_known_receipt`, a same-source replay keeps the existing
payment and its decision (including a claimed or cash case). Under the [backend
routing rule](BACKEND-API.md#model-tool-inventory), a bank replay compares the supplied
bank evidence to the stored evidence for fingerprint binding, not for rewriting the
receipt. Matching bank evidence may bind a newly supplied trusted fingerprint and
supersede unlinked same-owner provisional routes by source or fingerprint in the same
transaction. The superseded sources remain classified as direct for routing only.
When a bank replay returns a cash case or a bank case with mismatched evidence, it does not
bind the new file to that payment or retire routes based on it. If the trusted file identifies
a configured space recipient, its fingerprint remains usable for direct-routing refusal only,
including reuploads from another source. This does not record bank evidence for the cash
claim or change any payment decision.
A fingerprint already assigned to another payment, a linked or foreign-owned route
that would have to be replaced, or an incompatible explicit `route_id` results in
`clarify` without writing receipt, decision or linkage changes from that replay. For a
routing conflict, direct file with conflicting bank evidence, ineligible submitter of a matching
receipt, or matched `record_known_receipt` that would change `not_received`, the backend retains
verified routing evidence even though the receipt transaction is rolled back. This does not record cash,
notify anyone of confirmation or bind a message to a case; it prevents new routes and
blocks automatic linking of the conflicting unlinked route. Ordinary input and role
checks still apply before replay handling.

### Telegram receipt side effects and retries

A private Telegram turn can persist explicit message-to-case bindings for its source and
replies, so later replies can resume the selected case. The automatic sole-pending-claim
hint is context only until a successful case selection or update; it does not bind an
unrelated message or disallow an independent intermediary report. This does not change receipt state. The CLI
returns the case ID and uses an explicit case argument for a later invocation.

- **Accountant review cards (`record_claim`, `record_cash_claim`, `record_allocation`):**
  after a successful non-accountant turn linked to a still-claimed payment, Telegram can
  send the primary accountant a review card or update its previously bound message. An
  attached receipt may supply the card media. A Telegram turn with a successful
  `record_claim` and an attachment keeps the first file reference for the bound case.
  This also happens when a same-source bank replay returns an existing cash case: the
  ledger evidence stays cash, but the attachment may accompany a newly sent review card.
  A later attachment does not replace that file reference. A successfully sent or updated version is
  remembered by payment and confirmation version; replaying that version does not send or
  edit again. A different version updates the bound card when it exists. This is a
  delivery effect, not receipt confirmation; failed delivery is not recorded as delivered.
- **Submitter notices (`confirm_receipt`, `confirm_receipts`, `record_known_receipt`):**
  when an accountant's Telegram turn records receipt for a previously claimed case
  submitted by someone else, Telegram can send the submitter a private progress notice.
  A matching `record_known_receipt` can resolve such a claim; a new receipt recorded by
  the accountant alone does not qualify. `mark_not_received` never sends a positive
  confirmation. The separate confirmation button follows the same notice path. Each
  qualifying payment claims at most one delivery attempt before sending; repeating a
  confirmation does not send another notice, even if Telegram did not acknowledge the
  first attempt. This notice does not certify Sheets export.
- **Contribution acknowledgements:** configured Telegram posts may queue a thank-you when
  a confirmation makes a previously claimed contribution factual, or when an accountant's
  `record_allocation` takes a confirmed payment from no factual lines to a factual allocation
  containing a contribution. Reclassifying an already factual donation as a contribution does
  not queue a thank-you from the edit path. However, replaying the same accountant confirmation
  source rechecks the current factual lines for payments confirmed by that source. If a donation
  was later reclassified as a contribution, such a replay can queue the acknowledgement now.
  A different source that only observes an already recorded confirmation does not enqueue it
  from that old decision. The queue is deduplicated by payment; posting waits for matching
  factual journal markers and is not performed by the tool itself.

| Tool | Exposure | Kind | Arguments | Result and effects | Repeat |
|---|---|---|---|---|---|
| `show_resources` | both | read | None. | Static Black Ice directory. | Repeatable, no write. |
| `read_resident_count` | telegram-both | read | None. | With journal access, returns the verified Telegram chat member count minus this bot, and the source label. Fails if the count cannot be read. Not registered in the offline CLI. | Reads current data without a financial write. |
| `read_monthly_contributions` | both | read | `month` (YYYY-MM; journal target month), optional `include_names` (default false). | Counts distinct normalized journal names with a strictly positive net factual incoming contribution for the target month, summing the exact journal amounts in tiyn (including reversals). A net zero does not count. Matching rows without an identifiable name (blank, `noname`, `аноним`, `анонимно`) return `clarify` without a count even when names were not requested. On success, `names_available` means the names list is included: `true` with `names` as an array (possibly empty), `false` with `names: null`. | Reads the same journal snapshot policy as `read_journal`; no write. |
| `read_journal` | both | read | Optional `count` (1–200) and optional `month` (YYYY-MM; actual transaction date). When `last_30_days` is `true`, do not pass `count` or `month`; `false` does not activate this interval. | Returns the overall journal balance and matching transactions in journal snapshot order. With `month`, returns up to `count` rows (200 when omitted) and the full number of monthly matches in `matching_count`. With `last_30_days: true`, returns all rows from the local current date minus 29 days through the current date, inclusive, with `matching_count: null`. With neither date filter, returns up to `count` recent rows (20 when omitted), with `matching_count: null`. | Repeatable; the read may use the journal cache. |
| `read_balance` | group | read | None. | With journal access, returns only `balance_kzt`. Unavailable journal reads fail. An unauthorized request returns `forbidden` before journal I/O and records an administrator notice. | Repeatable read with no financial write; an access-denial notice is stored once per source. |
| `report_journal` | analytics | read | `start`, exclusive `end`, `axis`; optional `status`, `purpose` (a nonempty category), `purposes`, `group`, `residents`, `top`, `chart_measure`. Omitting the category filter leaves non-resident groupings unfiltered by category. For `group=resident`, omitting `purpose` and `purposes` selects credited `Взнос` only. An empty `purpose` is invalid, including with `purposes`. See [journal reports](BACKEND-API.md#journal-reports) for combinations and limits. | With journal access, returns totals, grouped totals (a preview of at most 24 groups), counts and chart status, not individual rows. On `target_month`, `unknown_period_rows` counts otherwise eligible rows excluded because their target period could not be mapped. For multiple distinct resident categories, `by_resident_purpose` lists only matching pairs; named residents with no rows still appear with zero totals in `groups`. The chart is attached by Telegram, not returned to the model. Busy/unavailable analytics produce `clarify` so another query can be tried. If totals succeed but rendering fails, returns `ok` with totals and `chart: unavailable`; Telegram has no chart to attach. | No financial write. A completed report, including one with `chart: unavailable`, returns `clarify` / `use_the_completed_report` on further valid report calls in the same turn. A retry that fails schema or report-query validation returns its argument error without recomputing the report. Oversized charts permit a narrower retry. |
| `record_claim` | private | write | Without an attachment: `amount`, `paid_on`, `recipient`, optional `transaction_ref`, `payer_label`, `currency` (KZT only). With an attachment the supplied receipt facts take precedence. `route_id` optionally binds the actual onward transfer. | For a new bank receipt, returns a provisional case view without changing confirmed cash. A valid same-source replay can instead return a previously saved case in its existing state, including `method: cash` for an earlier cash handover; no new bank receipt is stored. Wrong or unknown destination needs clarification. Only the intermediary or primary accountant can link that onward receipt to the route. A newly linked case gets a proposed contribution for the route's resident and target period, using the actual receipt amount; this is not agreed allocation. [Telegram card and receipt-file behavior](#telegram-receipt-side-effects-and-retries). | After normal input checks, the same bound source keeps its original evidence and decision. See [bank replay and routing side effects](#bank-replay-and-routing-side-effects). If a `route_id` is supplied on a replay or for a receipt already matched by its evidence, the route must already be linked to that case. Otherwise return `clarify` without changing either record; replay does not attach a route retroactively. A different source matched by bank reference or attachment fingerprint also requires compatible evidence and an eligible submitter or beneficiary; conflicts require review. |
| `record_cash_claim` | private | write | `amount`, optional `paid_on` (omit to use the local message date; an empty string is invalid). Text statement, not an attachment. | Resident reports actual cash handover; a new claim is provisional and does not change confirmed cash. A valid same-source replay shows the already stored case without changing its method or status. [Telegram card behavior](#telegram-receipt-side-effects-and-retries). | Same source reuses the existing case; separate handover statements need their own sources. |
| `record_intermediary_transfer` | private | write | Exactly one of `intermediary_id` or `intermediary_username`; `asset` and `reported_amount` (text); optional `period` (omit for no period; an empty string is invalid). The transport binds the attachment recipient and fingerprint, not the model. | Resident gets `route_id` and `awaiting_space_transfer`, with no space receipt or cash entry. A direct receipt refused by the [backend routing rule](BACKEND-API.md#model-tool-inventory) returns `clarify` with `direct_space_receipt` and redirects to `record_claim`. | The same source reuses a still-valid route, including after an onward receipt has been linked. A successful creation or replay can save the first trusted attachment fingerprint; subsequent replays do not replace it. Later recognition of that file as a direct receipt can retire the unlinked route. `awaiting_space_transfer` is the tool's fixed route acknowledgement, not a fresh lookup of whether the onward receipt is still missing. The replay does not unlink or duplicate the receipt. A configured recipient identifies a direct transfer for routing even before `record_claim`: the backend retains the trusted source and any recognised attachment fingerprint, so a retry from that source without a file, or a new source with the same file, still returns `direct_space_receipt`. The backend also refuses sources, fingerprints and transport-bound payments matched to a stored direct bank receipt, including replies with no attachment. On these refusals it retires matching same-owner unlinked routes; linked routes and receipt decisions remain unchanged and no message is bound to a payment. A matching foreign-owned unlinked route requires manual reconciliation rather than being usable for a new onward receipt. Replay does not recreate a superseded route. Apply a genuine onward receipt with its own source. |
| `record_allocation` | private | write | `lines` with each `purpose`, `amount`, optional `period`, `resident_id`, `tariff_version_id`, `comment`; optional `reason` for the edit. | Case submitter proposes; primary accountant may agree. Returns case view. The backend places donations in the month of the recorded receipt date. `self` binds only to the authenticated submitter of this case, without granting resident privileges. Only complete agreed lines on confirmed cash become factual. Changing factual lines clears refund caps for the payment; if any refund is already linked to that payment, the change is rejected for manual review without altering the payment or caps. Replacing a previously agreed split records an audit entry with the before/after lines, actor, source and reason when supplied. For a previously claimed payment with no prior factual lines, an accountant's allocation into a factual contribution can queue a thank-you when posts are configured. Reclassification of existing factual lines (including donation to contribution) does not enqueue one from this action. Delivery waits for factual journal markers. [Telegram card and queue behavior](#telegram-receipt-side-effects-and-retries). | Reusing the same agreed split adds no cash, duplicate rows or additional edit-history entry and does not clear refund caps. A permitted replacement updates the case, not the receipt decision. |
| `record_known_receipt` | private | write | Without an attachment: `amount`, `received_on`, `payer_label`, optional `recipient`, `transaction_ref`, `currency`. Attachment facts may supply these fields. | Primary accountant reports money already received; a new receipt is confirmed, or correctly matched evidence from a different source can resolve a pending receipt. Reusing the same source returns its case view as stored, including a pending or cash case; the replay does not itself change the decision. A bound case must instead use `confirm_receipt`. [Telegram confirmation notice](#telegram-receipt-side-effects-and-retries). | After normal input checks, the same bound source keeps its original evidence and decision; it does not confirm a pending case. See [bank replay and routing side effects](#bank-replay-and-routing-side-effects). For a different source matched by bank reference or fingerprint, incompatible original receipt evidence or an existing nonreceipt decision requires review. If the evidence matches an already confirmed case, return its existing confirmation unchanged, even when its final amount or date differs from the matched receipt evidence. Do not record a second receipt or revise the final decision. |
| `select_payment` | private | bind | `payment_id` from a specific authorised case selection. | Primary accountant receives its case view and selects it for subsequent tools in the current turn, without a ledger decision. Telegram persists bindings for this turn's source message and bot reply; a later reply to either bound message restores the same selection. The CLI returns the case ID for a later `--case` argument. Unknown IDs need clarification. | Repeating selects the same case; bindings do not create receipts or change payment decisions. |
| `confirm_receipt` | private | write | `amount`, `received_on`; target from trusted case binding. | Primary accountant confirms received cash and gets case view. This does not agree a proposed allocation. [Telegram confirmation notice](#telegram-receipt-side-effects-and-retries). | Exact replay of the same decision leaves the ledger unchanged; changing a final decision requires review. |
| `list_pending_receipts` | private | read | None. | Primary accountant gets pending cases with case ID, payer/submitter, reported date and amount. | Repeatable, no write; re-read to select a current batch. |
| `confirm_receipts` | private | write | Nonempty `payment_ids` selected by the accountant. | Primary accountant confirms at each case's stated amount/date without agreeing allocation. Returns per-case `confirmed`, `already_confirmed`, `not_received` or `not_found`, cash and whether factual rows exist. [Telegram confirmation notices](#telegram-receipt-side-effects-and-retries). Writes commit case by case, not as one atomic batch. A later I/O failure mapped to `failed` can leave earlier cases confirmed without returning a results list; an unexpected exception can abort the turn with the same partial effects. Telegram may still notify for recorded confirmations from that turn. | Deduplicates IDs within the request. After a partial failure, recheck the cases or retry the same IDs: a prior confirmation from the same source returns `confirmed`, one from a different source returns `already_confirmed`, and still-pending cases can be confirmed. No existing confirmation is written or counted twice. |
| `mark_not_received` | private | write | None; target from trusted case binding. | Primary accountant records actual nonreceipt and gets case view; no receipt cash is booked. | Exact replay is stable; a conflicting final decision requires review. |
| `record_dnd_collection` | private | write | `paid_on`, `target_month`, `cash_location` (`space` or `game_master`), `master` if held by master, `lines` with `player` and `amount`. | Primary accountant records factual D&D turnover, not resident dues or settlement. Amounts still held by the game master do not increase the space's cash; the journal identifies the master. Returns row count, backend turnover, factual status and cash location. | Identical source and details return its batch; changed details for that source need clarification. |
| `record_expense` | private | write | `amount`, `paid_on` (or current KZT receipt), `article`, `purpose`, optional `target_month`, and `comment` when required. | Primary accountant or additional expense recorder. Returns saved expense ID, amount, dates and factual status; no promise of immediate Sheets export. See [expense tool contract](BACKEND-API.md#expense-tool-contract). | Same source and normalized payload return the existing expense; conflicts leave it unchanged. |
| `record_refund` | private | write | `amount`, `paid_on`, `recipient`. | Primary accountant records actual payout, reducing cash before any contribution reversal; returns its reference and amount. Allocation is separate. | Same source and payload return the same refund; mismatched replay needs review. |
| `set_refund_limit` | private | write | `payment_id` (or bound case), factual zero-based `position`, `amount` (nonnegative cap). | Primary accountant sets an eligible cap for one factual contribution row and gets the resulting cap. Cannot exceed the contribution or fall below existing allocations. | Upserts the selected cap and its decision source. Repeating does not create a payout or add another cap row. |
| `allocate_refund` | private | write | `refund_id` (or the refund created this turn), `lines` each with `payment_id` (or bound case), factual `position`, and `amount`. | Primary accountant applies a complete split of a recorded refund within approved limits. The linked reversals affect the contribution projection, not the payout amount. The result identifies the refund and successful allocation. | Replaces the existing split for that refund after validation; repeating does not duplicate the payout or its lines. |
