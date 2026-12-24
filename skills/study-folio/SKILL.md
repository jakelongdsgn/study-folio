---
name: study-folio
description: >-
  Design, freeze, verify, and index reproducible experiments, A/B tests,
  benchmarks, evals, and ablations using the study-folio protocol. Use
  whenever the user asks to design or run an experiment, set up a benchmark
  or A/B test, lock inputs or scoring gates, verify reproducibility, or
  update a TOPICS_INDEX.md experiment portfolio.
license: MIT
metadata:
  version: "0.4.0"
---

# study-folio

Use this skill to run reproducible, audit-ready experiments with `scripts/ledger.py`. Deterministic code computes every final metric, verdict, and report, never the AI.

## When to Use

* The user wants to design, run, or score an experiment, A/B test, eval, ablation, or benchmark.
* The user wants to freeze inputs and grading rules (`protocol_lock`) before results exist.
* The user wants to check reproducibility across `PYTHONHASHSEED`s or generate `outputs/RESULTS.md` and `TOPICS_INDEX.md`.
* The user wants to organize multiple related studies into topics with verified cross-study lineage.

## Steps

### 1. Align with the user first

Before you create canonical study files or run `freeze`, confirm five short questions with the user and wait for approval:

1. **Scope:** Does this belong in an existing topic, a new study under that topic, or a new topic?
2. **Question:** What single, falsifiable question does this study answer?
3. **Arms:** Which baseline and candidate arms should compete on the same frozen inputs?
4. **Inputs and raw record:** Which files go in `inputs/`, and what fields must each per-item record in `outputs/raw_results.json` save?
5. **Gates and next step:** What exact thresholds in `study.json` separate `PASS`, `PARTIAL`, and `FALSIFIED`, and what happens next for each verdict?

### 2. Place work in the right scope

* Use `scratch/` for quick exploration, notebooks, and rapid iterative tuning (`ledger.py index` ignores `scratch/`).
* Use a canonical study (`<topic-slug>/<NN>-<study-slug>/`) for citable milestone comparisons.
* Keep `FAIL` and `FALSIFIED` studies in canonical folders too. Do not move failed studies back to `scratch/`.
* Keep variants on the same frozen inputs as `arms` in one `study.json`, and numeric sweeps as parameter grids inside that same study. Open `<NN+1>-<study-slug>/` with `study.json["lineage"]` only for a new follow-up question.

### 3. Run the strict CLI workflow

`scripts/ledger.py`, `references/SPEC.md`, `references/GUIDE.md`, `_template/`, and `_example/` all live inside this skill directory (`skills/study-folio/` when installed as a plugin, or `<skill-dir>/` when installed standalone). From another repository, run `python3 <skill-dir>/scripts/ledger.py ...` (it finds `_template/` relative to `ledger.py`). You can also run `study-folio ...` when installed with `uvx` or `pip`.

Follow the `Next:` hints printed by `scripts/ledger.py` at each step:

1. **Scaffold:** Run `python3 scripts/ledger.py init <topic-slug> <NN>-<study-slug> --question "..." --arms arm_baseline,arm_treatment [--parent <topic>/01] [--root <dir>]`. This creates `topic.json` only if missing and copies `_template/01-study-slug/score_study.py` verbatim.
2. **Configure:** Add frozen data files to `inputs/`, set exact thresholds in `study.json["gates"]`, and adapt `score_study.py` to grade per-item records from scratch. The starter scorer treats the first arm as the baseline. It returns `PASS` only if the best other arm reaches `min_primary_score` and gains at least `min_gain_vs_baseline` over the baseline (`0.0` allows a tie). If you use the starter scorer with `inputs/ground_truth.json`, write it as `{"entries": [{"id": "1", "expected": "A"}]}`.
3. **Freeze:** Run `python3 scripts/ledger.py freeze <study-dir> [--strict-git] [--force]` before results exist. This pins `inputs/`, `study.json`, `score_study.py`, optional `run_study.py`, and local `*.py` helper modules in `manifest.lock.json` (use `--force` only for intentional re-freezes, which `outputs/RESULTS.md` then reports).
4. **Run arms:** Execute your experiment (or `run_study.py`) and save per-item raw records to `outputs/raw_results.json`, never pre-computed averages:

```json
{
  "arms": {
    "arm_baseline":  [{"id": "1", "prediction": "A", "expected": "A"}],
    "arm_treatment": [{"id": "1", "prediction": "A", "expected": "A"}]
  }
}
```

5. **Check:** Run `python3 scripts/ledger.py verify <study-dir> [--strict-git] [--timeout SECONDS] [--check]`. `verify` clears stale `outputs/score.json`, runs `score_study.py` in an isolated `/tmp` copy across `PYTHONHASHSEED`s, checks `protocol_lock` and declared `arms`, pins `outputs/raw_*` hashes, and renders `outputs/RESULTS.md` (or checks committed outputs read-only with `--check`).
6. **Index:** Run `python3 scripts/ledger.py index --root <experiments-dir> --out <experiments-dir>/TOPICS_INDEX.md --verify [--emit-topic-lineage] [--check]` to validate cross-study lineage and update or check the portfolio index.

### 4. Consult bundled references when needed

* Read `references/SPEC.md` for exact JSON schemas (`topic.json`, `study.json`, `outputs/score.json`), optional `lineage` fields, and failure fixes.
* Read `references/GUIDE.md` for the human reading map and grouping placement table.
* Inspect `_example/multi-agency-override/01-single-pass-hybrid/` for a complete verified study.

## Rules & Guardrails

* **Never hand-edit `outputs/score.json`, `outputs/RESULTS.md`, `manifest.lock.json`, `TOPICS_INDEX.md`, or `LINEAGE.md`:** `ledger.py` generates and overwrites them from verified JSON outputs.
* **Keep `score_study.py` pure stdlib and self-contained:** `verify` copies only `<study-dir>` into `/tmp`, so imports from parent folders or hardcoded absolute paths (`/tmp/`, `/home/`, `/Users/`, `/working_dir/`) will fail.
* **Do not silently edit locked files after `freeze`:** If you change `study.json`, `score_study.py`, `run_study.py`, or local `*.py` helpers after results exist, log the reason in `study.json["deviations"]`.
* **Do not leave unverified studies in canonical folders:** `index --verify` checks that every canonical study has a valid `outputs/score.json`.
* **Keep `score_study.py` deterministic:** Sort dict keys and sets and use `json.dumps(..., sort_keys=True)` so every `PYTHONHASHSEED` produces the same bytes.
