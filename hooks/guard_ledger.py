#!/usr/bin/env python3
"""PreToolUse workflow guardrail hook for study-folio experiments.

Supports Antigravity (``toolCall``), Claude Code (``tool_name`` / ``tool_input`` +
``hookSpecificOutput``), and Codex CLI (``Bash`` / ``apply_patch``) payloads.
Refuses to fail open when stdin is empty, malformed JSON, or uses an
unrecognized payload schema (exits ``2`` for auto/Claude/Codex, or emits
``force_ask`` for Antigravity user/workspace hooks). This hook is a workflow
guardrail, not an OS-level security sandbox.

File-edit rules:
  - deny:      outputs/score.json, outputs/RESULTS.md, manifest.lock.json,
               TOPICS_INDEX.md, LINEAGE.md in verified/canonical study folders.
  - force_ask: frozen inputs/, post-freeze protocol_lock files (study.json,
               score_study.py, run_study.py, local *.py helpers), and
               already-verified outputs/raw_*.json.
               (Mapped to ``permissionDecision: "ask"`` for Claude Code and
               ``"deny"`` for Codex CLI.)

Command-execution rules (run_command / Bash):
  - deny:      mutating shell commands targeting auto-generated ledger outputs
               (score.json, RESULTS.md, manifest.lock.json, TOPICS_INDEX.md,
               LINEAGE.md).
  - force_ask: `ledger.py`/`study-folio`/`python -m study_folio` `freeze --force`
               or mutating shell commands targeting study.json, inputs/,
               score_study.py, run_study.py, or raw_*.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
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


def _ledger_cli_cmd() -> str:
    """Return an executable ledger CLI prefix for remediation hints."""
    if LEDGER_PATH.is_file():
        return f'python3 "{LEDGER_PATH}"'
    if shutil.which("study-folio"):
        return "study-folio"
    return "uvx study-folio"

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
    "notebook_path",
    "NotebookPath",
)
CMD_ARG_KEYS: tuple[str, ...] = ("CommandLine", "command", "cmd", "Command")
PATCH_ARG_KEYS: tuple[str, ...] = ("command", "patch", "input", "diff", "content")
SHELL_TOOL_NAMES: frozenset[str] = frozenset({"bash", "shell", "run_command", "terminal"})

EXEMPT_DIR_NAMES: frozenset[str] = frozenset({"scratch", "_template", "_standards"})
INDEX_SKIP_DIRS: frozenset[str] = frozenset({"scratch", "_standards", "_template", "_example"})
TOPICS_INDEX_HEADER = "# Experiments Portfolio Index (Auto-Generated)"
DECISION_PRIORITY: dict[str, int] = {"": 0, "allow": 0, "ask": 1, "force_ask": 2, "deny": 3}

HARMLESS_REDIRECT_RE = re.compile(
    r"(?:^|(?<=[\s;|&]))\d*(?:>&\d+|>\s*(?:/dev/null|nul)\b)",
    re.IGNORECASE,
)
DENY_CMD_TARGET_RE = re.compile(
    r"(?:^|[\s\"'/\\=])(?:score\.json|results\.md|manifest\.lock\.json|topics_index\.md|lineage\.md)"
    r"(?:$|[\s\"';|&)])",
    re.IGNORECASE,
)
ASK_CMD_TARGET_RE = re.compile(
    r"(?:(?:^|[\s\"'/\\=])(?:study\.json|score_study\.py|run_study\.py|raw_[^/\s\\\"']+\.json)"
    r"(?:$|[\s\"';|&)])|inputs[/\\])",
    re.IGNORECASE,
)
MUTATING_CMD_RE = re.compile(
    r"(?:>>?|\btee\b|\bsed\s+[^|;&\n]*-(?:[a-zA-Z]*i|-in-place)\b|\brm\b|\bmv\b|\bcp\b|"
    r"\btruncate\b|\bperl\s+[^|;&\n]*-i\b|\bdel\b|\berase\b|\bremove-item\b|\bset-content\b|"
    r"\bout-file\b|\bapply_patch\b|"
    r"\bpython(?:\d+(?:\.\d+)?)?\s+(?:(?:-[A-Za-z]+\s+)*-c\b|(?:-\s*)?<<)|"
    r"\bpy\s+(?:-\d+(?:\.\d+)?\s+)*(?:-[A-Za-z]+\s+)*-c\b|\bnode\s+-e\b)",
    re.IGNORECASE,
)
LEDGER_FREEZE_FORCE_RE = re.compile(
    r"(?:ledger\.py|study[-_]folio)\b.*(?:\bfreeze\b.*--force\b|--force\b.*\bfreeze\b)",
    re.IGNORECASE | re.DOTALL,
)
CODEX_PATCH_HEADER_RE = re.compile(
    r"^\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)\s*$",
    re.MULTILINE,
)
UNIFIED_DIFF_HEADER_RE = re.compile(
    r"^(?:---|\+\+\+)\s+(.+?)(?:\t.*)?$",
    re.MULTILINE,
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
                f"outputs/RESULTS.md are auto-generated by `{_ledger_cli_cmd()} verify`."
            ),
        }

    # Rule B: Lockfile (manifest.lock.json)
    if name == "manifest.lock.json" and not _is_exempt_study_dir(parent) and _is_study_dir(parent):
        return {
            "decision": "deny",
            "reason": (
                "Blocked hand-edit of manifest.lock.json: lockfiles are managed by "
                f"`{_ledger_cli_cmd()} freeze` and `verify`."
            ),
        }

    # Rule C: Portfolio index & topic lineage reports
    if name == "topics_index.md" and not _is_exempt_topic_dir(parent) and _is_auto_generated_topics_index(target):
        return {
            "decision": "deny",
            "reason": (
                "Blocked hand-edit of TOPICS_INDEX.md: it is auto-generated by "
                f"`{_ledger_cli_cmd()} index`."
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
                f"`{_ledger_cli_cmd()} index --emit-topic-lineage`."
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
                        f"{study_dir.name}). Editing frozen inputs will fail `{_ledger_cli_cmd()} verify` "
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
    if MUTATING_CMD_RE.search(cleaned):
        if DENY_CMD_TARGET_RE.search(cleaned):
            return {
                "decision": "deny",
                "reason": (
                    "Blocked shell mutation of auto-generated study-folio ledger output "
                    "(score.json, RESULTS.md, manifest.lock.json, TOPICS_INDEX.md, or LINEAGE.md)."
                ),
            }
        if ASK_CMD_TARGET_RE.search(cleaned):
            return {
                "decision": "force_ask",
                "reason": (
                    "Shell command appears to modify or delete a protected study-folio "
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


def _resolve_target_path(raw_path: str, payload: dict[str, Any]) -> list[Path]:
    """Resolve a raw target path relative to payload cwd/workspacePaths with tilde expansion."""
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


def _extract_target_paths(payload: dict[str, Any]) -> list[Path]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return []
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return []
    targets: list[Path] = []
    for key in PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            targets.extend(_resolve_target_path(val.strip(), payload))
    return targets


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


def _normalize_patch_path(raw: str, strip_ab_prefix: bool) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if strip_ab_prefix and (
        s.startswith("a/") or s.startswith("b/") or s.startswith("a\\") or s.startswith("b\\")
    ):
        s = s[2:]
    s = s.strip()
    if not s or s == "/dev/null":
        return ""
    return s


def extract_patch_paths(patch_text: str) -> list[str]:
    """Extract all affected file paths from a Codex apply_patch block and/or unified diff."""
    paths: list[str] = []
    seen: set[str] = set()
    for m in CODEX_PATCH_HEADER_RE.finditer(patch_text):
        p = _normalize_patch_path(m.group(1), strip_ab_prefix=False)
        if p and p not in seen:
            seen.add(p)
            paths.append(p)

    for m in UNIFIED_DIFF_HEADER_RE.finditer(patch_text):
        p = _normalize_patch_path(m.group(1), strip_ab_prefix=True)
        if p and p not in seen:
            seen.add(p)
            paths.append(p)
    return paths


def _extract_claude_codex_paths(tool_input: Any, payload: dict[str, Any]) -> list[Path]:
    if not isinstance(tool_input, dict):
        return []
    raw_paths: list[str] = []
    for key in PATH_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            raw_paths.append(val.strip())
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if not isinstance(item, dict):
                continue
            for key in PATH_ARG_KEYS:
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    raw_paths.append(val.strip())

    targets: list[Path] = []
    for raw_path in raw_paths:
        targets.extend(_resolve_target_path(raw_path, payload))
    return targets


def _extract_claude_codex_command(tool_input: Any) -> str | None:
    if isinstance(tool_input, str) and tool_input.strip():
        return tool_input.strip()
    if not isinstance(tool_input, dict):
        return None
    for key in CMD_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_patch_text(tool_input: Any) -> str:
    if isinstance(tool_input, str):
        return tool_input
    if not isinstance(tool_input, dict):
        return ""
    for key in PATCH_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def format_decision(decision: dict[str, str], client: str) -> dict[str, Any]:
    """Format an internal decision dict for Antigravity, Claude Code, or Codex CLI."""
    if not decision:
        return {}
    if client == "antigravity":
        return dict(decision)
    if client in ("claude", "claude_codex"):
        raw_decision = decision.get("decision", "")
        mapped = "deny" if raw_decision == "deny" else "ask"
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": mapped,
                "permissionDecisionReason": decision.get("reason", ""),
            }
        }
    if client == "codex":
        raw_decision = decision.get("decision", "")
        reason = decision.get("reason", "")
        if raw_decision != "deny":
            reason = (
                f"{reason} [Blocked on Codex CLI because PreToolUse does not support 'ask' prompts]"
            ).strip()
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    raise ValueError(f"Unsupported client format: {client!r}")


def evaluate_payload(payload: dict[str, Any], client_override: str = "auto") -> tuple[str, dict[str, Any]]:
    """Detect client payload schema, evaluate policy, and return (client, response_dict)."""
    ws_roots = _extract_workspace_roots(payload)
    best: dict[str, str] = {}

    tool_call = payload.get("toolCall")
    raw_tool_name = payload.get("tool_name")

    if client_override == "antigravity" or (client_override == "auto" and isinstance(tool_call, dict)):
        if not isinstance(tool_call, dict):
            raise ValueError("expected Antigravity 'toolCall' object in payload")
        client = "antigravity"
        tool_name = str(tool_call.get("name", "")).strip().lower()
        if tool_name == "run_command":
            cmd = _extract_command(payload)
            if cmd:
                best = _stricter(best, evaluate_command(cmd))
        elif tool_name:
            for target in _extract_target_paths(payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
        else:
            for target in _extract_target_paths(payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
            cmd = _extract_command(payload)
            if cmd:
                best = _stricter(best, evaluate_command(cmd))
        return client, format_decision(best, client)

    if client_override in ("claude", "codex") or (
        client_override == "auto" and isinstance(raw_tool_name, str) and raw_tool_name.strip()
    ):
        if not isinstance(raw_tool_name, str) or not raw_tool_name.strip():
            raise ValueError(f"expected non-empty 'tool_name' for {client_override} payload")
        client = client_override if client_override in ("claude", "codex") else "claude"
        tool_name = raw_tool_name.strip().lower()
        tool_input = payload.get("tool_input")
        if tool_name in SHELL_TOOL_NAMES:
            cmd = _extract_claude_codex_command(tool_input)
            if cmd:
                best = _stricter(best, evaluate_command(cmd))
        elif tool_name == "apply_patch":
            patch_text = _extract_patch_text(tool_input)
            if tool_input and not patch_text.strip():
                raise ValueError("unrecognized apply_patch tool_input schema")
            for raw_path in extract_patch_paths(patch_text):
                for target in _resolve_target_path(raw_path, payload):
                    best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
        else:
            for target in _extract_claude_codex_paths(tool_input, payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
        return client, format_decision(best, client)

    raise ValueError(
        "unrecognized PreToolUse payload schema (expected Antigravity 'toolCall' or Claude/Codex 'tool_name')"
    )


def _handle_hook_error(msg: str, client_mode: str) -> int:
    sys.stderr.write(f"study-folio guard_ledger: {msg}\n")
    if client_mode == "antigravity":
        sys.stdout.write(
            json.dumps({"decision": "force_ask", "reason": f"study-folio guard_ledger: {msg}"}) + "\n"
        )
        return 0
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="study-folio PreToolUse hook guardrail.")
    parser.add_argument(
        "--client",
        choices=("auto", "antigravity", "claude", "codex"),
        default="auto",
        help="Client payload/response dialect (default: auto).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    client_mode = str(args.client)

    try:
        raw = sys.stdin.read()
    except Exception as exc:
        return _handle_hook_error(f"failed reading stdin ({exc}); refusing to fail open.", client_mode)

    if not raw.strip():
        return _handle_hook_error("empty stdin payload; refusing to fail open.", client_mode)

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return _handle_hook_error(f"invalid JSON payload ({exc}); refusing to fail open.", client_mode)

    if not isinstance(payload, dict):
        return _handle_hook_error("payload must be a JSON object; refusing to fail open.", client_mode)

    try:
        _, response = evaluate_payload(payload, client_override=client_mode)
    except ValueError as exc:
        return _handle_hook_error(f"{exc}; refusing to fail open.", client_mode)
    except Exception as exc:
        return _handle_hook_error(f"unexpected hook error ({exc}); refusing to fail open.", client_mode)

    sys.stdout.write(json.dumps(response) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
