# study-folio Specification

Single pure-stdlib verifier (`scripts/ledger.py`). It locks inputs, checks determinism, and indexes studies.

## 1. Folder layout

You only author `study.json` and `score_study.py` per study (plus `topic.json` once per topic). `ledger.py` generates the lockfile, report, and index.

```text
<experiments-root>/
  TOPICS_INDEX.md                  # [auto-generated] by `ledger.py index`
  scratch/                         # [optional] unverified exploration (ignored by index)
  <topic-slug>/
    topic.json                     # [you write] lightweight topic metadata (once per topic)
    TOPIC.md                       # [optional] topic overview and multi-study notes
    LINEAGE.md                     # [auto-generated] optional 1-hop graph (`--emit-topic-lineage`)
    <NN>-<study-slug>/             # e.g., 01-single-pass-hybrid/
      study.json                   # [you write] question, determinism seeds, optional arms/gates
      score_study.py               # [you write] pure-stdlib deterministic scorer
      run_study.py                 # [optional] local experiment runner (pinned by freeze if present)
      manifest.lock.json           # [auto-generated] by `freeze`, updated by `verify`
      STUDY.md                     # [optional] freeform narrative
      inputs/                      # [optional] frozen data files pinned by `freeze`
      outputs/
        raw_*.json                 # [optional] per-item raw outputs from your experiment runner
        score.json                 # [auto-generated] emitted by `score_study.py`, validated by `verify`
        RESULTS.md                 # [auto-generated] read-only summary report
```

**Names:** Ledger docs use `UPPERCASE.md` (`TOPIC.md`, `STUDY.md`, `RESULTS.md`). Scripts and JSON use `lower_case`. Topic and study slugs accept lowercase letters, digits, `.`, `_`, and `-` (`kebab-case` or `snake_case`), with `<NN>-` before study slugs. `study-folio` rejects symlinks anywhere inside a study directory.

## 2. Minimal schemas (strict)

### `topic.json`

```json
{
  "schema_version": "0.1",
  "topic": "<topic-slug>",
  "status": "ACTIVE",
  "track": "eval",
  "promoted_artifacts": []
}
```

`status`: recommended defaults are `ACTIVE`, `PAUSED`, or `CLOSED`. You can use any custom string (such as `SHIPPED`, `ARCHIVED`, or `CLOSED_PROMOTED`). All fields except `schema_version` and `topic` are optional. `topic` must be a valid slug matching `[a-z0-9][a-z0-9._-]*`.

### `study.json` (standalone minimal)

```json
{
  "schema_version": "0.1",
  "study_id": "<topic-slug>/01",
  "question": "Single falsifiable question?",
  "determinism": {"pythonhashseeds": [1, 2]},
  "arms": ["arm_baseline", "arm_treatment"],
  "gates": {"min_primary_score": 0.8, "min_gain_vs_baseline": 0.0}
}
```

`arms`, `gates`, `lineage`, `models`, `deviations`, and `gates.max_non_ascii_bytes` are optional. `pythonhashseeds` must contain at least 2 distinct integers in `[0, 4294967295]`. `score_study.py` takes `--study-dir <dir>` and writes `<dir>/outputs/score.json`. All JSON files must use strict RFC-8259 JSON (`study-folio` rejects `NaN` and `Infinity`).

**Optional `deviations` block (for logged post-freeze changes):**

```json
"deviations": [
  "Tightened timeout on arm_treatment after initial freeze.",
  {"file": "study.json", "reason": "Logged post-freeze threshold update."}
]
```

Each entry in `deviations` is a non-empty string or a `{"file": "...", "reason": "..."}` object.

**Optional `lineage` block (for follow-up studies):**

```json
"lineage": {
  "parent_studies": [],
  "triggered_by": [{"study": "upstream/01", "reason": "Follow-up"}],
  "consumed_artifacts": [{
    "local_path": "inputs/upstream_out.json",
    "source_study": "upstream/01",
    "source_path": "outputs/score.json",
    "sha256": "<64-hex>"
  }]
}
```

`consumed_artifacts` lists optional upstream outputs copied into `inputs/` and pinned by 64-char lowercase hex SHA-256. `index --verify` checks both the upstream source and downstream `local_path` to prove origin. Both `triggered_by` and `consumed_artifacts` entries accept an optional short `"label"` string for Mermaid edge labels (default: unlabeled for solid edges, `"artifact"` for dashed edges).

### `outputs/score.json`

```json
{
  "schema_version": "0.1",
  "study_id": "<topic-slug>/01",
  "arms": {"arm_baseline": {"n_items": 2, "primary_score": 0.5}, "arm_treatment": {"n_items": 2, "primary_score": 1.0}},
  "derived_metrics": {"baseline_arm": "arm_baseline", "best_arm": "arm_treatment", "best_primary_score": 1.0, "gain_vs_baseline": 0.5},
  "gates": {"min_gain_vs_baseline_pass": true, "min_primary_score_pass": true},
  "verdict": "PASS"
}
```

Required top-level `"verdict"`: `PASS | FAIL | PARTIAL | FALSIFIED | INCONCLUSIVE`. All other sections (`arms`, `derived_metrics`, `metrics`, `gates`) are optional unless you declare `study.json["arms"]`. In that case, `score.json["arms"]` must include every declared arm unless logged in `deviations`. `ledger.py` renders them into `outputs/RESULTS.md` when present.

