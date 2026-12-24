# study-folio Practical Guide

## 1. Where to start
You only write two files per study (`study.json` and `score_study.py`), plus a small `topic.json` once per topic. `ledger.py` generates `manifest.lock.json`, `outputs/RESULTS.md`, and `TOPICS_INDEX.md` for you. An A/B test, eval, or benchmark is a `Study`, and each variant (`A`/`B`, control, or treatment) is an `Arm`.

- When you explore or prototype, put files in `scratch/` and ignore the verifier until something is worth keeping.
- If you are unsure if a change belongs in a new arm, study, or topic, follow the 3-question decision tree below.
- When you are ready to run a canonical study, run `python3 scripts/ledger.py init <topic-slug> 01-<study-slug> --question "..." --arms arm_baseline,arm_treatment` (or copy `_template/`). Follow the printed `Next:` hints through `freeze` -> run experiment -> `verify` -> `index --verify`.

## 2. Where to read what

| What you want | Where it lives | Who writes it |
| :--- | :--- | :--- |
| Portfolio status and lineage | `TOPICS_INDEX.md` and `<topic>/LINEAGE.md` | `ledger.py index` |
| Topic overview and multi-study notes | `<topic>/TOPIC.md` (optional) | You |
| Study plan, setup, runner commands, and notes | `<topic>/<NN>-<study>/STUDY.md` (optional) | You |
| Verified metrics, gate verdicts, hashes, and deviations | `<topic>/<NN>-<study>/outputs/RESULTS.md` | `ledger.py verify` |
| Exact arms, thresholds, and grading logic | `study.json`, `score_study.py`, optional `run_study.py`, and local `*.py` helpers | You (locked by `freeze`) |

Read `<study>/STUDY.md` and `outputs/RESULTS.md` side by side. `STUDY.md` explains the setup and interpretation. `outputs/RESULTS.md` holds the machine-checked numbers.

## 3. Scope, fit, and audit discipline
- Best fit: Reproducible benchmarks, evals, ablations, and statistical analyses that yield a discrete verdict. Keep `score_study.py` deterministic on local files small enough to copy into `/tmp`.
- Keep outside `study-folio`: Heavy or stochastic runs (GPU training, live LLM rollouts, online A/B traffic) and multi-GB artifacts (model weights, video or audio corpora). Run those outside or track blobs in DVC or MLflow. Save per-item raw records (never pre-computed averages) into `outputs/raw_*.json`, and let `score_study.py` check completeness and compute all aggregates against `inputs/` from scratch.
- Audit habit: Do not rely on an agent's self-report. Run `python3 scripts/ledger.py verify --check <study-dir>` and `index --verify --check` yourself or in CI (or use `study-folio ...` when installed with PyPI/`uvx`). Inspect a sample of raw records in `outputs/raw_*.json` and review any `## Protocol Deviations` in `outputs/RESULTS.md`.

Minimal `outputs/raw_results.json` expected by the starter `score_study.py`:
```json
{
  "arms": {
    "arm_baseline":  [{"id": "1", "prediction": "A", "expected": "A"}],
    "arm_treatment": [{"id": "1", "prediction": "A", "expected": "A"}]
  }
}
```

Optional `inputs/ground_truth.json` for the starter `score_study.py`. When this file exists, its labels replace `expected` in the raw records, and every arm must cover each ID exactly once:
```json
{"entries": [{"id": "1", "expected": "A"}]}
```

The starter scorer treats the first arm in `study.json` as the baseline. `PASS` requires the best other arm to reach `min_primary_score` and to gain at least `min_gain_vs_baseline` over the baseline. The default `0.0` allows a tie, so set a higher value if the study must show an improvement. The worked example uses its own scorer and a different `ground_truth.json` shape.

## 4. 3-question grouping tree
```mermaid
flowchart TD
    Q1{"1. Same capability or research theme as an active topic?"}
    Q1 -->|"No"| NEW_TOPIC["Create new <topic-slug>/ with topic.json"]
    Q1 -->|"Yes"| Q2{"2. Same question & same frozen inputs as current study?"}
    Q2 -->|"Yes"| SAME_STUDY["Stay in current study: add arm or parameter grid cell in study.json"]
    Q2 -->|"No"| Q3{"3. Follow-up question (fix, ablation, stress gate) in same topic?"}
    Q3 -->|"Yes"| NEXT_STUDY["Open <NN+1>-<study-slug>/ with lineage in study.json"]
    Q3 -->|"No"| CLOSE["Update status in topic.json; open a new topic if needed"]
```

### Placement table

| Change You Are Making | Where It Belongs | Avoid |
| :--- | :--- | :--- |
| Sweeping a numeric parameter (`max_hops`, `kl_beta`) | Parameter grid inside `study.json` | New study folder |
| Adding a competing method on the **same** frozen inputs | New arm in `study.json["arms"]` | New study folder or `a/b/c` suffix |
| Running the **same** question across 5+ corpora | Multi-corpus list in **1** study's `study.json` | 10 single-corpus folders |
| Answering a **new** follow-up question in the same theme | `<NN+1>-<study-slug>/` with `study.json["lineage"]` | Reopening closed study `01` or nesting sub-studies |
| Exploring an unrelated capability or domain | New `<topic-slug>/` with its own `topic.json` | Appending to an unrelated topic |

## 5. `scratch/` vs. `canonical`
- `ledger.py index` ignores `scratch/`. Use it for quick scripts, exploratory notebooks, and discarded prototypes.
- Use `canonical` (`<topic-slug>/<NN>-<study-slug>/`) for citable claims. Every canonical study pins its inputs in `manifest.lock.json` and links upstream work in `study.json["lineage"]`. It also passes isolated `/tmp` and `PYTHONHASHSEED` checks (re-running `score_study.py` with different Python hash seeds to catch dict or set ordering bugs).
- Keep `FAIL` and `FALSIFIED` studies in `canonical` too. Do not move failed runs back to `scratch/`.
- No arbitrary study-count caps or approval bottlenecks: group studies by shared theme and update `topic.json["status"]` (`ACTIVE`, `PAUSED`, `CLOSED`, or any custom status string) when a topic ends.

## 6. Worked example
See `_example/multi-agency-override/` for a complete, verified topic and study (`01-single-pass-hybrid/`). It contains frozen `inputs/`, `study.json`, `score_study.py`, auto-generated `manifest.lock.json`, `outputs/score.json`, `outputs/RESULTS.md`, and `_example/TOPICS_INDEX.md`.

Run `verify` on it to see the full output in seconds:
```sh
python3 scripts/ledger.py verify _example/multi-agency-override/01-single-pass-hybrid
```

## 7. Experiment design wizard
Paste this prompt into your AI chat before you run `freeze`:

> Read `references/GUIDE.md` and `references/SPEC.md`. Confirm the five questions below with me for [describe your idea], and propose `study.json` gates and the `outputs/raw_results.json` schema. Wait for my approval before you create files or run `freeze`.

1. **Scope:** Does this belong in an existing topic, a new study under that topic, or a new topic?
2. **Question:** What single, falsifiable question does this study answer?
3. **Arms:** Which baseline and candidate arms should we compare on the same frozen inputs?
4. **Inputs and raw record:** Which files go in `inputs/`, and what fields must each per-item record in `outputs/raw_results.json` save?
5. **Gates and next step:** What exact thresholds in `study.json` separate `PASS`, `PARTIAL`, and `FALSIFIED`, and what happens next for each verdict?
