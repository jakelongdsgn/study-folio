# Single-Pass Hybrid Parity (`multi-agency-override/01`)

This worked example illustrates the `study-folio` standard with 10 synthetic regulatory queries. The predictions, latencies, and model names are also synthetic, so do not cite these numbers as real model performance. `ledger.py` writes machine-verified metrics, gate verdicts, determinism hashes, and input pins to `outputs/RESULTS.md` from `outputs/score.json`.

## Question and hypotheses
- Question: On multi-agency regulatory scenarios where missing any cross-file override causes compliance failure, does `arm_hybrid_single_pass` match `arm_gold_mcp` All-of-N accuracy at `arm_prose` latency?
- H1: At least one grid cell clears all accuracy, negative-control specificity, and promotion latency gates in `study.json`, and opens Study `02` (`02-graph-corruption-stress/`).
- H0: All grid cells fail accuracy, negative-control specificity, or opt-in latency bounds.

## Qualitative findings and closeout
- Setup: Isolated workspaces per arm across 10 frozen queries (`HIPAA_FDA`, `OSHA`, `IRS`) in `inputs/queries.json` and `inputs/ground_truth.json`.
- Outcome: Grid cell `r2_h2` cleared all accuracy and negative-control gates (0.90 accuracy, 1.00 negative-control specificity) and landed in the opt-in latency band (`PARTIAL`, `branch_close_opt_in`).
- Divergent query: `Q10` (cross-agency OSHA + IRS + FDA exception chain) needed a two-hop override jump that single-hop grid cells missed. The extra latency is not specific to `Q10`: both two-hop cells are slower than their single-hop counterparts on every query.
- Re-freeze: `study.json` first declared 3 trials, but `outputs/raw_results.json` holds 1 per arm. The value was corrected to 1 and the study was re-frozen with `--force` after results existed, so `outputs/RESULTS.md` shows a warning. Gates, scorer, inputs, and raw records did not change. An earlier re-freeze happened before the example was first published, and its lock was not kept.
- Closeout: Topic closed as `CLOSED_OPT_IN` in `../topic.json`. Study `02` is not spawned.

## How to run
Run your external model runner against `inputs/queries.json` and save per-query outputs to `outputs/raw_results.json`.

## How to run `verify`
From the `skills/study-folio/` directory:
```sh
python3 scripts/ledger.py verify _example/multi-agency-override/01-single-pass-hybrid
```
