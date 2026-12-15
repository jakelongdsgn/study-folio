# study-folio Ledger Rules

Follow these rules in directories that contain `study.json`, `topic.json`, or `manifest.lock.json`:

- **Never hand-edit machine-generated outputs:** `<study-folio-skill-dir>/scripts/ledger.py` (or `study-folio`) exclusively produces `outputs/score.json`, `outputs/RESULTS.md`, `manifest.lock.json`, `TOPICS_INDEX.md`, and `LINEAGE.md`.
- **Preserve frozen inputs and locked protocol files:** After `manifest.lock.json` exists, do not change `inputs/`, `study.json`, `score_study.py`, `run_study.py`, or local `*.py` helpers without `freeze --force` (pre-result) or user approval.
- **Log post-freeze protocol edits:** If `study.json`, `score_study.py`, `run_study.py`, or local `*.py` helpers change after `freeze`, document the reason in `study.json["deviations"]` so it renders under `## Protocol Deviations`.
- **Keep negative results canonical:** Leave `FAIL` and `FALSIFIED` studies in their canonical study directories. Use `scratch/` for unverified prototypes and exploration.
