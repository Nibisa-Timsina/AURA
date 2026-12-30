# AURA — Autonomous Unified Reasoning Assistant

A small, safety-first Python project assistant. The model only
*suggests* (reads/edits/tests via tool calls); Python code owns file
selection, confirmation, snapshots, secret screening, sandboxing,
usage limits, and verification. Nothing is written or executed
without an explicit typed `YES`.

## Requirements

- Linux
- Python 3.11+
- A Gemini API key (free tier) in the environment variable
  `GEMINI_API_KEY` — read only by `aura/gateway.py`, never commit it

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
export GEMINI_API_KEY="your-key-here"   # never commit this
```

## Commands

```bash
aura                     # analyze a confirmed project snapshot -> report
aura edit                # propose one approved edit, with backup + undo record
aura test                # run `python -m pytest` inside the sandbox
aura undo <backup_path>  # restore a backup made by `aura edit`
aura resume <task_id>    # resume an interrupted edit task (Step 3 state)
```

Task state (SQLite, journaling, crash recovery) lives in
`workspace/state/`; backups in `workspace/backups/`; reports in
`workspace/reports/`. All runtime data is git-ignored.

## Known limitations

- Report "verification" checks structure and citations only — it
  does not prove findings are factually correct.
- The sandbox is Linux-only and is a safety boundary, not a proof
  of correctness for edited code.
- Default `APPROVED_ROOTS` is empty in `aura/settings.py`, so
  projects outside configured roots ask for explicit authorization.
- Live model calls require network and are subject to provider
  rate limits; the pytest suite itself is fully mocked/offline.

## Tests

```bash
python -m pytest
```
