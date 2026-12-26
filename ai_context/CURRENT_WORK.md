# Current work and next steps (for AI assistants)

Source of truth: `AURA_AI_READABLE_PROJECT_REPORT.md`. Work on **Step 1 only**; do not start Step 2.

## What we are doing
Building AURA's first milestone: a small, read-only Python project-analysis CLI. The LLM proposes tool calls; Python owns directory authorization, secret screening, confirmed file lists, immutable snapshots, tool validation, resource limits, usage accounting, and independent structural/citation verification. Provider is Gemini via its OpenAI-compatible endpoint (`aura/gateway.py`, the only component that reads `GEMINI_API_KEY`).

Current focus: tightening report-quality checks after observed live-run misses (division by zero, `count=0` slicing, quoted-code/citation quality).

## What was just completed
- Added 11 synthetic, secret-free fixtures under `tests/fixtures/` (no bug-revealing comments), including `shop_example/` (discount math, `count=0` slicing, removing while looping, `"is"` for strings) and `ssrf_stale_retry/` (user-controlled fetch target, stale retry error).
- Updated `tests/evaluation_cases.json` with `fixture_path` for all 11 cases and local expected-finding matchers.
- Added `scripts/run_evaluation.py`: user-run harness restricted to `tests/fixtures/`, 3 runs per case, sequential requests with rate-limit delay and 429/`RESOURCE_EXHAUSTED` backoff, reuses existing `aura.tools` / `aura.agent` / `aura.verification`, sends a fixed neutral task (no expected answers), reports verified runs, expected bugs found/missed, and extra findings for human review.
- Three prompt/verification changes, with no changes to evaluation answers and no weakened checks:
  1. `aura/prompts.py`: code blocks quote cited source lines exactly, without `N: ` line-number prefixes or `...`; use a separate block for each non-consecutive range.
  2. `aura/prompts.py`: any input that can cause a crash or wrong result, including empty or zero values, belongs under `## Findings`, not only `## Recommendations`.
  3. `aura/verification.py`: accept `N: ` prefixes in Finding code blocks only when every quoted line has one, numbers are consecutive and match the real line numbers in the cited range, and content matches; reject `...`, wrong numbers, mixed prefixes, and other text.
- Added tests in `tests/test_verification.py` for correct prefixes (including later cited ranges), wrong numbers, partial prefixes, and `...`. `pytest`: **63 passed**, no live API call.
- Additional prompt/verification updates:
  1. `aura/prompts.py`: require exactly one `###` heading per finding with bold `Severity`, `Explanation`, `Evidence`, and `Citations` labels and one short template.
  2. `aura/verification.py`: before verification, normalize headings named exactly `Severity`/`Priority`/`Severity/Priority`, `Explanation`, `Evidence`, or `Citations` (outside code blocks) into bold labels while keeping their text and without loosening citation checks.
  3. `aura/prompts.py`: narrow edge-case rule to realistic inputs for the code's purpose (such as empty/zero values and external input); forbid reporting hypothetical wrong argument types.
- Added tests in `tests/test_verification.py` and `tests/test_regressions.py`; `pytest`: **68 passed**, no live API call.

## What we are about to do
1. When the user chooses to run live evaluation: `python scripts/run_evaluation.py` (requires `GEMINI_API_KEY` in the user's environment; the assistant must never read or print it, and must not make live calls unless asked).
2. Judge live-run results: which expected bugs were missed, false positives, and citation errors; then improve prompts/verification incrementally with mocked-model tests.
3. Work through the remaining Step 1 acceptance checklist in section 11 of the project report. Step 1 is **not complete**.

## Constraints to keep
- No new dependencies without asking first.
- Never weaken or delete tests; never read, print, or save the API key; no `.env` file.
- "Verified" means required report structure and citations passed Python checks, not that findings are factually correct.
- Keep `AURA_AI_READABLE_PROJECT_REPORT.md` updated with actually verified results; this file is a short pointer, not a second source of truth.
