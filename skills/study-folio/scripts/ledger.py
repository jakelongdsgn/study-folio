#!/usr/bin/env python3
"""study-folio: Pure-stdlib CLI for experiment freezing, verification, and indexing.

Commands:
  init <topic-slug> <NN>-<study-slug> --question "..."
      Scaffolds a new topic (if needed) and study directory with starter files.

  freeze <study-dir> [--strict-git] [--force]
      Hashes inputs/, study.json, score_study.py, and local helper scripts;
      captures environment metadata; writes manifest.lock.json atomically.

  verify <study-dir> [--strict-git] [--timeout SECONDS] [--check]
      Verifies inputs/ SHA-256s, local consumed_artifacts pins, protocol_lock,
      symlinks, and path-leak/ASCII hygiene; executes score_study.py in fresh
      isolated /tmp copies across parent + PYTHONHASHSEEDs; validates verdict
      and declared arms; atomically writes score.json, manifest.lock.json,
      and outputs/RESULTS.md (or checks they match byte-for-byte with --check).

  index --root <experiments-dir> [--out <experiments-dir>/TOPICS_INDEX.md]
        [--verify] [--emit-topic-lineage] [--check]
      Scans canonical topics/studies, verifies lockfiles, determinism hashes,
      verdicts, cross-study lineage, consumed_artifacts SHA-256s, and cycles;
      emits TOPICS_INDEX.md (and optional per-topic 1-hop LINEAGE.md), or
      validates committed markdown files byte-for-byte with --check.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import heapq
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeGuard

__version__ = "0.4.0"
SCHEMA_VERSION = "0.1"
VALID_VERDICTS: frozenset[str] = frozenset({"PASS", "FAIL", "PARTIAL", "FALSIFIED", "INCONCLUSIVE"})
RESERVED_TOPIC_SLUGS: frozenset[str] = frozenset({"scratch", "_standards", "_template", "_example"})

ABS_PATH_LEAK_RE = re.compile(r"(?:/working_dir/|/tmp/|/Users/|/home/)")
PARENT_TRAVERSAL_RE = re.compile(r"(?:^|[\s\"'(,=])(?:\.\./|\.\.\\)")
SAFE_FOLDER_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]*\Z")
STUDY_DIR_RE = re.compile(r"\A\d{2,}-[a-z0-9][a-z0-9._-]*\Z")
STUDY_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]*/\d{2,}\Z")
HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")

MAX_PYTHONHASHSEED = (1 << 32) - 1
DEFAULT_SCORER_TIMEOUT_S = 300
HELPER_TIMEOUT_S = 15
INLINE_STUDY_GRAPH_MAX_NODES = 30
LARGE_STUDY_WARNING_BYTES = 100 * 1024 * 1024

TEMPLATE_STUBS: tuple[str, ...] = (
    "<topic-slug>",
    "<study-slug>",
    "<track>",
    "<single falsifiable research question>",
    "<64-hex>",
)

TOPIC_CLASS_DEFS: tuple[str, ...] = (
    "    classDef promoted fill:#e6f4ea,stroke:#1e8e3e,stroke-width:1.5px,color:#137333",
    "    classDef killed fill:#fce8e6,stroke:#d93025,stroke-width:1.5px,color:#a50e0e",
    "    classDef active fill:#e8f0fe,stroke:#1a73e8,stroke-width:1.5px,color:#174ea6",
    "    classDef paused fill:#f1f3f4,stroke:#5f6368,stroke-width:1.5px,color:#3c4043",
)

EdgeStyle = Literal["solid", "dashed"]


@dataclass(frozen=True, slots=True)
class GitInfo:
    """Git repository state captured for a study directory."""

    sha: str
    dirty: bool
    ok: bool
    error: str = ""


@dataclass(frozen=True, slots=True)
class LineageEdge:
    """Directed lineage relationship between two studies or two topics."""

    src: str
    dst: str
    style: EdgeStyle
    label: str = ""


@dataclass(frozen=True, slots=True)
class UpstreamRef:
    """Single upstream reference extracted from a study's lineage block."""

    study_id: str
    kind: str
    label: str = ""


@dataclass(slots=True)
class StudyRecord:
    """Parsed metadata and documents for one canonical study directory."""

    study_id: str
    topic: str
    topic_folder: str
    folder: str
    path: Path
    study_doc: dict[str, Any] | None
    lock_doc: dict[str, Any] | None
    score_doc: dict[str, Any] | None
    verdict: Any
    lineage: dict[str, Any]


@dataclass(slots=True)
class TopicRecord:
    """Parsed metadata for one canonical topic directory."""

    topic: str
    folder: str
    path: Path
    status: str
    track: str
    study_count: int
    studies: list[str]
    study_ids: list[str]
    promoted_artifacts: list[str]
    meta_doc: dict[str, Any] | None = None


@dataclass(slots=True)
class PortfolioScan:
    """Complete result of scanning an experiments root directory."""

    topics: list[TopicRecord] = field(default_factory=list)
    study_registry: dict[str, StudyRecord] = field(default_factory=dict)
    advisories: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


