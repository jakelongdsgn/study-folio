# study-folio

A pure-stdlib experiment ledger and verifier (`skills/study-folio/scripts/ledger.py`) for AI-accelerated research repositories.

## Core principle

Deterministic code computes every final metric, verdict, and report, never the AI. `score_study.py` calculates `outputs/score.json` from scratch in fresh isolated `/tmp` folders, and `ledger.py` renders `outputs/RESULTS.md` and `TOPICS_INDEX.md` directly from JSON. Anyone can read one pure-stdlib script to audit the math and reproduce the exact output byte-for-byte.

## Problem statement

AI speeds up research at two different layers. `study-folio` solves the organization and audit layer, and leaves high-throughput execution to external tools.

### What it solves: portfolio speed (10 to 30 studies a week)

When a team or agent runs dozens of real studies a week, repositories break down from folder sprawl and report drift. `study-folio` addresses three failure modes:

* **Prevents folder sprawl:** Keeps variants as `arms` and sweeps as parameter grids inside one study instead of creating dozens of folders. Scales cleanly past 50 topics and 100 studies.

* **Compresses human review:** Lets you check verdicts in `TOPICS_INDEX.md`, run `ledger.py verify` and `ledger.py index --verify` in CI, and inspect only `outputs/RESULTS.md` and `## Protocol Deviations`.

* **Blocks silent goalpost shifts:** Locks `inputs/`, `study.json`, `score_study.py`, optional `run_study.py`, and local `*.py` helper modules before results exist, and refuses post-result re-freezes without `--force`. An agent cannot silently turn a `FAIL` into a `PASS`.

### What it leaves out: inner-loop speed (50 to 500 mutations an hour)

`study-folio` is a ledger and verifier, not a compute runner:

* **No job orchestration:** It does not parallelize runs, manage retries, or track GPU and API spend.

* **Trust boundary on raw outputs:** `ledger.py` proves that `score_study.py` deterministically produced `outputs/score.json` from `inputs/` and `outputs/raw_*.json`. At high autonomous volume, you still need an external runner to write `outputs/raw_*.json` outside the agent's control.

* **No per-mutation overhead:** Opening a new canonical study for every minor parameter change is too slow.

### Recommended pairing

Run rapid search and iterative tuning in `scratch/` or an external runner. Promote the top finalists as `arms` in one canonical `study-folio` study to lock and check the milestone comparison.

## Requirements

Python 3.10+ (pure stdlib; zero external dependencies).

## Installation

### Option 1: Antigravity Plugin (full bundle)

Clone or copy this repository into `~/.gemini/config/plugins/study-folio/` (global) or `.agents/plugins/study-folio/` (workspace), or install via `agy plugin install`.

Installing as a plugin enables:
- The self-contained `study-folio` skill (`skills/study-folio/`)
- A `PreToolUse` edit-guard hook (`hooks.json` + `hooks/guard_ledger.py`) that blocks hand-edits to `outputs/score.json`, `outputs/RESULTS.md`, `manifest.lock.json`, `TOPICS_INDEX.md`, and `LINEAGE.md` and prompts (`force_ask`) before modifying frozen `inputs/`, post-freeze `protocol_lock` files, verified `outputs/raw_*.json`, or running `freeze --force` / mutating shell commands on ledger files *(note: this is a workflow guardrail, not an OS-level security sandbox)*
- Always-on ledger rules (`rules/AGENTS.md`)
- An independent, strictly read-only `study-auditor` subagent (`agents/study-auditor.md`, `tools: [read_file]`)

### Option 2: Standalone Agent Skill (cross-agent portable)

Install only the self-contained `skills/study-folio/` folder (e.g., via `npx skills add jakelongdsgn/study-folio`, or copy `skills/study-folio/` into `.agents/skills/study-folio/`, `~/.gemini/config/skills/study-folio/`, or `~/.claude/skills/study-folio/`).

## Quickstart

From the repository root:

1. Verify the worked example:

```sh
python3 skills/study-folio/scripts/ledger.py verify skills/study-folio/_example/multi-agency-override/01-single-pass-hybrid
```

2. Run the unit test suite:

```sh
python3 -m unittest discover -s tests -v
```

## Where to go next

* `skills/study-folio/references/GUIDE.md`: Practical guide, human reading map, `outputs/raw_results.json` shape, and the 5-question design wizard.

* `skills/study-folio/references/SPEC.md`: Folder layout, strict schemas, CLI commands (`init`, `freeze`, `verify`, `index`), and failure modes.

* `skills/study-folio/_example/multi-agency-override/`: Complete, verified topic and study (`01-single-pass-hybrid/`).

* `skills/study-folio/_template/`: Starter files used by `ledger.py init` (with an embedded standalone fallback inside `skills/study-folio/scripts/ledger.py`).

## License

MIT — see [LICENSE](LICENSE).
