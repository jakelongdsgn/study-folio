# study-folio Ledger Rules

When working in directories containing `study.json`, `topic.json`, or `manifest.lock.json`:

- **Never hand-edit machine-generated outputs:** `outputs/score.json`, `outputs/RESULTS.md`, `manifest.lock.json`, `TOPICS_INDEX.md`, and `LINEAGE.md` are produced exclusively by `<study-folio-skill-dir>/scripts/ledger.py`.
- **Preserve frozen inputs and locked protocol files:** Do not modify files under `inputs/`, `study.json`, `score_study.py`, `run_study.py`, or local `*.py` helpers after `manifest.lock.json` exists without an intentional `freeze --force` (pre-result) or user approval.
- **Log post-freeze protocol edits:** If `study.json`, `score_study.py`, `run_study.py`, or local `*.py` helper modules change after `freeze`, document the reason in `study.json["deviations"]` so it renders under `## Protocol Deviations`.
- **Keep negative results canonical:** Leave `FAIL` and `FALSIFIED` studies in their canonical study directories; use `scratch/` for unverified prototypes and exploration.