STARTER_SCORER_TEMPLATE = '''#!/usr/bin/env python3
"""Minimal domain-agnostic starter scorer for study-folio (pure stdlib).

Expects per-item raw records in outputs/raw_results.json (never pre-computed averages):
  {
    "arms": {
      "arm_baseline": [{"id": "item-1", "prediction": "A", "expected": "A"}, ...],
      "arm_treatment": [{"id": "item-1", "prediction": "A", "expected": "A"}, ...]
    }
  }
If inputs/ground_truth.json exists ({"entries": [{"id": "...", "expected": "..."}]}),
expected labels and item completeness are checked against the frozen ground truth.

The first arm in study.json["arms"] is the baseline. PASS requires the best other arm to
reach gates.min_primary_score and to beat the baseline by at least
gates.min_gain_vs_baseline (0.0 means "at least as good as the baseline").
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=True) + "\\n").encode("utf-8")


def score_study(study_dir: Path, study: dict[str, Any]) -> dict[str, Any]:
    raw_path = study_dir / "outputs" / "raw_results.json"
    if not raw_path.is_file():
        raise FileNotFoundError(
            "Missing outputs/raw_results.json -- run your experiment arms before calling verify."
        )

    gt_map: dict[str, Any] | None = None
    gt_path = study_dir / "inputs" / "ground_truth.json"
    if gt_path.is_file():
        gt_doc = load_json(gt_path)
        gt_map = {str(e["id"]): e["expected"] for e in gt_doc.get("entries", [])}
        if not gt_map:
            raise ValueError("inputs/ground_truth.json has 0 entries.")

    min_score = float(study.get("gates", {}).get("min_primary_score", 0.8))
    arms_raw = load_json(raw_path).get("arms", {})
    if not isinstance(arms_raw, dict) or not arms_raw:
        raise ValueError("outputs/raw_results.json['arms'] must be a non-empty object.")

    declared_arms = [str(a) for a in study.get("arms") or []]
    baseline_arm = declared_arms[0] if len(declared_arms) > 1 else None
    if baseline_arm is not None and baseline_arm not in arms_raw:
        raise ValueError(f"Baseline arm '{baseline_arm}' is missing from outputs/raw_results.json['arms'].")

    arms_scores: dict[str, dict[str, Any]] = {}
    counts: set[int] = set()
    for arm_name in sorted(arms_raw.keys()):
        records = arms_raw[arm_name]
        if not isinstance(records, list) or not records:
            raise ValueError(
                f"Arm '{arm_name}' must contain a non-empty list of per-item records (not pre-averaged metrics)."
            )
        record_ids = [str(r["id"]) for r in records if "id" in r]
        if len(record_ids) != len(set(record_ids)):
            raise ValueError(f"Arm '{arm_name}' contains duplicate item IDs.")
        if gt_map is not None:
            seen_ids = {str(r["id"]) for r in records}
            if seen_ids != set(gt_map.keys()):
                raise ValueError(
                    f"Arm '{arm_name}' item IDs do not match frozen inputs/ground_truth.json "
                    f"({len(seen_ids)} vs {len(gt_map)})."
                )
            item_scores = [1.0 if r.get("prediction") == gt_map[str(r["id"])] else 0.0 for r in records]
        else:
            item_scores = [
                float(r["score"]) if "score" in r else (1.0 if r.get("prediction") == r.get("expected") else 0.0)
                for r in records
            ]
        counts.add(len(item_scores))
        arms_scores[arm_name] = {
            "n_items": len(item_scores),
            "primary_score": round(sum(item_scores) / len(item_scores), 4),
        }

    if len(counts) != 1:
        raise ValueError(f"Mismatched item counts across arms: {sorted(counts)}")

    candidates = sorted(a for a in arms_scores if a != baseline_arm)
    if not candidates:
        raise ValueError("outputs/raw_results.json['arms'] has no arm to compare with the baseline.")
    best_arm = max(
        candidates,
        key=lambda k: arms_scores[k]["primary_score"],
    )
    best_score = arms_scores[best_arm]["primary_score"]
    derived: dict[str, Any] = {"best_arm": best_arm, "best_primary_score": best_score}
    gates = {"min_primary_score_pass": best_score >= min_score}
    if baseline_arm is not None:
        min_gain = float(study.get("gates", {}).get("min_gain_vs_baseline", 0.0))
        gain = round(best_score - arms_scores[baseline_arm]["primary_score"], 4)
        derived["baseline_arm"] = baseline_arm
        derived["gain_vs_baseline"] = gain
        gates["min_gain_vs_baseline_pass"] = gain >= min_gain

    return {
        "schema_version": study["schema_version"],
        "study_id": study["study_id"],
        "arms": arms_scores,
        "derived_metrics": derived,
        "gates": gates,
        "verdict": "PASS" if all(gates.values()) else "FAIL",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Domain-agnostic study-folio scorer.")
    parser.add_argument("--study-dir", required=True, type=Path, help="Study directory containing study.json.")
    args = parser.parse_args()

    study_dir = args.study_dir.resolve()
    payload = score_study(study_dir, load_json(study_dir / "study.json"))
    out_path = study_dir / "outputs" / "score.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json_bytes(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


# ---------------------------------------------------------------------------
# Core I/O, hashing, path containment, and formatting helpers
# ---------------------------------------------------------------------------


def is_strict_int(val: Any) -> TypeGuard[int]:
    """Return True if val is an int and not a bool."""
    return isinstance(val, int) and not isinstance(val, bool)


def _reject_json_constant(token: str) -> Any:
    """Reject non-RFC-8259 JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-standard JSON constant not allowed: {token!r}")


def parse_json_bytes(data: bytes) -> Any:
    """Decode UTF-8 bytes and parse strict RFC-8259 JSON."""
    return json.loads(data.decode("utf-8"), parse_constant=_reject_json_constant)


def load_json(path: Path) -> Any:
    """Read and parse a strict JSON file."""
    return parse_json_bytes(path.read_bytes())


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload to deterministic, ASCII-only, RFC-8259 JSON bytes."""
    rendered = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    return rendered.encode("utf-8")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to path, refusing symlinked targets and preserving readable permissions."""
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlinked target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = stat.S_IMODE(path.stat().st_mode) if (os.name == "posix" and path.exists()) else 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        if os.name == "posix":
            os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to path, refusing symlinked targets."""
    atomic_write_bytes(path, text.encode("utf-8"))


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def file_size_and_sha256(path: Path, chunk_size: int = 1024 * 1024) -> tuple[int, str]:
    """Compute file byte size and SHA-256 digest in a single streaming pass."""
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            total += len(chunk)
            hasher.update(chunk)
    return total, hasher.hexdigest()


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 digest of a file."""
    return file_size_and_sha256(path)[1]


def count_non_ascii_bytes(data: bytes) -> int:
    """Count bytes with value > 127."""
    return sum(1 for b in data if b > 127)


def safe_resolve_within(base: Path, rel: Any) -> Path | None:
    """Resolve a relative path strictly inside base, rejecting escapes and symlinks."""
    if not isinstance(rel, str) or not rel.strip():
        return None
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        return None
    base_resolved = base.resolve()
    candidate = base_resolved
    for part in rel_path.parts:
        candidate = candidate / part
        if candidate.is_symlink():
            return None
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_resolved):
        return None
    return resolved


def find_symlinks(root: Path) -> list[str]:
    """Return sorted relative POSIX paths of all symlinks under root (without following them)."""
    symlinks: list[str] = []
    if root.is_symlink():
        return ["."]
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for name in list(dirnames):
            full = dp / name
            if full.is_symlink():
                symlinks.append(full.relative_to(root).as_posix())
                dirnames.remove(name)
        for name in filenames:
            full = dp / name
            if full.is_symlink():
                symlinks.append(full.relative_to(root).as_posix())
    return sorted(symlinks)


def get_git_info(study_dir: Path, timeout: int = HELPER_TIMEOUT_S) -> GitInfo:
    """Capture current git HEAD SHA and dirty status with explicit error reporting."""
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=study_dir,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        ).strip()
        dirty_out = subprocess.check_output(
            ["git", "status", "--porcelain"],
            cwd=study_dir,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        ).strip()
        if not sha:
            return GitInfo(sha="untracked-local", dirty=False, ok=False, error="empty git HEAD")
        return GitInfo(sha=sha, dirty=bool(dirty_out), ok=True)
    except (subprocess.SubprocessError, OSError) as exc:
        return GitInfo(sha="untracked-local", dirty=False, ok=False, error=str(exc))


def list_input_files(study_dir: Path) -> list[Path]:
    """List regular non-hidden files under inputs/ in deterministic POSIX order."""
    inputs_dir = study_dir / "inputs"
    if not inputs_dir.is_dir() or inputs_dir.is_symlink():
        return []
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(inputs_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "__pycache__")
        dp = Path(dirpath)
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = dp / fname
            if fpath.is_file() and not fpath.is_symlink():
                files.append(fpath)
    return sorted(files, key=lambda p: p.relative_to(study_dir).as_posix())


def list_protocol_files(study_dir: Path) -> list[Path]:
    """List study.json, score_study.py, optional run_study.py, and all local *.py helpers."""
    candidates: dict[str, Path] = {}
    for fixed in ("study.json", "score_study.py", "run_study.py"):
        fpath = study_dir / fixed
        if fpath.is_file() and not fpath.is_symlink():
            candidates[fixed] = fpath
    for dirpath, dirnames, filenames in os.walk(study_dir, followlinks=False):
        dp = Path(dirpath)
        if dp == study_dir:
            dirnames[:] = sorted(
                d for d in dirnames if d not in ("inputs", "outputs", "__pycache__") and not d.startswith(".")
            )
        else:
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.endswith(".py") or fname.startswith("."):
                continue
            fpath = dp / fname
            if fpath.is_file() and not fpath.is_symlink():
                rel = fpath.relative_to(study_dir).as_posix()
                candidates[rel] = fpath
    return [candidates[k] for k in sorted(candidates.keys())]


def build_isolated_env(seed: int | None = None) -> dict[str, str]:
    """Construct a minimal allowlisted environment for isolated scorer execution."""
    env: dict[str, str] = {}
    for key in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "TMPDIR", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    if seed is not None:
        env["PYTHONHASHSEED"] = str(seed)
    return env


def escape_md_cell(text: str) -> str:
    """Sanitize a string for safe inclusion in a Markdown table cell."""
    return text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "/")


def escape_mermaid_label(text: str) -> str:
    """Sanitize a string for safe inclusion inside a Mermaid quoted node or edge label."""
    cleaned = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("```", "'")
    cleaned = cleaned.replace('"', "'").replace("|", "/").replace("[", "(").replace("]", ")")
    return cleaned.strip()


def format_cell(val: Any, *, bool_as_pass_fail: bool = True) -> str:
    """Format a scalar value for Markdown tables."""
    if isinstance(val, bool):
        if bool_as_pass_fail:
            return "PASS" if val else "FAIL"
        return "true" if val else "false"
    if isinstance(val, float):
        return f"{val:.4f}"
    if val is None:
        return "-"
    return escape_md_cell(str(val))


def relative_hint_path(path: Path) -> Path:
    """Format a resolved path relative to CWD when possible for clean CLI hints."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(Path.cwd().resolve())
    except ValueError:
        return resolved


def ledger_cli_hint() -> str:
    """Return the invoked ledger.py path (quoted if needed) for Next: hints."""
    raw = sys.argv[0] if sys.argv and sys.argv[0] else ""
    path_str = raw if (raw and Path(raw).name == "ledger.py") else str(relative_hint_path(Path(__file__)))
    return f'"{path_str}"' if " " in path_str else path_str


def ledger_cli_cmd() -> str:
    """Return the CLI command prefix ('study-folio' or 'python3 <ledger.py>')."""
    raw = sys.argv[0] if sys.argv and sys.argv[0] else ""
    if raw:
        p = Path(raw)
        if p.stem.lower() in {"study-folio", "study-folio-precommit"}:
            return "study-folio"
        if p.name == "__main__.py" and __package__ == "study_folio":
            return "study-folio"
    return f"python3 {ledger_cli_hint()}"


# ---------------------------------------------------------------------------
# Schema validation & stub scanning
# ---------------------------------------------------------------------------


def validate_topic_schema(meta: Any, label: str = "topic.json") -> list[str]:
    """Validate topic.json against SPEC.md requirements."""
    errors: list[str] = []
    if not isinstance(meta, dict):
        return [f"{label} must be a JSON object"]
    if meta.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"{label}['schema_version'] must be {SCHEMA_VERSION!r} (got {meta.get('schema_version')!r})"
        )
    topic = meta.get("topic")
    if not isinstance(topic, str) or not SAFE_FOLDER_RE.match(topic):
        errors.append(f"{label}['topic'] must be a valid slug matching {SAFE_FOLDER_RE.pattern}")
    if "status" in meta and (not isinstance(meta["status"], str) or not meta["status"].strip()):
        errors.append(f"{label}['status'] must be a non-empty string when present")
    if "track" in meta and (not isinstance(meta["track"], str) or not meta["track"].strip()):
        errors.append(f"{label}['track'] must be a non-empty string when present")
    if "promoted_artifacts" in meta:
        prom = meta["promoted_artifacts"]
        if not isinstance(prom, list) or not all(isinstance(x, str) for x in prom):
            errors.append(f"{label}['promoted_artifacts'] must be a list of strings when present")
    return errors


def _validate_lineage_block(lineage: Any) -> list[str]:
    """Validate optional study.json['lineage'] structure."""
    errors: list[str] = []
    if not isinstance(lineage, dict):
        return ["study.json['lineage'] must be an object when present"]

    for key in ("parent_studies", "triggered_by", "consumed_artifacts"):
        if key in lineage and not isinstance(lineage[key], list):
            errors.append(f"study.json['lineage']['{key}'] must be a list")

    parent_studies = lineage.get("parent_studies")
    if isinstance(parent_studies, list):
        for idx, item in enumerate(parent_studies):
            if not isinstance(item, str) or not item.strip():
                errors.append(f"study.json['lineage']['parent_studies'][{idx}] must be a non-empty string")

    triggered_by = lineage.get("triggered_by")
    if isinstance(triggered_by, list):
        for idx, item in enumerate(triggered_by):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("study"), str)
                or not item["study"].strip()
                or not isinstance(item.get("reason"), str)
                or not item["reason"].strip()
            ):
                errors.append(
                    f"study.json['lineage']['triggered_by'][{idx}] must have non-empty string 'study' and 'reason'"
                )
            elif "label" in item and item["label"] is not None and not isinstance(item["label"], str):
                errors.append(f"study.json['lineage']['triggered_by'][{idx}]['label'] must be a string")

    consumed_artifacts = lineage.get("consumed_artifacts")
    if not isinstance(consumed_artifacts, list):
        return errors
    for idx, item in enumerate(consumed_artifacts):
        if not isinstance(item, dict):
            errors.append(f"study.json['lineage']['consumed_artifacts'][{idx}] must be an object")
            continue
        for field_name in ("local_path", "source_study", "source_path", "sha256"):
            val = item.get(field_name)
            if not isinstance(val, str) or not val.strip():
                errors.append(
                    f"study.json['lineage']['consumed_artifacts'][{idx}] missing non-empty '{field_name}'"
                )
        sha = item.get("sha256")
        if isinstance(sha, str) and sha.strip() and not HEX64_RE.match(sha) and "<64-hex>" not in sha:
            errors.append(
                f"study.json['lineage']['consumed_artifacts'][{idx}]['sha256'] must be 64 lowercase hex chars"
            )
        if "label" in item and item["label"] is not None and not isinstance(item["label"], str):
            errors.append(f"study.json['lineage']['consumed_artifacts'][{idx}]['label'] must be a string")
    return errors


def _validate_deviations(devs: Any) -> list[str]:
    """Validate study.json['deviations'] entries without coercing None to 'None'."""
    if not isinstance(devs, list):
        return ["study.json['deviations'] must be a list when present"]
    errors: list[str] = []
    for idx, dev in enumerate(devs):
        if isinstance(dev, str):
            if not dev.strip():
                errors.append(f"study.json['deviations'][{idx}] must not be empty")
        elif isinstance(dev, dict):
            reason = dev.get("reason") if "reason" in dev else dev.get("description")
            if not isinstance(reason, str) or not reason.strip():
                errors.append(f"study.json['deviations'][{idx}] must have a non-empty string 'reason'")
        else:
            errors.append(f"study.json['deviations'][{idx}] must be a string or object")
    return errors


def validate_study_schema(study: Any) -> list[str]:
    """Validate study.json against SPEC.md schema and type invariants."""
    errors: list[str] = []
    if not isinstance(study, dict):
        return ["study.json must be a JSON object"]

    if study.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"study.json['schema_version'] must be {SCHEMA_VERSION!r} (got {study.get('schema_version')!r})"
        )

    study_id = study.get("study_id")
    if not isinstance(study_id, str) or not study_id.strip():
        errors.append("study.json['study_id'] must be a non-empty string")
    elif not contains_template_stub(study_id) and not STUDY_ID_RE.match(study_id):
        errors.append(f"study.json['study_id'] must match {STUDY_ID_RE.pattern} (got {study_id!r})")

    question = study.get("question")
    if not isinstance(question, str) or not question.strip():
        errors.append("study.json['question'] must be a non-empty string")

    if "lineage" in study:
        errors.extend(_validate_lineage_block(study["lineage"]))

    det = study.get("determinism")
    if not isinstance(det, dict):
        errors.append("study.json['determinism'] must be an object")
    else:
        seeds = det.get("pythonhashseeds")
        if not isinstance(seeds, list) or len(seeds) < 2:
            errors.append("study.json['determinism']['pythonhashseeds'] must be a list of at least 2 seeds")
        else:
            invalid_seeds = [s for s in seeds if not is_strict_int(s) or not (0 <= s <= MAX_PYTHONHASHSEED)]
            if invalid_seeds:
                errors.append(
                    "study.json['determinism']['pythonhashseeds'] must contain integers in [0, 4294967295]"
                )
            elif len(set(seeds)) < 2:
                errors.append(
                    "study.json['determinism']['pythonhashseeds'] must contain at least 2 distinct seeds"
                )

    if "arms" in study:
        arms = study["arms"]
        if isinstance(arms, list):
            if not arms or not all(isinstance(a, str) and a.strip() for a in arms):
                errors.append("study.json['arms'] list must contain non-empty strings")
            elif len(set(arms)) != len(arms):
                errors.append("study.json['arms'] list must not contain duplicate arm names")
        elif isinstance(arms, dict):
            if not arms:
                errors.append("study.json['arms'] object must not be empty")
        else:
            errors.append("study.json['arms'] must be a non-empty list or object when present")

    if "gates" in study:
        gates = study["gates"]
        if not isinstance(gates, dict):
            errors.append("study.json['gates'] must be an object when present")
        elif "max_non_ascii_bytes" in gates and gates["max_non_ascii_bytes"] is not None:
            mna = gates["max_non_ascii_bytes"]
            if not is_strict_int(mna) or mna < 0:
                errors.append("study.json['gates']['max_non_ascii_bytes'] must be a non-negative integer")

    if "models" in study and not isinstance(study["models"], list):
        errors.append("study.json['models'] must be a list when present")

    if "deviations" in study:
        errors.extend(_validate_deviations(study["deviations"]))

    return errors


def contains_template_stub(text: str) -> bool:
    """Return True if any unresolved template stub placeholder appears in text."""
    return any(stub in text for stub in TEMPLATE_STUBS)


def check_stubs_in_value(value: Any, prefix: str = "") -> list[str]:
    """Recursively scan JSON structures or strings for unresolved template stubs."""
    hits: list[str] = []
    if isinstance(value, str):
        if contains_template_stub(value):
            hits.append(f"Unresolved template stub at {prefix or 'root'}: {value!r}")
    elif isinstance(value, dict):
        for k, v in value.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(k, str) and contains_template_stub(k):
                hits.append(f"Unresolved template stub in key {sub!r}")
            hits.extend(check_stubs_in_value(v, sub))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            hits.extend(check_stubs_in_value(item, f"{prefix}[{idx}]"))
    return hits


def deviation_covers_file(deviations: list[Any], rel: str, actual_sha: str) -> bool:
    """Return True if logged deviations authorize a post-freeze edit to rel."""
    for dev in deviations:
        if isinstance(dev, str) and dev.strip():
            return True
        if isinstance(dev, dict):
            if "file" not in dev and "omitted_arms" not in dev:
                return True
            target_file = dev.get("file")
            if target_file == rel:
                pinned_sha = dev.get("sha256")
                if pinned_sha is None or pinned_sha == actual_sha:
                    return True
    return False


def deviation_covers_missing_arms(deviations: list[Any], missing_arms: list[str]) -> bool:
    """Return True if logged deviations authorize omitting missing_arms from score.json."""
    missing_set = set(missing_arms)
    for dev in deviations:
        if isinstance(dev, str) and dev.strip():
            return True
        if isinstance(dev, dict):
            if "omitted_arms" not in dev and "file" not in dev:
                return True
            omitted = dev.get("omitted_arms")
            if isinstance(omitted, list) and missing_set.issubset({str(a) for a in omitted}):
                return True
    return False


# ---------------------------------------------------------------------------
# Command: init
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    """Scaffold a new topic (if needed) and study directory with starter files."""
    topic_slug = args.topic_slug.strip()
    study_dir_name = args.study_dir_name.strip()
    if not SAFE_FOLDER_RE.match(topic_slug) or topic_slug in RESERVED_TOPIC_SLUGS:
        sys.stderr.write(
            f"ERROR: Invalid topic slug {topic_slug!r} "
            f"(must match {SAFE_FOLDER_RE.pattern} and not be reserved)\n"
        )
        return 2
    if not STUDY_DIR_RE.match(study_dir_name):
        sys.stderr.write(
            f"ERROR: Invalid study folder {study_dir_name!r} "
            f"(must match {STUDY_DIR_RE.pattern}, e.g., 01-button-color)\n"
        )
        return 2

    question = args.question.strip()
    if not question:
        sys.stderr.write("ERROR: --question must be non-empty\n")
        return 2

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    if not arms or len(set(arms)) != len(arms):
        sys.stderr.write("ERROR: --arms must be a non-empty comma-separated list of unique arm names\n")
        return 2

    parents: list[str] = []
    for raw_parent in args.parent or []:
        ps = raw_parent.strip()
        if not STUDY_ID_RE.match(ps):
            sys.stderr.write(
                f"ERROR: Invalid --parent study ID {raw_parent!r} (expected '<topic-slug>/<NN>')\n"
            )
            return 2
        parents.append(ps)

    root_dir = args.root
    topic_dir = root_dir / topic_slug
    study_dir = topic_dir / study_dir_name
    if study_dir.exists():
        sys.stderr.write(f"ERROR: Study directory already exists: {study_dir}\n")
        return 1

    nn = study_dir_name.split("-", 1)[0]
    study_id = f"{topic_slug}/{nn}"

    (study_dir / "inputs").mkdir(parents=True, exist_ok=True)
    (study_dir / "outputs").mkdir(parents=True, exist_ok=True)

    topic_json_path = topic_dir / "topic.json"
    created_topic = False
    if not topic_json_path.exists():
        topic_payload = {
            "schema_version": SCHEMA_VERSION,
            "topic": topic_slug,
            "status": "ACTIVE",
            "track": args.track.strip() or "eval",
            "promoted_artifacts": [],
        }
        atomic_write_bytes(topic_json_path, canonical_json_bytes(topic_payload))
        created_topic = True

    topic_md_path = topic_dir / "TOPIC.md"
    if not topic_md_path.exists():
        atomic_write_text(
            topic_md_path,
            f"# Topic overview: {topic_slug}\n\n"
            "## Problem statement\n"
            "Describe the shared research goal or capability that groups these studies.\n\n"
            "## Study map\n"
            f"- `{study_dir_name}/`: {question}\n\n"
            "## Cross-study takeaways\n"
            "Summarize what changed across studies and why the topic reached its current status in `topic.json`.\n",
        )

    study_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "study_id": study_id,
        "question": question,
        "determinism": {"pythonhashseeds": [1, 2]},
        "arms": arms,
        "gates": {"min_primary_score": 0.8},
    }
    if len(arms) > 1:
        study_payload["gates"]["min_gain_vs_baseline"] = 0.0
    if parents:
        study_payload["lineage"] = {
            "parent_studies": parents,
            "triggered_by": [],
            "consumed_artifacts": [],
        }
    atomic_write_bytes(study_dir / "study.json", canonical_json_bytes(study_payload))

    template_scorer = Path(__file__).resolve().parent.parent / "_template" / "01-study-slug" / "score_study.py"
    scorer_dest = study_dir / "score_study.py"
    if template_scorer.is_file():
        atomic_write_bytes(scorer_dest, template_scorer.read_bytes())
    else:
        atomic_write_text(scorer_dest, STARTER_SCORER_TEMPLATE)

    cli_hint = ledger_cli_cmd()
    try:
        study_hint = study_dir.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        study_hint = f"{topic_slug}/{study_dir_name}"
    atomic_write_text(
        study_dir / "STUDY.md",
        f"# Study narrative: {study_id}\n\n"
        "## Question and hypothesis\n"
        f"{question}\n\n"
        "## Setup and notes\n"
        "Describe the dataset, arm setup, and qualitative findings here.\n\n"
        "## How to run\n"
        "Document the command or local `run_study.py` used to produce `outputs/raw_results.json`.\n\n"
        "## How to run `verify`\n"
        f"Run `{cli_hint} verify {study_hint}`. "
        "Machine-verified metrics, gate outcomes, pinned hashes, and logged protocol deviations "
        "live in `outputs/RESULTS.md`.\n",
    )

    print(
        f"Initialized {study_id} at {study_dir} "
        f"(topic.json {'created' if created_topic else 'kept'})"
    )
    print(
        f"Next: add any inputs/ files and edit study.json gates if needed, "
        f"then run: {cli_hint} freeze {study_dir}"
    )
    return 0


# ---------------------------------------------------------------------------
# Command: freeze
# ---------------------------------------------------------------------------


def _existing_result_artifacts(study_dir: Path) -> list[str]:
    """Return existing outputs/raw_* or outputs/score.json relative paths."""
    outputs_dir = study_dir / "outputs"
    if not outputs_dir.is_dir():
        return []
    found: list[str] = []
    if (outputs_dir / "score.json").is_file():
        found.append("outputs/score.json")
    for rp in sorted(outputs_dir.glob("raw_*")):
        if rp.is_file():
            found.append(f"outputs/{rp.name}")
    return found


def _lock_records_results(lock_path: Path) -> bool:
    """Return True if a lockfile shows that results existed before it is replaced."""
    try:
        lock = load_json(lock_path)
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    return isinstance(lock, dict) and bool(lock.get("frozen_after_results") or lock.get("verified_hashes"))


def cmd_freeze(args: argparse.Namespace) -> int:
    """Hash inputs/ and protocol files into manifest.lock.json."""
    study_dir = args.study_dir.resolve()
    study_path = study_dir / "study.json"
    score_path = study_dir / "score_study.py"
    lock_path = study_dir / "manifest.lock.json"

    if not study_dir.is_dir():
        sys.stderr.write(f"ERROR: Study directory does not exist: {study_dir}\n")
        return 1
    if not study_path.is_file():
        sys.stderr.write(f"ERROR: Missing study.json in {study_dir}\n")
        return 1
    if not score_path.is_file():
        sys.stderr.write(f"ERROR: Missing score_study.py in {study_dir}\n")
        return 1

    symlinks = find_symlinks(study_dir)
    if symlinks:
        sys.stderr.write(f"ERROR: Symlinks are not permitted in study directory: {symlinks}\n")
        return 1

    force = bool(getattr(args, "force", False))
    previous_lock_sha: str | None = None
    previous_lock_had_results = False
    if lock_path.is_file():
        if not force:
            sys.stderr.write(
                "ERROR: manifest.lock.json already exists; refusing to overwrite protocol_lock "
                "(pass --force only for intentional pre-result re-freeze)\n"
            )
            return 1
        previous_lock_sha = sha256_file(lock_path)
        previous_lock_had_results = _lock_records_results(lock_path)

    existing_results = _existing_result_artifacts(study_dir)
    if existing_results and not force:
        sys.stderr.write(
            f"ERROR: Refusing to freeze after results already exist ({existing_results}); "
            "pass --force only if you are intentionally resetting a study\n"
        )
        return 1

    try:
        study = load_json(study_path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        sys.stderr.write(f"ERROR: Failed to parse study.json: {exc}\n")
        return 1

    schema_errors = validate_study_schema(study)
    if schema_errors:
        for err in schema_errors:
            sys.stderr.write(f"ERROR: {err}\n")
        return 1

    git_info = get_git_info(study_dir)
    if getattr(args, "strict_git", False):
        if not git_info.ok:
            sys.stderr.write(
                f"ERROR: --strict-git rejected freeze because git metadata is unavailable ({git_info.error})\n"
            )
            return 1
        if git_info.dirty:
            sys.stderr.write("ERROR: --strict-git rejected freeze because git working tree is dirty\n")
            return 1

    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    inputs_entries = [
        {
            "path": fpath.relative_to(study_dir).as_posix(),
            "bytes": fsize,
            "sha256": fsha,
        }
        for fpath in list_input_files(study_dir)
        for fsize, fsha in (file_size_and_sha256(fpath),)
    ]

    protocol_hashes = {
        fpath.relative_to(study_dir).as_posix(): sha256_file(fpath)
        for fpath in list_protocol_files(study_dir)
    }

    lock_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "study_id": study["study_id"],
        "frozen_utc": now_utc,
        "environment": {
            "git_sha": git_info.sha,
            "git_dirty": git_info.dirty,
            "platform": platform.platform(),
            "python_version": platform.python_version(),
        },
        "inputs": inputs_entries,
        "protocol_lock": {
            "locked_utc": now_utc,
            "locked_git_sha": git_info.sha,
            "hashes": protocol_hashes,
        },
        "determinism": {
            "status": "PENDING",
            "pythonhashseeds": list(study["determinism"]["pythonhashseeds"]),
            "unique_sha256_count": 0,
            "canonical_sha256": None,
            "parent_sha256": None,
            "per_seed_sha256": {},
        },
    }
    if previous_lock_sha is not None:
        lock_payload["refrozen_utc"] = now_utc
        lock_payload["previous_lock_sha256"] = previous_lock_sha
    if existing_results or previous_lock_had_results:
        lock_payload["frozen_after_results"] = True

    atomic_write_bytes(lock_path, canonical_json_bytes(lock_payload))
    print(
        f"Froze {lock_path.name} for {study['study_id']} "
        f"({len(inputs_entries)} input file(s), {len(protocol_hashes)} protocol file(s) pinned)"
    )
    print(
        f"Next: run your experiment (write outputs/raw_*.json), "
        f"then run: {ledger_cli_cmd()} verify {args.study_dir}"
    )
    return 0


# ---------------------------------------------------------------------------
# Verification helpers & RESULTS.md rendering
# ---------------------------------------------------------------------------


def detect_score_cli_mode(score_script: Path, work_dir: Path, timeout: int = HELPER_TIMEOUT_S) -> str:
    """Detect whether score_study.py accepts --study-dir or legacy --study/--out."""
    try:
        res = subprocess.run(
            [sys.executable, "-I", str(score_script), "--help"],
            cwd=work_dir,
            env=build_isolated_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "study-dir"
    help_text = (res.stdout or "") + (res.stderr or "")
    if res.returncode == 0 and re.search(r"--study-dir(?:\s|,|=|$)", help_text):
        return "study-dir"
    if res.returncode == 0 and re.search(r"--study(?:\s|,|=|$)", help_text) and re.search(
        r"--out(?:\s|,|=|$)", help_text
    ):
        return "study-out"
    return "study-dir"


def build_score_cmd(score_script: Path, tmp_study: Path, mode: str) -> list[str]:
    """Build isolated Python invocation command for score_study.py."""
    if mode == "study-dir":
        return [sys.executable, "-I", str(score_script), "--study-dir", str(tmp_study)]
    return [
        sys.executable,
        "-I",
        str(score_script),
        "--study",
        str(tmp_study / "study.json"),
        "--out",
        str(tmp_study / "outputs" / "score.json"),
    ]


def _run_scorer_once(
    study_dir: Path,
    parent_tmp: Path,
    run_label: str,
    mode: str,
    timeout: int,
    seed: int | None = None,
) -> tuple[bytes | None, str | None]:
    """Copy study_dir to a fresh /tmp subdir, run score_study.py once, and return output bytes or error."""
    tmp_study = parent_tmp / run_label / study_dir.name
    shutil.copytree(
        study_dir,
        tmp_study,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__", ".*"),
    )
    tmp_score_script = tmp_study / "score_study.py"
    tmp_out_path = tmp_study / "outputs" / "score.json"
    tmp_out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out_path.unlink(missing_ok=True)

    cmd = build_score_cmd(tmp_score_script, tmp_study, mode)
    try:
        res = subprocess.run(
            cmd,
            cwd=tmp_study,
            env=build_isolated_env(seed),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        seed_note = f" under PYTHONHASHSEED={seed}" if seed is not None else ""
        return None, f"score_study.py timed out after {timeout}s{seed_note}"

    if res.returncode != 0:
        seed_note = f" under PYTHONHASHSEED={seed}" if seed is not None else " in isolated /tmp run"
        detail = res.stderr or res.stdout
        return None, f"score_study.py failed{seed_note} (exit {res.returncode}):\n{detail}"

    if tmp_out_path.is_symlink():
        return None, "score_study.py created outputs/score.json as a symlink, which is forbidden"
    if not tmp_out_path.is_file():
        seed_note = f" under PYTHONHASHSEED={seed}" if seed is not None else ""
        return None, f"score_study.py did not produce outputs/score.json{seed_note}"

    return tmp_out_path.read_bytes(), None


def _render_arms_section(score: dict[str, Any]) -> list[str]:
    """Render the ## Arms Markdown table when scalar arm metrics are present."""
    arms_data = score.get("arms")
    if not isinstance(arms_data, dict) or not arms_data:
        return []
    scalar_keys: list[str] = []
    seen_keys: set[str] = set()
    for arm_val in arms_data.values():
        if isinstance(arm_val, dict):
            for k, v in arm_val.items():
                if not isinstance(v, (dict, list)) and k not in seen_keys:
                    seen_keys.add(k)
                    scalar_keys.append(k)
    if not scalar_keys:
        return []

    lines = ["", "## Arms", ""]
    headers = ["Arm"] + [escape_md_cell(str(k)) for k in scalar_keys]
    aligns = [":---"] + ["---:" for _ in scalar_keys]
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(aligns) + " |")
    for arm_name in sorted(arms_data.keys()):
        arm_val = arms_data[arm_name]
        if not isinstance(arm_val, dict):
            continue
        row = [f"`{escape_md_cell(str(arm_name))}`"] + [format_cell(arm_val.get(k)) for k in scalar_keys]
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _render_metrics_sections(score: dict[str, Any]) -> list[str]:
    """Render ## Derived Metrics and ## Metrics tables when scalar entries exist."""
    lines: list[str] = []
    for metric_key, heading in (("derived_metrics", "Derived Metrics"), ("metrics", "Metrics")):
        mdata = score.get(metric_key)
        if not isinstance(mdata, dict):
            continue
        scalar_rows = [(k, mdata[k]) for k in sorted(mdata.keys()) if not isinstance(mdata[k], (dict, list))]
        if not scalar_rows:
            continue
        lines += ["", f"## {heading}", "", "| Metric | Value |", "| :--- | ---: |"]
        for k, v in scalar_rows:
            lines.append(f"| `{escape_md_cell(str(k))}` | {format_cell(v)} |")
    return lines


def _render_gates_section(study: dict[str, Any], score: dict[str, Any]) -> list[str]:
    """Render the ## Gates table with thresholds formatted as literal values."""
    gates_data = score.get("gates")
    if not isinstance(gates_data, dict) or not gates_data:
        return []
    study_gates = study.get("gates", {}) if isinstance(study.get("gates"), dict) else {}
    lines = ["", "## Gates", "", "| Gate | Result | Threshold (`study.json`) |", "| :--- | :--- | ---: |"]
    for gk in sorted(gates_data.keys()):
        gval = gates_data[gk]
        base_key = gk[:-5] if gk.endswith("_pass") else gk
        thresh = study_gates.get(base_key, study_gates.get(gk))
        thresh_str = format_cell(thresh, bool_as_pass_fail=False) if thresh is not None else "-"
        lines.append(f"| `{escape_md_cell(str(gk))}` | `{format_cell(gval)}` | {thresh_str} |")
    return lines


def _render_hashes_section(lock: dict[str, Any], score_sha: str) -> list[str]:
    """Render the ## Pinned Hashes table."""
    prot_hashes = lock.get("protocol_lock", {}).get("hashes", {})
    ver_hashes = lock.get("verified_hashes", {})
    ver_prot = ver_hashes.get("protocol", {}) if isinstance(ver_hashes, dict) else {}
    ver_raw = ver_hashes.get("raw_outputs", []) if isinstance(ver_hashes, dict) else []

    lines = ["", "## Pinned Hashes", "", "| File | SHA-256 (prefix) |", "| :--- | :--- |"]
    for rel in sorted(set(prot_hashes.keys()) | set(ver_prot.keys())):
        locked_h = prot_hashes.get(rel)
        actual_h = ver_prot.get(rel)
        safe_rel = escape_md_cell(str(rel))
        if locked_h and actual_h and locked_h != actual_h:
            lines.append(
                f"| `{safe_rel}` (MODIFIED post-freeze) | `{str(locked_h)[:16]}` -> `{str(actual_h)[:16]}` |"
            )
        elif not locked_h and actual_h:
            lines.append(f"| `{safe_rel}` (ADDED post-freeze) | `{str(actual_h)[:16]}` |")
        else:
            shown_h = actual_h or locked_h or ""
            lines.append(f"| `{safe_rel}` (protocol_lock) | `{str(shown_h)[:16]}` |")

    for inp in lock.get("inputs", []):
        if isinstance(inp, dict):
            path_s = escape_md_cell(str(inp.get("path", "")))
            size_s = inp.get("bytes", "?")
            sha_s = str(inp.get("sha256", ""))[:16]
            lines.append(f"| `{path_s}` ({size_s} B) | `{sha_s}` |")
    for ro in ver_raw:
        if isinstance(ro, dict):
            path_s = escape_md_cell(str(ro.get("path", "")))
            size_s = ro.get("bytes", "?")
            sha_s = str(ro.get("sha256", ""))[:16]
            lines.append(f"| `{path_s}` ({size_s} B, raw) | `{sha_s}` |")
    lines.append(f"| `outputs/score.json` | `{score_sha[:16]}` |")
    return lines


def render_results_md(
    study: dict[str, Any],
    lock: dict[str, Any],
    score: dict[str, Any],
    score_sha: str,
) -> str:
    """Render deterministic, read-only outputs/RESULTS.md directly from JSON."""
    study_id = escape_md_cell(str(study["study_id"]))
    verdict = escape_md_cell(str(score["verdict"]))
    question = escape_md_cell(str(study["question"]))
    det = lock.get("determinism", {})
    env = lock.get("environment", {})

    lines: list[str] = [
        f"# Results: `{study_id}`",
        "<!-- AUTO-GENERATED by scripts/ledger.py verify; DO NOT EDIT -->",
        "",
        f"- **Verdict:** **{verdict}**",
        f"- **Question:** {question}",
        f"- **Determinism:** `{det.get('status', 'UNKNOWN')}` "
        f"(`{det.get('unique_sha256_count', 0)}` unique hash across "
        f"`{len(det.get('pythonhashseeds', []))}` seeds + parent; "
        f"`outputs/score.json` SHA-256 `{score_sha[:16]}`)",
        f"- **Environment:** Python `{env.get('python_version', 'unknown')}`, "
        f"`{env.get('platform', 'unknown')}`, git `{env.get('git_sha', 'unknown')}` "
        f"(dirty=`{env.get('git_dirty', False)}`)",
    ]
    if env.get("git_dirty"):
        lines.append("- **Warning:** Git working tree was dirty at freeze time (`git_dirty=True`).")
    if lock.get("previous_lock_sha256"):
        lines.append(
            f"- **Re-frozen:** `{escape_md_cell(str(lock.get('refrozen_utc', 'unknown')))}` with `--force` "
            f"(previous lock SHA-256 `{escape_md_cell(str(lock['previous_lock_sha256'])[:16])}`)"
        )
    if lock.get("frozen_after_results"):
        lines.append("- **Warning:** The protocol was frozen with `--force` after results already existed.")
    if "triggered_branch" in score:
        lines.append(f"- **Triggered Branch:** `{escape_md_cell(str(score['triggered_branch']))}`")

    lines.extend(_render_arms_section(score))
    lines.extend(_render_metrics_sections(score))
    lines.extend(_render_gates_section(study, score))
    lines.extend(_render_hashes_section(lock, score_sha))

    deviations = study.get("deviations") or []
    if deviations:
        lines += ["", "## Protocol Deviations", ""]
        for idx, dev in enumerate(deviations, start=1):
            if isinstance(dev, dict):
                text = str(dev.get("reason", dev.get("description", json.dumps(dev, sort_keys=True))))
            else:
                text = str(dev)
            lines.append(f"{idx}. {escape_md_cell(text)}")

    lines.append("")
    return "\n".join(lines)


def _verify_pinned_inputs(
    study_dir: Path, lock: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Verify all pinned inputs/ files and detect unpinned files."""
    errors: list[str] = []
    pinned_inputs = lock.get("inputs")
    if not isinstance(pinned_inputs, list):
        return {}, ["manifest.lock.json['inputs'] must be a list"]

    pinned_by_path: dict[str, dict[str, Any]] = {}
    inputs_root = study_dir / "inputs"
    for idx, item in enumerate(pinned_inputs):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
            errors.append(f"manifest.lock.json['inputs'][{idx}] contains invalid entry")
            continue
        rel = item["path"]
        target = safe_resolve_within(study_dir, rel)
        if target is None or not target.is_relative_to(inputs_root.resolve()):
            errors.append(f"Invalid or escaping pinned input path: {rel!r}")
            continue
        pinned_by_path[rel] = item
        if not target.is_file():
            errors.append(f"Missing pinned input: {rel}")
            continue

        actual_bytes, actual_sha = file_size_and_sha256(target)
        expected_bytes = item.get("bytes")
        expected_sha = item.get("sha256")
        if not is_strict_int(expected_bytes) or expected_bytes < 0:
            errors.append(f"manifest.lock.json['inputs'][{idx}]['bytes'] must be a non-negative integer")
        elif actual_bytes != expected_bytes:
            errors.append(f"Byte mismatch for {rel}: lock={expected_bytes}, actual={actual_bytes}")
        if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha):
            errors.append(f"manifest.lock.json['inputs'][{idx}]['sha256'] must be 64 lowercase hex chars")
        elif actual_sha != expected_sha:
            errors.append(
                f"SHA-256 mismatch for {rel}: lock={expected_sha[:12]}, actual={actual_sha[:12]}"
            )

    for fpath in list_input_files(study_dir):
        rel = fpath.relative_to(study_dir).as_posix()
        if rel not in pinned_by_path:
            errors.append(f"Unpinned file in inputs/: {rel} (run `ledger.py freeze`)")

    return pinned_by_path, errors


def _verify_protocol_lock(study_dir: Path, study: dict[str, Any], lock: dict[str, Any]) -> list[str]:
    """Verify protocol_lock hashes and detect unpinned post-freeze Python files."""
    errors: list[str] = []
    prot_lock = lock.get("protocol_lock")
    if not isinstance(prot_lock, dict) or not isinstance(prot_lock.get("hashes"), dict):
        return ["manifest.lock.json['protocol_lock']['hashes'] is missing"]

    hashes = prot_lock["hashes"]
    deviations = study.get("deviations") or []
    for req_locked in ("study.json", "score_study.py"):
        if req_locked not in hashes:
            errors.append(f"manifest.lock.json['protocol_lock']['hashes'] missing '{req_locked}'")

    for locked_rel in sorted(hashes.keys()):
        target = safe_resolve_within(study_dir, locked_rel)
        if target is None:
            errors.append(f"Invalid or escaping protocol_lock path: {locked_rel!r}")
            continue
        if not target.is_file():
            errors.append(f"Missing locked file: {locked_rel}")
            continue
        actual_sha = sha256_file(target)
        expected_sha = hashes[locked_rel]
        if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha):
            errors.append(f"Invalid protocol_lock hash for '{locked_rel}'")
            continue
        if actual_sha != expected_sha and not deviation_covers_file(deviations, locked_rel, actual_sha):
            errors.append(
                f"protocol_lock violation: '{locked_rel}' changed after freeze without a logged entry "
                "in study.json['deviations']"
            )

    for live_path in list_protocol_files(study_dir):
        rel = live_path.relative_to(study_dir).as_posix()
        if rel not in hashes:
            actual_sha = sha256_file(live_path)
            if not deviation_covers_file(deviations, rel, actual_sha):
                errors.append(
                    f"protocol_lock violation: unpinned file '{rel}' added after freeze without a logged "
                    "entry in study.json['deviations']"
                )
    return errors


def _verify_hygiene(study_dir: Path, study: dict[str, Any]) -> list[str]:
    """Check for hardcoded path leaks, parent traversals, and non-ASCII byte caps."""
    errors: list[str] = []
    gates = study.get("gates", {}) if isinstance(study.get("gates"), dict) else {}
    max_non_ascii = gates.get("max_non_ascii_bytes")

    scan_paths: list[Path] = list(list_protocol_files(study_dir))
    for extra in (
        study_dir / "manifest.lock.json",
        study_dir / "STUDY.md",
        study_dir.parent / "topic.json",
        study_dir.parent / "TOPIC.md",
    ):
        if extra.is_file() and extra not in scan_paths:
            scan_paths.append(extra)

    for path in scan_paths:
        if not path.is_file() or path.is_symlink():
            continue
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        rel_label = path.relative_to(study_dir).as_posix() if path.is_relative_to(study_dir) else path.name
        if path.suffix == ".py" or path.name in ("study.json", "manifest.lock.json"):
            if ABS_PATH_LEAK_RE.search(text):
                errors.append(f"Hardcoded absolute path leak detected in {rel_label}")
            if PARENT_TRAVERSAL_RE.search(text):
                errors.append(f"Relative parent traversal ('../') path leak detected in {rel_label}")
        if max_non_ascii is not None and is_strict_int(max_non_ascii):
            non_ascii = count_non_ascii_bytes(raw)
            if non_ascii > max_non_ascii:
                errors.append(f"Non-ASCII bytes in {rel_label}: {non_ascii} > {max_non_ascii}")
    return errors


def verify_study_files(study_dir: Path, study: dict[str, Any], lock: dict[str, Any]) -> list[str]:
    """Validate lockfile metadata, stubs, pinned inputs, consumed artifacts, protocol_lock, and hygiene."""
    errors: list[str] = []
    if not isinstance(lock, dict):
        return ["manifest.lock.json must be a JSON object"]

    symlinks = find_symlinks(study_dir)
    if symlinks:
        errors.append(f"Symlinks are not permitted in study directory: {symlinks}")

    if lock.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"manifest.lock.json['schema_version'] must be {SCHEMA_VERSION!r} (got {lock.get('schema_version')!r})"
        )
    if lock.get("study_id") != study.get("study_id"):
        errors.append(
            f"study_id mismatch: study.json={study.get('study_id')!r}, "
            f"manifest.lock.json={lock.get('study_id')!r}"
        )

    errors.extend(check_stubs_in_value(study, "study.json"))
    errors.extend(check_stubs_in_value(lock, "manifest.lock.json"))
    for opt_path, opt_label in (
        (study_dir.parent / "topic.json", "topic.json"),
        (study_dir.parent / "TOPIC.md", "TOPIC.md"),
        (study_dir / "STUDY.md", "STUDY.md"),
        (study_dir / "run_study.py", "run_study.py"),
    ):
        if opt_path.is_file():
            errors.extend(check_stubs_in_value(opt_path.read_text(encoding="utf-8", errors="replace"), opt_label))

    env = lock.get("environment")
    if not isinstance(env, dict):
        errors.append("manifest.lock.json['environment'] must be an object")
    else:
        for req in ("git_sha", "python_version", "platform"):
            if not isinstance(env.get(req), str) or not env[req].strip():
                errors.append(f"manifest.lock.json['environment']['{req}'] must be a non-empty string")
        if not isinstance(env.get("git_dirty"), bool):
            errors.append("manifest.lock.json['environment']['git_dirty'] must be a boolean")

    pinned_by_path, input_errors = _verify_pinned_inputs(study_dir, lock)
    errors.extend(input_errors)

    consumed = study.get("lineage", {}).get("consumed_artifacts", []) or []
    for idx, entry in enumerate(consumed):
        if not isinstance(entry, dict):
            continue
        local_path = entry.get("local_path", "")
        consumed_sha = entry.get("sha256", "")
        if local_path not in pinned_by_path:
            errors.append(
                f"lineage.consumed_artifacts[{idx}] local_path '{local_path}' "
                "is not pinned in manifest.lock.json['inputs']"
            )
        else:
            art_sha = str(pinned_by_path[local_path].get("sha256", ""))
            if consumed_sha != art_sha:
                errors.append(
                    f"lineage.consumed_artifacts[{idx}] SHA-256 mismatch for '{local_path}': "
                    f"consumed={str(consumed_sha)[:12]}, lock={art_sha[:12]}"
                )

    errors.extend(_verify_protocol_lock(study_dir, study, lock))
    errors.extend(_verify_hygiene(study_dir, study))
    return errors


# ---------------------------------------------------------------------------
# Command: verify
# ---------------------------------------------------------------------------


def _validate_score_document(study: dict[str, Any], score_doc: Any) -> list[str]:
    """Validate outputs/score.json verdict, study_id, and declared arms coverage."""
    if not isinstance(score_doc, dict):
        return ["outputs/score.json must be a JSON object"]

    errors: list[str] = []
    verdict = score_doc.get("verdict")
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        errors.append(
            f"outputs/score.json has missing or invalid top-level 'verdict' "
            f"({verdict!r}; expected one of {sorted(VALID_VERDICTS)})"
        )
    if "study_id" in score_doc and score_doc["study_id"] != study["study_id"]:
        errors.append(
            f"outputs/score.json['study_id'] ({score_doc['study_id']!r}) != "
            f"study.json['study_id'] ({study['study_id']!r})"
        )

    declared_arms_raw = study.get("arms")
    if declared_arms_raw:
        if isinstance(declared_arms_raw, list):
            expected_arms = [str(a) for a in declared_arms_raw]
        elif isinstance(declared_arms_raw, dict):
            expected_arms = [str(k) for k in declared_arms_raw.keys()]
        else:
            expected_arms = []
        score_arms = score_doc.get("arms")
        deviations = study.get("deviations") or []
        if not isinstance(score_arms, dict):
            if not deviation_covers_missing_arms(deviations, expected_arms):
                errors.append(
                    "outputs/score.json['arms'] is missing or not an object while study.json declares arms "
                    f"{expected_arms} (log a reason in study.json['deviations'] if intentionally omitted)"
                )
        else:
            missing_arms = [a for a in expected_arms if a not in score_arms]
            if missing_arms and not deviation_covers_missing_arms(deviations, missing_arms):
                errors.append(
                    f"outputs/score.json['arms'] is missing declared arm(s) from study.json: "
                    f"{missing_arms} (log a reason in study.json['deviations'] if intentionally omitted)"
                )
    return errors


def _snapshot_verified_hashes(snapshot_dir: Path) -> dict[str, Any]:
    """Hash protocol files and outputs/raw_* from the verified /tmp snapshot (avoiding TOCTOU)."""
    verified_protocol = {
        fpath.relative_to(snapshot_dir).as_posix(): sha256_file(fpath)
        for fpath in list_protocol_files(snapshot_dir)
    }
    verified_raw_outputs: list[dict[str, Any]] = []
    outputs_dir = snapshot_dir / "outputs"
    if outputs_dir.is_dir():
        for rp in sorted(outputs_dir.glob("raw_*")):
            if rp.is_file() and not rp.is_symlink():
                r_size, r_sha = file_size_and_sha256(rp)
                verified_raw_outputs.append(
                    {"path": f"outputs/{rp.name}", "bytes": r_size, "sha256": r_sha}
                )
    return {"protocol": verified_protocol, "raw_outputs": verified_raw_outputs}


def cmd_verify(args: argparse.Namespace) -> int:
    """Verify hashes, protocol_lock, isolated determinism, and atomically write RESULTS.md."""
    study_dir = args.study_dir.resolve()
    study_path = study_dir / "study.json"
    lock_path = study_dir / "manifest.lock.json"
    score_script = study_dir / "score_study.py"

    for req_path, label in (
        (study_path, "study.json"),
        (lock_path, "manifest.lock.json"),
        (score_script, "score_study.py"),
    ):
        if not req_path.is_file():
            sys.stderr.write(f"ERROR: Missing required file {label} in {study_dir}\n")
            return 1

    try:
        study = load_json(study_path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        sys.stderr.write(f"ERROR: Failed to parse study.json: {exc}\n")
        return 1

    try:
        lock = load_json(lock_path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        sys.stderr.write(f"ERROR: Failed to parse manifest.lock.json: {exc}\n")
        return 1

    errors = validate_study_schema(study)
    if not errors:
        errors.extend(verify_study_files(study_dir, study, lock))
    if errors:
        for err in errors:
            sys.stderr.write(f"ERROR: {err}\n")
        return 1

    if getattr(args, "strict_git", False):
        git_info = get_git_info(study_dir)
        locked_sha = lock.get("environment", {}).get("git_sha")
        locked_dirty = bool(lock.get("environment", {}).get("git_dirty", False))
        if not git_info.ok or locked_sha == "untracked-local":
            detail = git_info.error or "untracked-local"
            sys.stderr.write(
                f"ERROR: --strict-git rejected verify because git metadata is unavailable ({detail})\n"
            )
            return 1
        if git_info.dirty or locked_dirty:
            sys.stderr.write("ERROR: --strict-git rejected verify because git working tree is dirty\n")
            return 1

    total_study_bytes = sum(
        p.stat().st_size
        for p in study_dir.rglob("*")
        if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts
    )
    if total_study_bytes > LARGE_STUDY_WARNING_BYTES:
        sys.stderr.write(
            f"WARNING: study directory is {total_study_bytes / (1024 * 1024):.1f} MB (> 100 MB); "
            "consider keeping large blobs outside study-folio.\n"
        )

    check_only = bool(getattr(args, "check", False))
    timeout_s = int(getattr(args, "timeout", DEFAULT_SCORER_TIMEOUT_S))
    if timeout_s <= 0:
        sys.stderr.write(f"ERROR: --timeout must be a positive integer (got {timeout_s})\n")
        return 2
    seeds: list[int] = study["determinism"]["pythonhashseeds"]

    with tempfile.TemporaryDirectory(prefix="study_folio_verify_") as td:
        td_path = Path(td)
        probe_study = td_path / "probe" / study_dir.name
        shutil.copytree(
            study_dir,
            probe_study,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", ".*"),
        )
        verified_hashes = _snapshot_verified_hashes(probe_study)
        mode = detect_score_cli_mode(probe_study / "score_study.py", probe_study)

        parent_bytes, parent_err = _run_scorer_once(study_dir, td_path, "run_parent", mode, timeout_s)
        if parent_err is not None or parent_bytes is None:
            sys.stderr.write(f"ERROR: {parent_err}\n")
            return 1
        parent_sha = sha256_bytes(parent_bytes)

        per_seed_sha: dict[str, str] = {}
        for idx, seed in enumerate(seeds):
            seed_bytes, seed_err = _run_scorer_once(
                study_dir, td_path, f"run_seed_{idx}_{seed}", mode, timeout_s, seed=seed
            )
            if seed_err is not None or seed_bytes is None:
                sys.stderr.write(f"ERROR: {seed_err}\n")
                return 1
            per_seed_sha[str(seed)] = sha256_bytes(seed_bytes)

    unique_hashes = sorted(set(per_seed_sha.values()) | {parent_sha})
    det_pass = len(unique_hashes) == 1
    lock["determinism"] = {
        "status": "PASS" if det_pass else "FAIL",
        "pythonhashseeds": list(seeds),
        "unique_sha256_count": len(unique_hashes),
        "canonical_sha256": unique_hashes[0] if det_pass else None,
        "parent_sha256": parent_sha,
        "per_seed_sha256": per_seed_sha,
    }

    if not det_pass:
        if not check_only:
            atomic_write_bytes(lock_path, canonical_json_bytes(lock))
        sys.stderr.write(
            f"ERROR: Determinism verification FAILED: {len(unique_hashes)} unique hashes across PYTHONHASHSEEDs.\n"
        )
        return 1

    try:
        score_doc = parse_json_bytes(parent_bytes)
    except (UnicodeDecodeError, ValueError) as exc:
        sys.stderr.write(f"ERROR: outputs/score.json is not valid JSON: {exc}\n")
        return 1

    score_errors = _validate_score_document(study, score_doc)
    if score_errors:
        for err in score_errors:
            sys.stderr.write(f"ERROR: {err}\n")
        return 1

    lock["verified_hashes"] = verified_hashes

    # Render and validate RESULTS.md BEFORE writing any verified artifact to disk
    results_md = render_results_md(study, lock, score_doc, parent_sha)
    results_bytes = results_md.encode("utf-8")
    gates = study.get("gates", {}) if isinstance(study.get("gates"), dict) else {}
    max_non_ascii = gates.get("max_non_ascii_bytes")
    if max_non_ascii is not None and is_strict_int(max_non_ascii):
        non_ascii = count_non_ascii_bytes(results_bytes)
        if non_ascii > max_non_ascii:
            sys.stderr.write(
                f"ERROR: Generated outputs/RESULTS.md non-ASCII bytes: {non_ascii} > {max_non_ascii}\n"
            )
            return 1

    lock_bytes = canonical_json_bytes(lock)
    if check_only:
        expected_files = (
            (study_dir / "outputs" / "score.json", parent_bytes, "outputs/score.json"),
            (lock_path, lock_bytes, "manifest.lock.json"),
            (study_dir / "outputs" / "RESULTS.md", results_bytes, "outputs/RESULTS.md"),
        )
        check_errors: list[str] = []
        for target_path, expected_bytes, rel_label in expected_files:
            if not target_path.is_file() or target_path.is_symlink():
                check_errors.append(
                    f"--check failed: {rel_label} is missing or out of date "
                    "(re-run verify and commit updated outputs)"
                )
                continue
            try:
                actual_bytes = target_path.read_bytes()
            except OSError as exc:
                check_errors.append(f"--check failed: unable to read {rel_label}: {exc}")
                continue
            if actual_bytes != expected_bytes:
                check_errors.append(
                    f"--check failed: {rel_label} is missing or out of date "
                    "(re-run verify and commit updated outputs)"
                )
        if check_errors:
            for err in check_errors:
                sys.stderr.write(f"ERROR: {err}\n")
            return 1
        verdict = score_doc["verdict"]
        print(
            f"VERIFY CHECK PASS: {study['study_id']} | verdict={verdict} | "
            f"determinism=PASS ({len(seeds)} seeds + parent -> {parent_sha[:16]})"
        )
        return 0

    real_out_dir = study_dir / "outputs"
    real_out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(real_out_dir / "score.json", parent_bytes)
    atomic_write_bytes(lock_path, lock_bytes)
    atomic_write_bytes(real_out_dir / "RESULTS.md", results_bytes)

    verdict = score_doc["verdict"]
    print(
        f"VERIFY PASS: {study['study_id']} | verdict={verdict} | "
        f"determinism=PASS ({len(seeds)} seeds + parent -> {parent_sha[:16]})"
    )
    root_hint = relative_hint_path(study_dir.parent.parent)
    out_hint = root_hint / "TOPICS_INDEX.md"
    print(
        f"Next: review {args.study_dir / 'outputs' / 'RESULTS.md'}, then update index: "
        f"{ledger_cli_cmd()} index --root {root_hint} --out {out_hint} --verify"
    )
    return 0


# ---------------------------------------------------------------------------
# Portfolio scanning, lineage graphs, verification, and index rendering
# ---------------------------------------------------------------------------


def status_class(status: str) -> str:
    """Map a topic status string to a Mermaid CSS class."""
    upper = str(status).upper()
    if upper.startswith("ACTIVE"):
        return "active"
    if "KILLED" in upper or "DROP" in upper:
        return "killed"
    if upper.startswith("CLOSED") or "PROMOT" in upper or "SHIP" in upper:
        return "promoted"
    return "paused"


def topo_sort_topics(topics: list[TopicRecord], topic_edges: list[LineageEdge]) -> list[TopicRecord]:
    """Deterministically topologically sort topics in O((V + E) log V) using heapq."""
    by_slug = {t.topic: t for t in topics}
    in_deg: dict[str, int] = {t.topic: 0 for t in topics}
    adj: dict[str, set[str]] = {t.topic: set() for t in topics}
    for edge in topic_edges:
        if edge.src in by_slug and edge.dst in by_slug and edge.dst not in adj[edge.src]:
            adj[edge.src].add(edge.dst)
            in_deg[edge.dst] += 1

    heap = [slug for slug, deg in in_deg.items() if deg == 0]
    heapq.heapify(heap)
    ordered: list[str] = []
    while heap:
        cur = heapq.heappop(heap)
        ordered.append(cur)
        for nxt in sorted(adj[cur]):
            in_deg[nxt] -= 1
            if in_deg[nxt] == 0:
                heapq.heappush(heap, nxt)

    ordered_set = set(ordered)
    remaining = sorted(slug for slug in by_slug if slug not in ordered_set)
    return [by_slug[slug] for slug in (ordered + remaining)]


def _safe_load_json(path: Path, label: str, errors: list[str]) -> Any:
    """Load JSON file if present, rejecting symlinks and recording parse errors."""
    if path.is_symlink():
        errors.append(f"Symlinked JSON file is not permitted: {label}")
        return None
    if not path.is_file():
        return None
    try:
        return load_json(path)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        errors.append(f"Failed to parse {label}: {exc}")
        return None


def scan_portfolio(root: Path) -> PortfolioScan:
    """Scan all canonical topics and studies under root."""
    result = PortfolioScan()
    seen_topics: dict[str, str] = {}

    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")) or child.name in RESERVED_TOPIC_SLUGS:
            continue
        tjson = child / "topic.json"
        if not tjson.is_file():
            continue

        if not SAFE_FOLDER_RE.match(child.name):
            result.advisories.append(f"Folder '{child.name}' is not lowercase kebab-case.")

        meta = _safe_load_json(tjson, f"{child.name}/topic.json", result.errors)
        if meta is not None:
            result.errors.extend(validate_topic_schema(meta, f"{child.name}/topic.json"))

        meta_dict = meta if isinstance(meta, dict) else {}
        topic_slug = str(meta_dict.get("topic") or child.name)
        if topic_slug in seen_topics:
            result.errors.append(
                f"Duplicate topic slug '{topic_slug}' in folders '{seen_topics[topic_slug]}' and '{child.name}'"
            )
        else:
            seen_topics[topic_slug] = child.name

        study_dirs: list[Path] = []
        for sub in sorted(child.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            if STUDY_DIR_RE.match(sub.name):
                study_dirs.append(sub)
            elif (sub / "study.json").is_file():
                result.advisories.append(
                    f"Skipping study folder '{child.name}/{sub.name}' (does not match {STUDY_DIR_RE.pattern})."
                )

        study_ids: list[str] = []
        accepted_study_folders: list[str] = []
        for sdir in study_dirs:
            rel_prefix = f"{child.name}/{sdir.name}"
            study_doc_raw = _safe_load_json(sdir / "study.json", f"{rel_prefix}/study.json", result.errors)
            lock_doc_raw = _safe_load_json(
                sdir / "manifest.lock.json", f"{rel_prefix}/manifest.lock.json", result.errors
            )
            score_doc_raw = _safe_load_json(
                sdir / "outputs" / "score.json", f"{rel_prefix}/outputs/score.json", result.errors
            )

            study_doc = study_doc_raw if isinstance(study_doc_raw, dict) else None
            if study_doc_raw is not None and study_doc is None:
                result.errors.append(f"{rel_prefix}/study.json must be a JSON object")
            lock_doc = lock_doc_raw if isinstance(lock_doc_raw, dict) else None
            if lock_doc_raw is not None and lock_doc is None:
                result.errors.append(f"{rel_prefix}/manifest.lock.json must be a JSON object")
            score_doc = score_doc_raw if isinstance(score_doc_raw, dict) else None
            if score_doc_raw is not None and score_doc is None:
                result.errors.append(f"{rel_prefix}/outputs/score.json must be a JSON object")

            raw_sid = study_doc.get("study_id") if study_doc else None
            study_id = (
                raw_sid.strip()
                if isinstance(raw_sid, str) and raw_sid.strip()
                else f"{topic_slug}/{sdir.name.split('-', 1)[0]}"
            )
            verdict = score_doc.get("verdict") if score_doc and "verdict" in score_doc else None
            lineage = (
                study_doc["lineage"]
                if study_doc and isinstance(study_doc.get("lineage"), dict)
                else {}
            )

            if study_id in result.study_registry:
                prev = result.study_registry[study_id]
                result.errors.append(
                    f"Duplicate study_id '{study_id}' found in '{prev.topic_folder}/{prev.folder}' "
                    f"and '{rel_prefix}'"
                )
                continue

            study_ids.append(study_id)
            accepted_study_folders.append(sdir.name)
            result.study_registry[study_id] = StudyRecord(
                study_id=study_id,
                topic=topic_slug,
                topic_folder=child.name,
                folder=sdir.name,
                path=sdir,
                study_doc=study_doc,
                lock_doc=lock_doc,
                score_doc=score_doc,
                verdict=verdict,
                lineage=lineage,
            )

        raw_prom = meta_dict.get("promoted_artifacts", [])
        promoted = [x for x in raw_prom if isinstance(x, str)] if isinstance(raw_prom, list) else []
        result.topics.append(
            TopicRecord(
                topic=topic_slug,
                folder=child.name,
                path=child,
                status=str(meta_dict.get("status") or "ACTIVE"),
                track=str(meta_dict.get("track") or "untagged"),
                study_count=len(study_ids),
                studies=accepted_study_folders,
                study_ids=study_ids,
                promoted_artifacts=promoted,
                meta_doc=meta_dict if meta is not None else None,
            )
        )
    return result


def extract_upstream_refs(lineage: dict[str, Any]) -> list[UpstreamRef]:
    """Extract all upstream study references from a lineage dict."""
    refs: list[UpstreamRef] = []
    parents = lineage.get("parent_studies")
    if isinstance(parents, list):
        for p in parents:
            if isinstance(p, str) and p.strip():
                refs.append(UpstreamRef(study_id=p.strip(), kind="parent_studies"))
    triggered = lineage.get("triggered_by")
    if isinstance(triggered, list):
        for item in triggered:
            if isinstance(item, dict) and isinstance(item.get("study"), str) and item["study"].strip():
                lbl = str(item.get("label") or "").strip()
                refs.append(UpstreamRef(study_id=item["study"].strip(), kind="triggered_by", label=lbl))
    consumed = lineage.get("consumed_artifacts")
    if isinstance(consumed, list):
        for item in consumed:
            if isinstance(item, dict) and isinstance(item.get("source_study"), str) and item["source_study"].strip():
                lbl = str(item.get("label") or "").strip()
                refs.append(UpstreamRef(study_id=item["source_study"].strip(), kind="consumed_artifacts", label=lbl))
    return refs


def derive_lineage_graphs(
    study_registry: dict[str, StudyRecord],
) -> tuple[list[LineageEdge], list[LineageEdge]]:
    """Derive sorted study-level and topic-level directed lineage edges."""
    study_edges: set[LineageEdge] = set()
    topic_edges: set[LineageEdge] = set()

    for study_id in sorted(study_registry.keys()):
        entry = study_registry[study_id]
        for ref in extract_upstream_refs(entry.lineage):
            if ref.study_id in study_registry:
                style: EdgeStyle = "dashed" if ref.kind == "consumed_artifacts" else "solid"
                study_edges.add(LineageEdge(src=ref.study_id, dst=study_id, style=style, label=ref.label))
                u_topic = study_registry[ref.study_id].topic
                if u_topic != entry.topic:
                    topic_edges.add(LineageEdge(src=u_topic, dst=entry.topic, style=style, label=ref.label))

    return (
        sorted(study_edges, key=lambda e: (e.src, e.dst, e.style, e.label)),
        sorted(topic_edges, key=lambda e: (e.src, e.dst, e.style, e.label)),
    )


def find_study_cycle(study_ids: list[str], study_edges: list[LineageEdge]) -> list[str] | None:
    """Detect any directed cycle among studies via iterative 3-color DFS."""
    adj: dict[str, list[str]] = {sid: [] for sid in study_ids}
    seen_edges: set[tuple[str, str]] = set()
    for edge in study_edges:
        if edge.src in adj and edge.dst in adj and (edge.src, edge.dst) not in seen_edges:
            seen_edges.add((edge.src, edge.dst))
            adj[edge.src].append(edge.dst)
    for sid in adj:
        adj[sid].sort()

    state: dict[str, int] = {sid: 0 for sid in study_ids}
    for start in sorted(study_ids):
        if state[start] != 0:
            continue
        path: list[str] = [start]
        path_pos: dict[str, int] = {start: 0}
        frames: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while frames:
            node, idx = frames[-1]
            neighbors = adj[node]
            if idx >= len(neighbors):
                frames.pop()
                path.pop()
                del path_pos[node]
                state[node] = 2
                continue
            frames[-1] = (node, idx + 1)
            nxt = neighbors[idx]
            if state[nxt] == 1:
                return path[path_pos[nxt] :] + [nxt]
            if state[nxt] == 0:
                state[nxt] = 1
                path_pos[nxt] = len(path)
                path.append(nxt)
                frames.append((nxt, 0))
    return None


def _lookup_upstream_lock_sha(upstream_lock: dict[str, Any] | None, source_path: str) -> str | None:
    """Look up pinned SHA-256 for source_path in upstream manifest.lock.json."""
    if not isinstance(upstream_lock, dict):
        return None
    inputs_list = upstream_lock.get("inputs")
    if isinstance(inputs_list, list):
        for art in inputs_list:
            if isinstance(art, dict) and art.get("path") == source_path and isinstance(art.get("sha256"), str):
                return art["sha256"]
    ver_hashes = upstream_lock.get("verified_hashes")
    if isinstance(ver_hashes, dict) and isinstance(ver_hashes.get("raw_outputs"), list):
        for ro in ver_hashes["raw_outputs"]:
            if isinstance(ro, dict) and ro.get("path") == source_path and isinstance(ro.get("sha256"), str):
                return ro["sha256"]
    if source_path == "outputs/score.json":
        det = upstream_lock.get("determinism")
        if isinstance(det, dict) and isinstance(det.get("canonical_sha256"), str):
            return det["canonical_sha256"]
    return None


def _verify_consumed_artifact(
    entry: StudyRecord,
    idx: int,
    item: Any,
    study_registry: dict[str, StudyRecord],
) -> list[str]:
    """Verify a single cross-study consumed_artifacts entry (both upstream and downstream)."""
    study_id = entry.study_id
    if not isinstance(item, dict):
        return [f"Study '{study_id}' has non-object lineage.consumed_artifacts[{idx}]"]

    source_study = item.get("source_study")
    source_path = item.get("source_path")
    local_path = item.get("local_path")
    expected_sha = item.get("sha256")
    if (
        not isinstance(local_path, str)
        or not local_path.strip()
        or not isinstance(source_study, str)
        or not source_study.strip()
        or not isinstance(source_path, str)
        or not source_path.strip()
        or not isinstance(expected_sha, str)
        or not HEX64_RE.match(expected_sha)
    ):
        return [
            f"Study '{study_id}' lineage.consumed_artifacts[{idx}] missing valid "
            "'local_path', 'source_study', 'source_path', or 64-hex 'sha256'"
        ]

    errors: list[str] = []
    local_target = safe_resolve_within(entry.path, local_path)
    if local_target is None or not local_target.is_file():
        errors.append(
            f"Study '{study_id}' consumed_artifacts[{idx}] missing or escaping local_path '{local_path}'"
        )
    else:
        local_sha = sha256_file(local_target)
        if local_sha != expected_sha:
            errors.append(
                f"Study '{study_id}' consumed_artifacts[{idx}] local_path '{local_path}' SHA-256 mismatch "
                f"(expected={expected_sha[:12]}, local={local_sha[:12]})"
            )

    if source_study not in study_registry:
        return errors

    upstream = study_registry[source_study]
    upstream_file = safe_resolve_within(upstream.path, source_path)
    if upstream_file is None:
        errors.append(
            f"Study '{study_id}' consumed_artifacts[{idx}] has invalid or escaping source_path '{source_path}'"
        )
        return errors

    lock_sha = _lookup_upstream_lock_sha(upstream.lock_doc, source_path)
    disk_sha = sha256_file(upstream_file) if upstream_file.is_file() else None

    if lock_sha is None and disk_sha is None:
        errors.append(
            f"Study '{study_id}' consumed_artifacts[{idx}] cannot locate '{source_path}' in '{source_study}'"
        )
        return errors

    if lock_sha is not None and expected_sha != lock_sha:
        errors.append(
            f"Cross-study SHA-256 mismatch in '{study_id}' for '{source_study}:{source_path}' "
            f"(downstream={expected_sha[:12]}, upstream_lock={lock_sha[:12]})"
        )
    elif disk_sha is not None and expected_sha != disk_sha:
        errors.append(
            f"Cross-study SHA-256 mismatch in '{study_id}' for '{source_study}:{source_path}' "
            f"(downstream={expected_sha[:12]}, upstream_file={disk_sha[:12]})"
        )
    return errors


def verify_portfolio(scan: PortfolioScan, study_edges: list[LineageEdge]) -> list[str]:
    """Verify all studies, lockfiles, determinism hashes, cross-study pins, and acyclicity."""
    errors = list(scan.errors)
    study_registry = scan.study_registry

    for study_id in sorted(study_registry.keys()):
        entry = study_registry[study_id]

        if entry.study_doc is None:
            errors.append(f"Study '{study_id}' is missing study.json")
        elif entry.study_doc.get("schema_version") != SCHEMA_VERSION:
            errors.append(
                f"Study '{study_id}' study.json schema_version must be {SCHEMA_VERSION!r} "
                f"(got {entry.study_doc.get('schema_version')!r})"
            )

        score_path = entry.path / "outputs" / "score.json"
        if entry.score_doc is None:
            errors.append(f"Study '{study_id}' is missing outputs/score.json")
        elif not isinstance(entry.verdict, str) or entry.verdict not in VALID_VERDICTS:
            errors.append(
                f"Study '{study_id}' has missing or invalid top-level verdict "
                f"({entry.verdict!r}; expected one of {sorted(VALID_VERDICTS)})"
            )

        # Require verified manifest.lock.json matching on-disk outputs/score.json
        if entry.lock_doc is None:
            errors.append(f"Study '{study_id}' is missing manifest.lock.json (run freeze and verify)")
        else:
            det = entry.lock_doc.get("determinism")
            if not isinstance(det, dict) or det.get("status") != "PASS":
                status = det.get("status") if isinstance(det, dict) else None
                errors.append(f"Study '{study_id}' manifest.lock.json determinism status is not PASS ({status!r})")
            elif score_path.is_symlink():
                errors.append(f"Study '{study_id}' outputs/score.json must not be a symlink")
            elif score_path.is_file():
                canonical_sha = det.get("canonical_sha256")
                actual_score_sha = sha256_file(score_path)
                if not isinstance(canonical_sha, str) or actual_score_sha != canonical_sha:
                    errors.append(
                        f"Study '{study_id}' outputs/score.json does not match manifest.lock.json "
                        f"canonical_sha256 (lock={str(canonical_sha)[:12]}, disk={actual_score_sha[:12]})"
                    )

        for ref in extract_upstream_refs(entry.lineage):
            if ref.study_id not in study_registry:
                errors.append(
                    f"Study '{study_id}' references unknown upstream study '{ref.study_id}' "
                    f"in lineage.{ref.kind}"
                )

        consumed_list = entry.lineage.get("consumed_artifacts")
        if consumed_list is not None and not isinstance(consumed_list, list):
            errors.append(f"Study '{study_id}' lineage.consumed_artifacts must be a list")
        elif isinstance(consumed_list, list):
            for idx, item in enumerate(consumed_list):
                errors.extend(_verify_consumed_artifact(entry, idx, item, study_registry))

    cycle = find_study_cycle(sorted(study_registry.keys()), study_edges)
    if cycle is not None:
        errors.append("Study-level lineage cycle detected: " + " -> ".join(cycle))

    return errors


def format_edge(src_id: str, dst_id: str, style: EdgeStyle, label: str = "") -> str:
    """Format a Mermaid flowchart edge with escaped labels."""
    safe_label = escape_mermaid_label(label)
    if style == "dashed":
        lbl = safe_label or "artifact"
        return f'    {src_id} -.->|"{lbl}"| {dst_id}'
    if safe_label:
        return f'    {src_id} -->|"{safe_label}"| {dst_id}'
    return f"    {src_id} --> {dst_id}"


def render_topic_mermaid(topics: list[TopicRecord], topic_edges: list[LineageEdge]) -> list[str]:
    """Render flat topologically ordered Mermaid topic DAG."""
    ordered_topics = topo_sort_topics(topics, topic_edges)
    lines = [
        "*Legend:* blue = `ACTIVE`, green = `CLOSED`, gray = `PAUSED`/custom "
        "(red for `*KILLED*`/`*DROPPED*`); solid = parent/trigger, dashed = consumed artifact.",
        "",
        "```mermaid",
        "flowchart TD",
    ]
    lines.extend(TOPIC_CLASS_DEFS)

    topic_id_map: dict[str, str] = {}
    for idx, t in enumerate(ordered_topics, start=1):
        nid = f"T{idx:02d}"
        topic_id_map[t.topic] = nid
        cls = status_class(t.status)
        safe_topic = escape_mermaid_label(t.topic)
        lines.append(f'    {nid}["{safe_topic} ({t.study_count})"]:::{cls}')

    edge_rank = {t.topic: idx for idx, t in enumerate(ordered_topics)}
    sorted_edges = sorted(
        topic_edges,
        key=lambda e: (edge_rank.get(e.src, 9999), edge_rank.get(e.dst, 9999), e.style, e.label),
    )
    for edge in sorted_edges:
        if edge.src in topic_id_map and edge.dst in topic_id_map:
            lines.append(format_edge(topic_id_map[edge.src], topic_id_map[edge.dst], edge.style, edge.label))
    lines.append("```")
    return lines


def _render_study_mermaid_block(
    study_ids: list[str],
    study_registry: dict[str, StudyRecord],
    edges: list[LineageEdge],
) -> list[str]:
    """Render a Mermaid flowchart LR block for a list of studies and edges."""
    lines = ["```mermaid", "flowchart LR"]
    id_map: dict[str, str] = {}
    for idx, sid in enumerate(study_ids, start=1):
        nid = f"S{idx:03d}"
        id_map[sid] = nid
        entry = study_registry[sid]
        verdict_str = escape_mermaid_label(str(entry.verdict)) if entry.verdict else "MISSING"
        safe_sid = escape_mermaid_label(sid)
        lines.append(f'    {nid}["{safe_sid} ({verdict_str})"]')
    for edge in edges:
        if edge.src in id_map and edge.dst in id_map:
            lines.append(format_edge(id_map[edge.src], id_map[edge.dst], edge.style, edge.label))
    lines.append("```")
    return lines


def render_topic_local_lineage(
    topic: TopicRecord,
    study_registry: dict[str, StudyRecord],
    study_edges: list[LineageEdge],
) -> str:
    """Render per-topic 1-hop neighborhood Mermaid graph (<topic>/LINEAGE.md)."""
    local_ids = set(topic.study_ids)
    relevant_edges = [e for e in study_edges if e.src in local_ids or e.dst in local_ids]
    visible_ids = sorted(local_ids | {e.src for e in relevant_edges} | {e.dst for e in relevant_edges})

    lines = [
        f"# Local Study Lineage: `{escape_md_cell(topic.topic)}` (Auto-Generated)",
        "",
        f"- **Topic Studies:** `{len(local_ids)}`",
        f"- **1-Hop Neighbor Studies:** `{len(visible_ids) - len(local_ids)}`",
        "",
    ]
    lines.extend(_render_study_mermaid_block(visible_ids, study_registry, relevant_edges))
    lines.append("")
    return "\n".join(lines)


def _render_topic_table(heading: str, topics: list[TopicRecord]) -> list[str]:
    """Render a Markdown table of topics (shared by Active and Closed/Paused sections)."""
    lines = [
        "",
        f"## {heading}",
        "",
        "| Topic | Track | Studies | Status | Promoted Artifacts |",
        "| :--- | :--- | ---: | :--- | :--- |",
    ]
    if not topics:
        lines.append("| *(none)* | - | 0 | - | - |")
        return lines
    for t in topics:
        prom = ", ".join(f"`{escape_md_cell(x)}`" for x in t.promoted_artifacts) or "none"
        lines.append(
            f"| `{escape_md_cell(t.folder)}/` | `{escape_md_cell(t.track)}` | {t.study_count} "
            f"| `{escape_md_cell(t.status)}` | {prom} |"
        )
    return lines


def render_index(
    topics: list[TopicRecord],
    study_registry: dict[str, StudyRecord],
    study_edges: list[LineageEdge],
    topic_edges: list[LineageEdge],
) -> str:
    """Render TOPICS_INDEX.md from scanned portfolio data."""
    active = [t for t in topics if t.status.upper().startswith("ACTIVE")]
    closed = [t for t in topics if not t.status.upper().startswith("ACTIVE")]

    lines = [
        "# Experiments Portfolio Index (Auto-Generated)",
        "",
        f"- **Total Topics:** `{len(topics)}` (`{len(active)}` active, `{len(closed)}` closed/paused)",
        f"- **Total Studies:** `{len(study_registry)}`",
    ]
    lines.extend(_render_topic_table("Active Topics", active))
    lines.extend(_render_topic_table("Closed & Paused Topics", closed))

    lines += [
        "",
        "## Canonical Studies & Verdicts",
        "",
        "| Study | Topic | Folder | Verdict | Lineage Upstream |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    sorted_studies = sorted(study_registry.keys())
    if sorted_studies:
        for sid in sorted_studies:
            entry = study_registry[sid]
            verdict_str = escape_md_cell(str(entry.verdict)) if entry.verdict else "MISSING"
            upstream_ids = sorted({r.study_id for r in extract_upstream_refs(entry.lineage)})
            upstream_str = ", ".join(f"`{escape_md_cell(u)}`" for u in upstream_ids) or "none"
            lines.append(
                f"| `{escape_md_cell(sid)}` | `{escape_md_cell(entry.topic)}` | "
                f"`{escape_md_cell(entry.folder)}/` | `{verdict_str}` | {upstream_str} |"
            )
    else:
        lines.append("| *(none)* | - | - | - | - |")

    lines += ["", "## Topic Lineage (Mermaid, Derived)", ""]
    lines.extend(render_topic_mermaid(topics, topic_edges))

    lines += ["", "## Study Lineage (Mermaid)", ""]
    if len(sorted_studies) <= INLINE_STUDY_GRAPH_MAX_NODES:
        lines.extend(_render_study_mermaid_block(sorted_studies, study_registry, study_edges))
    else:
        lines.append(
            f"Omitted inline study-level Mermaid graph ({len(sorted_studies)} studies > "
            f"{INLINE_STUDY_GRAPH_MAX_NODES} readability cap). Run with `--emit-topic-lineage` "
            "to generate per-topic 1-hop neighborhood graphs (`<topic>/LINEAGE.md`)."
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command: index & CLI entry point
# ---------------------------------------------------------------------------


def _check_generated_markdown(target: Path, expected_bytes: bytes, label: str) -> str | None:
    """Verify a committed generated markdown file exists, is not a symlink, and matches expected bytes."""
    if not target.is_file() or target.is_symlink():
        return f"--check failed: {label} is missing or out of date (re-run index and commit updated outputs)"
    try:
        actual = target.read_bytes()
    except OSError as exc:
        return f"--check failed: unable to read {label}: {exc}"
    if actual != expected_bytes:
        return f"--check failed: {label} is missing or out of date (re-run index and commit updated outputs)"
    return None


def cmd_index(args: argparse.Namespace) -> int:
    """Scan portfolio, optionally verify integrity, and emit or check TOPICS_INDEX.md / LINEAGE.md."""
    check_only = bool(getattr(args, "check", False))
    if args.out is None and not args.verify and not args.emit_topic_lineage and not check_only:
        sys.stderr.write("ERROR: --out is required unless --verify, --emit-topic-lineage, or --check is set.\n")
        return 2

    root = args.root.resolve()
    if not root.is_dir():
        sys.stderr.write(f"ERROR: Experiments root directory does not exist: {root}\n")
        return 2
    for marker, kind in (("study.json", "study"), ("topic.json", "topic")):
        if (root / marker).is_file():
            sys.stderr.write(
                f"ERROR: --root points at a {kind} directory ({root}); "
                "use the experiments root that contains the topic folders\n"
            )
            return 2

    scan = scan_portfolio(root)
    for advisory in scan.advisories:
        sys.stderr.write(f"ADVISE: {advisory}\n")

    study_edges, topic_edges = derive_lineage_graphs(scan.study_registry)

    if args.verify or check_only:
        errors = verify_portfolio(scan, study_edges)
        if errors:
            sys.stderr.write(
                "ERROR: Portfolio verification failed:\n"
                + "\n".join(f"  - {e}" for e in errors)
                + "\n"
            )
            return 1

    if check_only:
        check_errors: list[str] = []
        index_target = args.out.resolve() if args.out is not None else (root / "TOPICS_INDEX.md")
        if args.out is not None or scan.topics or index_target.exists() or index_target.is_symlink():
            expected_index = render_index(
                scan.topics, scan.study_registry, study_edges, topic_edges
            ).encode("utf-8")
            err = _check_generated_markdown(index_target, expected_index, index_target.name)
            if err:
                check_errors.append(err)

        for t in scan.topics:
            lineage_path = t.path / "LINEAGE.md"
            if args.emit_topic_lineage or lineage_path.exists() or lineage_path.is_symlink():
                expected_lin = render_topic_local_lineage(t, scan.study_registry, study_edges).encode("utf-8")
                err = _check_generated_markdown(lineage_path, expected_lin, f"{t.folder}/LINEAGE.md")
                if err:
                    check_errors.append(err)

        if check_errors:
            for err in check_errors:
                sys.stderr.write(f"ERROR: {err}\n")
            return 1

        print(
            f"Portfolio verification CHECK PASS ({len(scan.topics)} topics, {len(scan.study_registry)} studies, "
            f"{len(study_edges)} study edges, {len(topic_edges)} topic edges)"
        )
        return 0

    if args.emit_topic_lineage:
        for t in scan.topics:
            atomic_write_text(
                t.path / "LINEAGE.md",
                render_topic_local_lineage(t, scan.study_registry, study_edges),
            )

    if args.out is not None:
        atomic_write_text(
            args.out,
            render_index(scan.topics, scan.study_registry, study_edges, topic_edges),
        )
        print(
            f"Generated {args.out} ({len(scan.topics)} topics, {len(scan.study_registry)} studies, "
            f"{len(study_edges)} study edges, {len(topic_edges)} topic edges)"
        )
    elif args.verify:
        print(
            f"Portfolio verification PASS ({len(scan.topics)} topics, {len(scan.study_registry)} studies, "
            f"{len(study_edges)} study edges, {len(topic_edges)} topic edges)"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog=None,
        description="study-folio: Pure-stdlib CLI for experiment freezing, verification, and indexing.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"study-folio {__version__} (schema {SCHEMA_VERSION})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold a new topic (if needed) and study directory with starter files.")
    p_init.add_argument("topic_slug", help="Topic folder slug (e.g., checkout-ab).")
    p_init.add_argument("study_dir_name", help="Study folder name starting with digits (e.g., 01-button-color).")
    p_init.add_argument(
        "--root",
        type=Path,
        default=Path("."),
        help="Experiments root directory (default: current directory).",
    )
    p_init.add_argument("--question", required=True, help="Single falsifiable research question.")
    p_init.add_argument("--arms", default="arm_baseline,arm_treatment", help="Comma-separated arm names.")
    p_init.add_argument(
        "--parent",
        action="append",
        default=[],
        help="Optional parent study ID (e.g., topic/01). Repeatable.",
    )
    p_init.add_argument(
        "--track",
        default="eval",
        help="Topic track tag when creating a new topic.json (default: eval).",
    )
    p_init.set_defaults(func=cmd_init)

    p_freeze = sub.add_parser("freeze", help="Hash inputs/, study.json, and score_study.py into manifest.lock.json.")
    p_freeze.add_argument("study_dir", type=Path, help="Path to study directory.")
    p_freeze.add_argument("--strict-git", action="store_true", help="Fail if git working tree is dirty or unavailable.")
    p_freeze.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting an existing manifest.lock.json or post-result freeze.",
    )
    p_freeze.set_defaults(func=cmd_freeze)

    p_verify = sub.add_parser(
        "verify",
        help="Verify hashes, protocol_lock, /tmp isolation, determinism, and render RESULTS.md.",
    )
    p_verify.add_argument("study_dir", type=Path, help="Path to study directory.")
    p_verify.add_argument("--strict-git", action="store_true", help="Fail if git working tree is dirty or unavailable.")
    p_verify.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_SCORER_TIMEOUT_S,
        help=f"Per-run timeout in seconds for score_study.py (default: {DEFAULT_SCORER_TIMEOUT_S}).",
    )
    p_verify.add_argument(
        "--check",
        action="store_true",
        help="Read-only check: fail if committed score.json, manifest.lock.json, or RESULTS.md is missing or stale.",
    )
    p_verify.set_defaults(func=cmd_verify)

    p_index = sub.add_parser("index", help="Build TOPICS_INDEX.md and verify cross-study portfolio lineage.")
    p_index.add_argument("--root", required=True, type=Path, help="Experiments root directory.")
    p_index.add_argument("--out", type=Path, help="Output path for TOPICS_INDEX.md.")
    p_index.add_argument(
        "--verify",
        action="store_true",
        help="Verify lockfiles, verdicts, cross-study SHA-256s, and lineage cycles.",
    )
    p_index.add_argument("--emit-topic-lineage", action="store_true", help="Emit 1-hop <topic>/LINEAGE.md files.")
    p_index.add_argument(
        "--check",
        action="store_true",
        help="Read-only check: fail if committed TOPICS_INDEX.md or LINEAGE.md is missing or stale.",
    )
    p_index.set_defaults(func=cmd_index)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point supporting programmatic invocation via argv."""
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {"init": cmd_init, "freeze": cmd_freeze, "verify": cmd_verify, "index": cmd_index}
    handler = dispatch.get(args.command)
    if handler is None:
        raise ValueError(f"Unsupported CLI command: {args.command!r}")
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
