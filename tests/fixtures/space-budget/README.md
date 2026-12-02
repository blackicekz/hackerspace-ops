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

The deterministic Telegram replay runs in `tests/acceptance/test_budget_telegram.py`.
The provider evaluation uses a separate SQLite database, feeds one original turn at
a time and checks the clarification before advancing. Run it in Docker with the
model and key set in the shell. Only the synthetic fixture reaches the provider.

```sh
docker compose run --build --rm   -e HACKERSPACE_RUN_BUDGET_LIVE_EVAL=1 -e OPENAI_API_KEY -e HACKERSPACE_BUDGET_MODEL   --entrypoint python app -m unittest tests.acceptance.test_budget_live_eval -v
```
