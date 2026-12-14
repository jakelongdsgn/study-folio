#!/usr/bin/env python3
"""PreToolUse workflow guardrail hook for study-folio experiments.

Intended for user and workspace Antigravity plugins (empty JSON ``{}`` allows
the tool call; organization-required fail-closed policy hooks would need an
explicit ``{"decision": "allow"}``). This hook is a workflow guardrail, not an
OS-level security sandbox.

File-edit rules:
  - deny:      outputs/score.json, outputs/RESULTS.md, manifest.lock.json,
               TOPICS_INDEX.md, LINEAGE.md in verified/canonical study folders.
  - force_ask: frozen inputs/, post-freeze protocol_lock files (study.json,
               score_study.py, run_study.py, local *.py helpers), and
               already-verified outputs/raw_*.json.

Command-execution rules (run_command):
  - force_ask: `ledger.py ... freeze ... --force` or mutating shell commands
               targeting protected ledger, input, protocol, or raw output files.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

LEDGER_PATH = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "study-folio"
    / "scripts"
    / "ledger.py"
)

PATH_ARG_KEYS: tuple[str, ...] = (
    "Path",
    "TargetFile",
    "AbsolutePath",
    "FilePath",
    "filePath",
    "targetFile",
    "target_file",
    "path",
    "file_path",
)
CMD_ARG_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "Command")

EXEMPT_DIR_NAMES: frozenset[str] = frozenset({"scratch", "_template", "_standards"})
INDEX_SKIP_DIRS: frozenset[str] = frozenset({"scratch", "_standards", "_template", "_example"})
TOPICS_INDEX_HEADER = "# Experiments Portfolio Index (Auto-Generated)"
DECISION_PRIORITY: dict[str, int] = {"": 0, "allow": 0, "ask": 1, "force_ask": 2, "deny": 3}

HARMLESS_REDIRECT_RE = re.compile(
    r"(?:^|(?<=[\s;|&]))\d*(?:>&\d+|>\s*(?:/dev/null|nul)\b)",
    re.IGNORECASE,
)
PROTECTED_CMD_TARGET_RE = re.compile(
    r"(?:(?:^|[\s\"'/\\=])(?:score\.json|results\.md|manifest\.lock\.json|topics_index\.md|"
    r"lineage\.md|study\.json|score_study\.py|run_study\.py|raw_[^/\s\\\"']+\.json)"
    r"(?:$|[\s\"';|&)])|inputs[/\\])",
    re.IGNORECASE,
)
MUTATING_CMD_RE = re.compile(
    r"(?:>>?|\btee\b|\bsed\s+[^|;&\n]*-(?:[a-zA-Z]*i|-in-place)\b|\brm\b|\bmv\b|\bcp\b|"
    r"\btruncate\b|\bperl\s+[^|;&\n]*-i\b|\bdel\b|\berase\b|\bremove-item\b|\bset-content\b|"
    r"\bout-file\b|\bpython(?:\d+(?:\.\d+)?)?\s+(?:-c\b|-\s*<<)|\bpy\s+-3\s+-c\b|\bnode\s+-e\b)",
    re.IGNORECASE,
)
LEDGER_FREEZE_FORCE_RE = re.compile(
    r"ledger\.py\b.*(?:\bfreeze\b.*--force\b|--force\b.*\bfreeze\b)",
    re.IGNORECASE | re.DOTALL,
)


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_study_folio_json(path: Path, marker_keys: tuple[str, ...]) -> bool:
    doc = _load_json_dict(path)
    if doc is None:
        return False
    return any(key in doc for key in marker_keys)


def _is_study_dir(path: Path) -> bool:
    return _is_study_folio_json(path / "study.json", ("schema_version", "study_id")) or _is_study_folio_json(
        path / "manifest.lock.json", ("schema_version", "protocol_lock")
    )


def _is_frozen_study(path: Path) -> bool:
    return _is_study_folio_json(path / "manifest.lock.json", ("schema_version", "protocol_lock"))


def _is_verified_study(path: Path) -> bool:
    lock = _load_json_dict(path / "manifest.lock.json")
    if lock is None or not any(k in lock for k in ("schema_version", "protocol_lock")):
        return False
    det = lock.get("determinism")
    if isinstance(det, dict) and det.get("status") == "PASS":
        return True
    vh = lock.get("verified_hashes")
    if isinstance(vh, dict):
        raw_outs = vh.get("raw_outputs")
        if isinstance(raw_outs, list) and len(raw_outs) > 0:
            return True
    return False


def _is_exempt_in_workspace(target: Path, workspace_roots: Sequence[Path] | None) -> bool:
    if not workspace_roots:
        return False
    for ws_root in workspace_roots:
        try:
            rel_parts = target.relative_to(ws_root).parts
        except ValueError:
            continue
        if any(part.lower() in EXEMPT_DIR_NAMES for part in rel_parts):
            return True
    return False


def _is_exempt_study_dir(study_dir: Path) -> bool:
    return study_dir.name.lower() in EXEMPT_DIR_NAMES or study_dir.parent.name.lower() in EXEMPT_DIR_NAMES


def _is_exempt_topic_dir(topic_dir: Path) -> bool:
    return topic_dir.name.lower() in EXEMPT_DIR_NAMES


def _is_auto_generated_topics_index(target: Path) -> bool:
    if target.is_file():
        try:
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().rstrip("\r\n")
            if first_line.startswith(TOPICS_INDEX_HEADER):
                return True
        except OSError:
            pass
    parent = target.parent
    if parent.is_dir():
        try:
            for child in parent.iterdir():
                if not child.is_dir() or child.name.lower() in INDEX_SKIP_DIRS:
                    continue
                if _is_study_folio_json(child / "topic.json", ("schema_version", "topic")):
                    return True
        except OSError:
            pass
    return False


def _stricter(a: dict[str, str], b: dict[str, str]) -> dict[str, str]:
    pa = DECISION_PRIORITY.get(a.get("decision", ""), 0)
    pb = DECISION_PRIORITY.get(b.get("decision", ""), 0)
    return b if pb > pa else a


def evaluate_path(target: Path, workspace_roots: Sequence[Path] | None = None) -> dict[str, str]:
    """Evaluate a target file path and return a PreToolUse hook decision dict."""
    if _is_exempt_in_workspace(target, workspace_roots):
        return {}

    name = target.name.lower()
    parent = target.parent
    parent_name = parent.name.lower()

    # Rule A: Auto-generated study outputs (outputs/score.json, outputs/RESULTS.md)
    if (
        name in ("score.json", "results.md")
        and parent_name == "outputs"
        and not _is_exempt_study_dir(parent.parent)
        and _is_study_dir(parent.parent)
    ):
        return {
            "decision": "deny",
            "reason": (
                f"Blocked hand-edit of {target.name}: outputs/score.json and "
                f'outputs/RESULTS.md are auto-generated by `python3 "{LEDGER_PATH}" verify`.'
            ),
        }

    # Rule B: Lockfile (manifest.lock.json)
    if name == "manifest.lock.json" and not _is_exempt_study_dir(parent) and _is_study_dir(parent):
        return {
            "decision": "deny",
            "reason": (
                "Blocked hand-edit of manifest.lock.json: lockfiles are managed by "
                f'`python3 "{LEDGER_PATH}" freeze` and `verify`.'
            ),
        }

    # Rule C: Portfolio index & topic lineage reports
    if name == "topics_index.md" and not _is_exempt_topic_dir(parent) and _is_auto_generated_topics_index(target):
        return {
            "decision": "deny",
            "reason": (
                "Blocked hand-edit of TOPICS_INDEX.md: it is auto-generated by "
                f'`python3 "{LEDGER_PATH}" index`.'
            ),
        }
    if (
        name == "lineage.md"
        and not _is_exempt_topic_dir(parent)
        and _is_study_folio_json(parent / "topic.json", ("schema_version", "topic"))
    ):
        return {
            "decision": "deny",
            "reason": (
                "Blocked hand-edit of LINEAGE.md: it is auto-generated by "
                f'`python3 "{LEDGER_PATH}" index --emit-topic-lineage`.'
            ),
        }

    # Rule D: Frozen inputs/ directory inside a locked study
    for idx, ancestor in enumerate(target.parents):
        if ancestor.name.lower() == "inputs" and idx + 1 < len(target.parents):
            study_dir = ancestor.parent
            if not _is_exempt_study_dir(study_dir) and _is_frozen_study(study_dir):
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"'{target}' is inside frozen inputs/ (manifest.lock.json exists in "
                        f'{study_dir.name}). Editing frozen inputs will fail `python3 "{LEDGER_PATH}" verify` '
                        "unless intentionally re-frozen with `--force`."
                    ),
                }

    # Rule E: Locked protocol files (study.json, score_study.py, run_study.py, local *.py helpers)
    if (
        name in ("study.json", "score_study.py", "run_study.py")
        and not _is_exempt_study_dir(parent)
        and _is_frozen_study(parent)
    ):
        return {
            "decision": "force_ask",
            "reason": (
                f"'{target.name}' is locked in manifest.lock.json ({parent.name}). "
                "Post-freeze changes must be logged in study.json['deviations'] or explicitly approved."
            ),
        }
    if name.endswith(".py"):
        for ancestor in target.parents:
            try:
                rel_parts = target.relative_to(ancestor).parts[:-1]
            except ValueError:
                continue
            if any(part.lower() in ("inputs", "outputs") for part in rel_parts):
                continue
            if not _is_exempt_study_dir(ancestor) and _is_frozen_study(ancestor):
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"'{target.name}' is inside frozen study '{ancestor.name}'. "
                        "Adding or editing local *.py modules post-freeze triggers a protocol_lock error "
                        "unless logged in study.json['deviations']."
                    ),
                }

    # Rule F: Already-verified raw outputs (outputs/raw_*.json)
    if (
        name.startswith("raw_")
        and name.endswith(".json")
        and parent_name == "outputs"
        and not _is_exempt_study_dir(parent.parent)
        and _is_verified_study(parent.parent)
    ):
        return {
            "decision": "force_ask",
            "reason": (
                f"'{target.name}' is already pinned in verified_hashes ({parent.parent.name}). "
                "Modifying verified raw outputs alters the study audit record."
            ),
        }

    return {}


def evaluate_command(command: str) -> dict[str, str]:
    """Evaluate a run_command shell string and prompt on risky ledger operations."""
    if not command or not command.strip():
        return {}
    if LEDGER_FREEZE_FORCE_RE.search(command):
        return {
            "decision": "force_ask",
            "reason": (
                "Command runs `ledger.py freeze --force`, which overwrites protocol_lock. "
                "Confirm intentional re-freeze with the user."
            ),
        }
    cleaned = HARMLESS_REDIRECT_RE.sub(" ", command)
    if PROTECTED_CMD_TARGET_RE.search(cleaned) and MUTATING_CMD_RE.search(cleaned):
        return {
            "decision": "force_ask",
            "reason": (
                "Shell command appears to modify or delete a protected study-folio ledger, "
                "input, protocol, or verified raw output file."
            ),
        }
    return {}


def _extract_workspace_roots(payload: dict[str, Any]) -> list[Path]:
    raw_roots: list[str] = []
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        raw_roots.append(cwd.strip())
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        for item in ws:
            if isinstance(item, str) and item.strip():
                raw_roots.append(item.strip())

    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_roots:
        p = Path(raw).expanduser()
        lexical = Path(os.path.normpath(str(p)))
        for cand in (lexical,):
            if cand not in seen:
                seen.add(cand)
                roots.append(cand)
        try:
            resolved = p.resolve(strict=False)
        except OSError:
            resolved = lexical
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _extract_target_paths(payload: dict[str, Any]) -> list[Path]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return []
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return []
    raw_path: str | None = None
    for key in PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw_path = val.strip()
            break
    if raw_path is None:
        return []

    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        base: str | None = None
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            base = cwd.strip()
        else:
            ws = payload.get("workspacePaths")
            if isinstance(ws, list):
                for item in ws:
                    if isinstance(item, str) and item.strip():
                        base = item.strip()
                        break
        if base:
            candidate = Path(base).expanduser() / candidate

    lexical = Path(os.path.normpath(str(candidate)))
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        resolved = lexical
    return [lexical] if lexical == resolved else [lexical, resolved]


def _extract_command(payload: dict[str, Any]) -> str | None:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return None
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return None
    for key in CMD_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            sys.stdout.write("{}\n")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            sys.stdout.write("{}\n")
            return 0

        tool_call = payload.get("toolCall")
        tool_name = str(tool_call.get("name", "")).strip().lower() if isinstance(tool_call, dict) else ""

        best: dict[str, str] = {}
        if tool_name == "run_command":
            cmd = _extract_command(payload)
            if cmd:
                best = _stricter(best, evaluate_command(cmd))
        elif tool_name:
            ws_roots = _extract_workspace_roots(payload)
            for target in _extract_target_paths(payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
        else:
            ws_roots = _extract_workspace_roots(payload)
            for target in _extract_target_paths(payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
            cmd = _extract_command(payload)
            if cmd:
                best = _stricter(best, evaluate_command(cmd))

        sys.stdout.write(json.dumps(best) + "\n")
    except Exception:
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
