# study-folio

`study-folio` is a pure-stdlib experiment ledger and verifier for AI-accelerated research repositories. Deterministic code computes every final metric, verdict, and report. The AI does not. Requires Python 3.10+ with zero external dependencies.

## Demo: block a silent goalpost shift

From a local clone, copy the worked example to `/tmp/sf-demo` and run `verify`. Then relax one gate in `study.json` (`1.15 -> 1.30`) without a deviation entry (see [SPEC.md](https://github.com/jakelongdsgn/study-folio/blob/main/skills/study-folio/references/SPEC.md)):

```sh
$ cp -r skills/study-folio/_example/multi-agency-override/01-single-pass-hybrid /tmp/sf-demo
$ uvx study-folio verify /tmp/sf-demo
VERIFY PASS: multi-agency-override/01 | verdict=PARTIAL | determinism=PASS (6 seeds + parent -> 99acfa87db7931c8)

# Suppose an agent quietly relaxes max_latency_ratio_promote in /tmp/sf-demo/study.json from 1.15 to 1.30:
$ uvx study-folio verify /tmp/sf-demo
ERROR: protocol_lock violation: 'study.json' changed after freeze without a logged entry in study.json['deviations']
```

## Scope

- `study-folio` locks `inputs/`, `study.json`, `score_study.py`, `run_study.py`, and local `*.py` helpers before results exist. It checks determinism in fresh `/tmp` copies across `PYTHONHASHSEED` values and renders `outputs/RESULTS.md` and `TOPICS_INDEX.md` directly from JSON.
- `study-folio` is a ledger and verifier, not a compute runner. It does not schedule jobs, retry failures, or track GPU and API spend. At high volume, an external runner should write `outputs/raw_*.json` outside the agent's control.
- Use `scratch/` for rapid iteration. Then promote finalists as `arms` in one canonical study.

## Install

```sh
uvx study-folio --version
pip install study-folio
pipx install study-folio
```

## Quickstart

```sh
# 1. Scaffold a topic and study (optional: add reference files under inputs/)
uvx study-folio init --root experiments --question "Does concise prompting improve exact-match accuracy?" --arms baseline,concise prompt-ab 01-concise

# The first arm is the baseline. PASS needs the best other arm to reach min_primary_score
# and gain at least min_gain_vs_baseline (default 0.0 allows a tie). Edit both in study.json.

# 2. Freeze inputs, study.json, and score_study.py
uvx study-folio freeze experiments/prompt-ab/01-concise

# 3. Run your arms and save per-item raw records (never pre-computed averages)
cat <<'EOF' > experiments/prompt-ab/01-concise/outputs/raw_results.json
{
  "arms": {
    "baseline": [{"id": "1", "prediction": "A", "expected": "A"}],
    "concise":  [{"id": "1", "prediction": "A", "expected": "A"}]
  }
}
EOF

# 4. Run verify for determinism and RESULTS.md
uvx study-folio verify experiments/prompt-ab/01-concise

# 5. Build and check the portfolio index
uvx study-folio index --root experiments --out experiments/TOPICS_INDEX.md --verify
```

## CI and `pre-commit`

### GitHub Actions

Add PR checks in `.github/workflows/experiments.yml` with [action.yml](https://github.com/jakelongdsgn/study-folio/blob/main/action.yml):

```yaml
name: Experiments Check
on: [push, pull_request]

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: jakelongdsgn/study-folio@v0.4.0
        with:
          root: experiments
```

### `pre-commit`

Add hooks from [.pre-commit-hooks.yaml](https://github.com/jakelongdsgn/study-folio/blob/main/.pre-commit-hooks.yaml) to `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/jakelongdsgn/study-folio
    rev: v0.4.0
    hooks:
      - id: study-folio-verify
      - id: study-folio-index-verify
```

## Agent integrations

| Client | Setup | Includes |
| :--- | :--- | :--- |
| Antigravity | `git clone https://github.com/jakelongdsgn/study-folio.git && agy plugin install ./study-folio` | Skill, `PreToolUse` hook, `rules/AGENTS.md`, `study-auditor` |
| Claude Code | `/plugin marketplace add jakelongdsgn/study-folio`, then `/plugin install study-folio@study-folio` | Skill, `PreToolUse` hook (`Write`, `Edit`, `MultiEdit`, `NotebookEdit`, `Bash`), `study-auditor` |
| Codex CLI | Copy `.codex/hooks.json` and `hooks/guard_ledger.py` into your repo and set `[features] hooks = true` | `PreToolUse` deny guardrails (`Bash`, `apply_patch`) |
| Standalone skill | `npx skills add jakelongdsgn/study-folio` | Self-contained `skills/study-folio/` folder |

To try a local clone in Claude Code for one session, run `claude --plugin-dir /path/to/study-folio`.

See [guard_ledger.py](https://github.com/jakelongdsgn/study-folio/blob/main/hooks/guard_ledger.py) for hook rules and client mappings. The edit-guard hook is a workflow guardrail, not an OS-level security sandbox.

## Documentation

- [GUIDE.md](https://github.com/jakelongdsgn/study-folio/blob/main/skills/study-folio/references/GUIDE.md): Practical guide, `outputs/raw_results.json` schema, and 5-question design wizard.
- [SPEC.md](https://github.com/jakelongdsgn/study-folio/blob/main/skills/study-folio/references/SPEC.md): Strict JSON schemas, CLI reference, and failure fixes.
- [multi-agency-override](https://github.com/jakelongdsgn/study-folio/tree/main/skills/study-folio/_example/multi-agency-override): Complete verified example study.

MIT. See [LICENSE](https://github.com/jakelongdsgn/study-folio/blob/main/LICENSE).
