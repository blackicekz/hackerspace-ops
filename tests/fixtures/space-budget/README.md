# Space budget transcript fixtures

Use one fixture per scenario or distinct outcome. Fixtures use synthetic people,
Telegram identifiers, receipts and balances. Keep the original user turns, actor, order and
expected financial outcome stable while adjusting the implementation.

- `setup` contains initial facts for test composition, such as membership and tariffs.
- `steps` supplies user inputs in order. A turn with `after_observed` proceeds only
  after the runner observes the specified response or backend state.
- `evaluator_only` contains expected semantics and authoritative backend effects.
  Neither this object nor later user turns are passed to the model.
- `synthetic_receipt_text` starts at extracted receipt text. It does not test attachment
  download or OCR. Use a separate synthetic attachment test for that boundary.

Run the same input against the real agent and backend composition with fake external
services for deterministic state assertions. An optional provider run uses the same
original text and verifies clarification and action choice independently. A scripted
model pass does not establish live model interpretation.

The mixed contribution fixture has been parsed and its arithmetic checked.
Production-path replay and live interpretation are NOT RUN until the runner is wired.
