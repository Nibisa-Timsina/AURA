# Current work and next steps (for AI assistants)

Source of truth: `AURA_AI_READABLE_PROJECT_REPORT.md`. Work on **Step 1 only**; do not start Step 2.

## What we are doing
Building AURA's first milestone: a small, read-only Python project-analysis CLI. The LLM proposes tool calls; Python owns directory authorization, secret screening, confirmed file lists, immutable snapshots, tool validation, resource limits, usage accounting, and independent structural/citation verification. Provider is Gemini via its OpenAI-compatible endpoint (`aura/gateway.py`, the only component that reads `GEMINI_API_KEY`).

## What was just completed
- Added 11 synthetic, secret-free fixtures under `tests/fixtures/` (no bug-revealing comments), including `shop_example/` (discount math, `count=0` slicing, removing while looping, `"is"` for strings) and `ssrf_stale_retry/` (user-controlled fetch target, stale retry error).
- Updated `tests/evaluation_cases.json` with `fixture_path` for all 11 cases and local expected-finding matchers.
- Added `scripts/run_evaluation.py`: user-run harness restricted to `tests/fixtures/`, 3 runs per case, sequential requests with rate-limit delay and 429/`RESOURCE_EXHAUSTED` backoff, reuses existing `aura.tools` / `aura.agent` / `aura.verification`, sends a fixed neutral task (no expected answers), reports verified runs, expected bugs found/missed, and extra findings for human review.
- Added `tests/test_evaluation_runner.py` with a mocked model; `pytest` passed: **54 passed in 0.34s**. No live API call was made.
- Updated `AURA_AI_READABLE_PROJECT_REPORT.md` to reflect only verified facts.

## What we are about to do
1. When the user chooses to run live evaluation: `python scripts/run_evaluation.py` (requires `GEMINI_API_KEY` in the user's environment; the assistant must never read or print it, and must not make live calls unless asked).
2. Judge live-run results: which expected bugs were missed, false positives, and citation errors; then improve prompts/verification incrementally with mocked-model tests.
3. Work through the remaining Step 1 acceptance checklist in section 11 of the project report. Step 1 is **not complete**.

## Constraints to keep
- No new dependencies without asking first.
- Never weaken or delete tests; never read, print, or save the API key; no `.env` file.
- "Verified" means required report structure and citations passed Python checks, not that findings are factually correct.
- Keep `AURA_AI_READABLE_PROJECT_REPORT.md` updated with actually verified results; this file is a short pointer, not a second source of truth.
