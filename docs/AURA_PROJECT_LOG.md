# AURA Project Log

Last updated: 30 December 2026. Written from the chat history; results are as reported from the terminal and OpenCode.
`AURA_AI_READABLE_PROJECT_REPORT.md` remains the source of truth for technical detail.

## What AURA is
A Python project assistant. The model only suggests; Python code checks, and nothing is written or run without a typed `YES`.

Model: `gemini-3.5-flash-lite` (Gemini free tier), set in `aura/settings.py`.

## Done

### Step 1: read and report (complete)
- Analyzes only confirmed files and saves a report with checked citations.
- Gemini replaced DeepSeek, so there is nothing to pay.
- 11 evaluation cases with `scripts/run_evaluation.py`.
- Known limits: `count=0` slicing is often missed; some false or low-value findings pass verification; SSRF was missed once.

### Step 2: edit, test, undo (complete)
- Commands: `aura edit`, `aura test`, `aura undo`.
- Sandbox with no network and limits on time, memory, processes and output.
- Asks again if files change after confirmation.
- Live trial: bug fixed, undone, caught by tests, fixed again.
- 193 tests passed.
- Known limits: no disk quota; a passing test run does not prove the code is correct.

### Step 3 part 1: saved task state (committed, `cce2484`)
- `aura/state.py`: SQLite store, locking, write journal, crash recovery.
- 233 tests passed.

## In progress: Step 3 part 2a (NOT committed)
Journaling and recovery for edit and undo. 247 tests passed.

These five fixes are not yet confirmed:
1. If something fails after a write, say the file WAS changed and show the backup.
2. A task with an open journal is `paused`, never `failed` or `aborted`.
3. `aura undo` recovers the journal first, or refuses before writing.
4. Cancelling an undo leaves the task status unchanged.
5. Database and lock errors show a clear message, not a traceback.

Do not use `aura edit` on important files until these are fixed and reviewed.

## Upcoming
1. Finish and review the five fixes, then commit.
2. Step 3 part 2b: agent limits saved across runs, `aura resume`, `aura tasks`.
3. Try it: stop a task midway and resume it.
4. Step 4: remote control from an Android phone (method not decided).
5. Optional: OpenRouter as a second provider.

## Rules
- Never save API keys in files or paste them into chats.
- Use copies of small, non-private projects (in `trials/`).
- Read every diff before typing `YES`.
- Run `python -m pytest` before every commit.