## 3. CLI workflow and commands (`scripts/ledger.py` or `study-folio`)

Every command below also works with `study-folio ...` when installed from PyPI or `uvx`.

1. `python3 scripts/ledger.py init <topic-slug> <NN>-<study-slug> --question "..." [--arms a,b] [--parent <topic>/01] [--track <track>] [--root <dir>]`: Creates `topic.json` and `TOPIC.md` if missing, scaffolds `<study-dir>` with `study.json`, `STUDY.md`, `score_study.py` (using `_template/` if present, otherwise the embedded starter scorer), `inputs/`, and `outputs/`, and prints the next command.

2. `python3 scripts/ledger.py freeze <study-dir> [--strict-git] [--force]`: Hashes `inputs/`, `study.json`, `score_study.py`, optional `run_study.py`, and all local `*.py` helper modules (outside `inputs/` and `outputs/`) to create `protocol_lock` before results exist. Refuses to overwrite an existing `manifest.lock.json` or freeze after results exist unless you pass `--force` (which records `refrozen_utc` and `previous_lock_sha256`, plus `frozen_after_results` if results already existed; `outputs/RESULTS.md` reports both). Records `environment` (`git_sha`, `git_dirty`, `python_version`, `platform`) and writes `manifest.lock.json` atomically. Under `--strict-git`, fails closed if git metadata is unavailable or the working tree is dirty.

3. Run your experiment: Save per-item raw outputs to `outputs/raw_*.json` (never pre-computed averages). Compute all aggregates, denominators, and grading from scratch in `score_study.py` against `inputs/`. Fast pure-Python studies can compute directly in `score_study.py`. Note that `verify` runs `score_study.py` `1 + len(pythonhashseeds)` times in fresh isolated `/tmp` directories.

4. `python3 scripts/ledger.py verify <study-dir> [--strict-git] [--timeout SECONDS] [--check]`: Checks symlinks, `inputs/` SHA-256s, local `consumed_artifacts` pins, `protocol_lock` (including unpinned post-freeze `*.py` files), stubs, path leaks (absolute prefixes and `../` traversals), and optional `max_non_ascii_bytes`. Copies `<study-dir>` into a fresh `/tmp` directory per run (parent + every `PYTHONHASHSEED`) and executes `score_study.py` with `python -I`, a minimal allowlisted environment, and a positive `--timeout` (default `300`s). Because `-I` removes the script folder from the import path, a scorer that imports a local helper module must first run `sys.path.insert(0, str(Path(__file__).resolve().parent))`. Validates `verdict` and declared `arms`, pins `outputs/raw_*` and verified protocol hashes from the `/tmp` snapshot, and checks `RESULTS.md` against `max_non_ascii_bytes`. In default mode, writes `outputs/score.json`, `manifest.lock.json`, and `outputs/RESULTS.md` atomically. With `--check`, stays read-only and fails if any of those three committed files is missing or stale.

5. `python3 scripts/ledger.py index --root <experiments-dir> --out <experiments-dir>/TOPICS_INDEX.md --verify [--emit-topic-lineage] [--check]`: Scans canonical studies and checks `topic.json` and `study.json` schemas, duplicate topic or study IDs, verified `manifest.lock.json` (`determinism.status == "PASS"` and `outputs/score.json` matching `canonical_sha256`), verdicts, cross-study `lineage` IDs, upstream and downstream `consumed_artifacts[].sha256`, and lineage cycles. Writes `TOPICS_INDEX.md` atomically with a flat, topologically ordered Mermaid topic DAG (no `subgraph`). Above 30 studies, omit the inline study graph and use `--emit-topic-lineage`. With `--check`, stays read-only and fails if committed `TOPICS_INDEX.md` or `<topic>/LINEAGE.md` is missing or stale. `--root` must be the folder that contains the topics, not a topic or study folder.

## 4. Common `verify` failures

| Failure | Cause | Fix |
| ----- | ----- | ----- |
| Input SHA-256 / byte mismatch | File in `inputs/` edited or added after `freeze` | Re-run `ledger.py freeze --force` (pre-run) or restore original file |
| `protocol_lock` violation | `study.json`, `score_study.py`, `run_study.py`, or local `*.py` helpers edited or added post-freeze | Log a rationale string (or scoped `{"file": ..., "reason": ...}` object) in `study.json["deviations"]` |
| Determinism `FAIL` | `outputs/score.json` varies across `PYTHONHASHSEED`s | Sort dict/set iteration and use `json.dumps(..., sort_keys=True)` |
| Isolated `/tmp` run, symlink, or path-leak error | Missing `outputs/raw_*.json`, symlinks inside study dir, hardcoded `/tmp/`, `/home/`, `/Users/`, `/working_dir/`, or `../` read | Remove symlinks, run experiment arms first, and resolve all paths relative to `--study-dir` |
| Unresolved `<...>` stub or ASCII gate | Template placeholder left in JSON or `gates.max_non_ascii_bytes` exceeded | Replace all `<...>` placeholders or adjust/remove `max_non_ascii_bytes` |
| Invalid `verdict` or missing `arms` | Unrecognized `verdict` or declared `study.json["arms"]` omitted from `score.json` | Emit a valid `verdict` and all declared arms (or log a deviation) |

