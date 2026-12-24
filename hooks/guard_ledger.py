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
  - The shell reader below lists the files a command writes, moves, or deletes. Each
    one gets the file-edit rules above, so reads and unrelated repos are unaffected.
  - force_ask: `ledger.py`/`study-folio`/`python -m study_folio` `freeze --force`, or
               an inline script that writes files and names a protected path.
"""

from __future__ import annotations

import argparse
import glob
import itertools
import json
import os
import re
import shutil
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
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

CODEX_PATCH_HEADER_RE = re.compile(
    r"^\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)\s*$",
    re.MULTILINE,
)
UNIFIED_DIFF_HEADER_RE = re.compile(
    r"^(?:---|\+\+\+)\s+(.+?)(?:\t.*)?$",
    re.MULTILINE,
)


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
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


# ---------------------------------------------------------------------------
# Shell reader: list the files a command writes, moves, or deletes.
# It covers the commands agents normally use. It is not a full shell parser and
# does not try to defeat deliberate evasion.
# ---------------------------------------------------------------------------

MAX_DEPTH = 12
MAX_EXPANSIONS = 200
UNKNOWN = "\x01"  # stands for the value of a variable or substitution the reader cannot resolve

ASSIGNMENT_RE = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.DOTALL)
VARIABLE_RE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
PYTHON_RE = re.compile(r"^(?:python|pypy)[\d.]*$|^py$")
LEDGER_WORD_RE = re.compile(r"(?:^|[/\\])ledger\.py$|(?:^|[/\\])study[-_]folio(?:\.exe)?$", re.IGNORECASE)

SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
SCRIPT_RUNNERS = frozenset({"node", "ruby", "perl"})
KEYWORDS = frozenset({"then", "do", "else", "elif", "if", "while", "until", "{", "}", "!", "time"})
# Commands that run another command, with their options that take a separate value.
WRAPPERS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "--user", "--group"}),
    "env": frozenset({"-u", "-C", "--unset", "--chdir"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "nice": frozenset({"-n"}),
    "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-a", "-s", "-E"}),
    "uv": frozenset({"--with", "--python", "-p", "--group", "--extra", "--directory", "--project", "--env-file"}),
    **dict.fromkeys(("command", "nohup", "exec", "builtin", "poetry"), frozenset()),
}
# Every operand of these commands is written or removed.
WRITE_ALL = frozenset({
    "rm", "unlink", "shred", "truncate", "tee", "mv", "move", "move-item",
    "del", "erase", "remove-item", "set-content", "add-content", "clear-content", "out-file",
})  # fmt: skip
# Only the last operand of these commands is written.
WRITE_LAST = frozenset({"cp", "copy", "copy-item", "install", "rsync", "ln", "mv", "move", "move-item"})

_STRING = r"""(?:[rbfuRBFU]{0,2})(?:'([^'\n]*)'|"([^"\n]*)")"""
_WRITE_MODE = r"""(?:mode\s*=\s*)?['"][rbtU]*[wax+][bt+]*['"]"""
_WRITE_METHOD = r"\.\s*(?:write_text|write_bytes|unlink|touch|rename|replace)\s*\("
CODE_LITERAL_RE = re.compile(_STRING)
CODE_DIRECT_WRITE_RES = (
    re.compile(rf"open\(\s*{_STRING}\s*,\s*{_WRITE_MODE}"),
    re.compile(rf"Path\(\s*{_STRING}\s*\)\s*(?:{_WRITE_METHOD}|\.\s*open\(\s*{_WRITE_MODE})"),
    re.compile(rf"(?:os\.(?:remove|unlink|truncate)|writeFile(?:Sync)?|unlinkSync)\(\s*{_STRING}"),
)
CODE_ANY_WRITE_RE = re.compile(
    rf"open\([^\n]*?,\s*{_WRITE_MODE}|\.open\(\s*{_WRITE_MODE}|\.(?:write_text|write_bytes|unlink)\s*\(|"
    r"os\.(?:remove|unlink|rename|replace|truncate)\s*\(|shutil\.(?:copy\w*|move|rmtree)\s*\(|"
    r"\b(?:writeFile|appendFile|unlink|copyFile)(?:Sync)?\s*\(|\b(?:renameSync|rmSync|fs\.rename|fs\.rm)\s*\("
)


@dataclass
class ShellCommand:
    """One simple command: its words, redirect targets, stdin text, and nested commands."""

    words: list[str] = field(default_factory=list)
    redirects: list[str] = field(default_factory=list)
    stdin: list[str] = field(default_factory=list)
    nested: list[list[ShellCommand | str]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.words or self.redirects or self.stdin or self.nested)


@dataclass
class Effects:
    """What a command does that the guard cares about."""

    writes: list[Path] = field(default_factory=list)
    # Paths named by an inline script that writes somewhere the reader cannot pin down.
    possible_writes: list[Path] = field(default_factory=list)
    # Operands of rm and mv, which may be folders that hold protected files.
    removed: list[Path] = field(default_factory=list)
    patches: list[tuple[str, Path]] = field(default_factory=list)
    force_freeze: bool = False


class _Reader:
    """Split shell text into simple commands. "(" and ")" are kept as strings."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def read(self, in_substitution: bool = False) -> list[ShellCommand | str]:
        items: list[ShellCommand | str] = []
        cur = ShellCommand()
        word: str | None = None
        redirect: str | None = None
        heredocs: list[tuple[ShellCommand, str, bool]] = []
        depth = 0
        text = self.text

        def end_word() -> None:
            nonlocal word, redirect
            if word is None:
                return
            if redirect is None:
                cur.words.append(word)
            elif redirect == ">":
                cur.redirects.append(word)
            elif redirect == "<<<":
                cur.stdin.append(word)
            elif redirect in ("<<", "<<-"):
                heredocs.append((cur, word, redirect == "<<-"))
            word = redirect = None

        def end_command() -> None:
            nonlocal cur, redirect
            end_word()
            redirect = None
            if cur:
                items.append(cur)
            cur = ShellCommand()

        while self.pos < len(text):
            ch = text[self.pos]
            nxt = text[self.pos + 1 : self.pos + 2]
            if ch == "\\":
                if nxt == "\n":
                    self.pos += 2
                elif nxt and nxt in " \t\"'`$\\;&|<>()*?#~":
                    word = (word or "") + nxt
                    self.pos += 2
                else:  # keep Windows path separators
                    word = (word or "") + ch
                    self.pos += 1
            elif ch == "'":
                end = text.find("'", self.pos + 1)
                end = len(text) if end < 0 else end
                word = (word or "") + text[self.pos + 1 : end]
                self.pos = end + 1
            elif ch == '"':
                self.pos += 1
                word = (word or "") + self._double_quoted(cur)
            elif ch == "$" or ch == "`":
                word = (word or "") + self._dollar_or_backtick(cur)
            elif ch in " \t\r":
                end_word()
                self.pos += 1
            elif ch == "#" and word is None:
                end = text.find("\n", self.pos)
                self.pos = len(text) if end < 0 else end
            elif ch == "\n":
                end_command()
                self.pos += 1
                for owner, delimiter, strip_tabs in heredocs:
                    owner.stdin.append(self._heredoc_body(delimiter, strip_tabs))
                heredocs.clear()
            elif text.startswith("&>", self.pos):
                end_word()
                redirect = ">"
                self.pos += 3 if text.startswith("&>>", self.pos) else 2
            elif ch == ">":
                if word is not None and word.isdigit():
                    word = None  # file descriptor prefix
                end_word()
                self.pos += 1
                if text[self.pos : self.pos + 1] in (">", "|"):
                    self.pos += 1
                duplicate = re.compile(r"&(?:\d+|-)").match(text, self.pos)
                if duplicate:
                    self.pos = duplicate.end()
                else:
                    redirect = ">"
                    if text[self.pos : self.pos + 1] == "&":
                        self.pos += 1
            elif ch == "<":
                end_word()
                redirect = next((op for op in ("<<<", "<<-", "<<") if text.startswith(op, self.pos)), "<")
                self.pos += len(redirect)
            elif ch in ";&|":
                end_command()
                self.pos += 1
            elif ch == "(" and word is None and text.startswith("((", self.pos) and "))" in text[self.pos :]:
                self.pos = text.index("))", self.pos) + 2  # arithmetic, not a command
            elif ch == "(":
                end_command()
                items.append("(")
                depth += 1
                self.pos += 1
            elif ch == ")":
                end_command()
                self.pos += 1
                if depth == 0 and in_substitution:
                    return items
                depth = max(0, depth - 1)
                items.append(")")
            else:
                word = (word or "") + ch
                self.pos += 1
        end_command()
        return items

    def _double_quoted(self, cur: ShellCommand) -> str:
        out = ""
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch == '"':
                self.pos += 1
                break
            if ch == "\\" and self.text[self.pos + 1 : self.pos + 2] in ('"', "\\", "$", "`", "\n"):
                out += self.text[self.pos + 1].replace("\n", "")
                self.pos += 2
            elif ch in "$`":
                out += self._dollar_or_backtick(cur)
            else:
                out += ch
                self.pos += 1
        return out

    def _dollar_or_backtick(self, cur: ShellCommand) -> str:
        if self.text[self.pos] == "`":
            end = self.text.find("`", self.pos + 1)
            end = len(self.text) if end < 0 else end
            cur.nested.append(_Reader(self.text[self.pos + 1 : end]).read())
            self.pos = end + 1
            return UNKNOWN
        if self.text.startswith("$(", self.pos):
            self.pos += 2
            nested = self.read(in_substitution=True)
            cur.nested.append(nested)
            first = nested[0] if nested else None
            if isinstance(first, ShellCommand) and first.words[:1] == ["pwd"]:
                return "$PWD"
            if isinstance(first, ShellCommand) and first.words[:1] == ["mktemp"]:
                return "/__mktemp__"
            return UNKNOWN
        self.pos += 1
        return "$"

    def _heredoc_body(self, delimiter: str, strip_tabs: bool) -> str:
        lines: list[str] = []
        while self.pos < len(self.text):
            end = self.text.find("\n", self.pos)
            end = len(self.text) if end < 0 else end
            line = self.text[self.pos : end]
            self.pos = end + 1
            if (line.lstrip("\t") if strip_tabs else line).rstrip("\r") == delimiter:
                self.pos = end  # leave the newline so the next command starts cleanly
                break
            lines.append(line)
        return "\n".join(lines)


class _Interpreter:
    """Walk commands in order, tracking ``cd`` and simple variables."""

    def __init__(self, cwd: Path, variables: dict[str, list[str]], effects: Effects, depth: int = 0) -> None:
        self.cwd = cwd
        self.variables = variables
        self.effects = effects
        self.depth = depth

    def run(self, items: list[ShellCommand | str]) -> None:
        if self.depth > MAX_DEPTH:
            return
        saved: list[Path] = []
        for item in items:
            if item == "(":
                saved.append(self.cwd)
            elif item == ")":
                if saved:
                    self.cwd = saved.pop()
            elif isinstance(item, ShellCommand):
                for nested in item.nested:
                    self._child().run(nested)
                self._command(item)

    def _child(self) -> _Interpreter:
        return _Interpreter(self.cwd, dict(self.variables), self.effects, self.depth + 1)

    def _expand(self, word: str) -> Iterator[str]:
        names = [m.group(1) or m.group(2) for m in VARIABLE_RE.finditer(word)]
        choices = []
        for name in names:
            if name == "PWD":
                choices.append([str(self.cwd)])
            elif name in self.variables:
                choices.append(self.variables[name])
            elif name in os.environ:
                choices.append([os.environ[name]])
            else:
                choices.append([UNKNOWN])
        for combo in itertools.islice(itertools.product(*choices), MAX_EXPANSIONS):
            values = iter(combo)
            yield VARIABLE_RE.sub(lambda _m, v=values: next(v), word)  # type: ignore[misc]

    def _paths(self, word: str) -> list[Path]:
        paths: list[Path] = []
        for text in self._expand(word):
            if not text or "\0" in text:
                continue
            if UNKNOWN in text:
                # Search below cwd only when enough of the path is known, as in $X/outputs/score.json.
                known_tail = [part for part in re.split(r"[/\\]", text.rsplit(UNKNOWN, 1)[1])[1:] if part]
                if len(known_tail) < 2 or os.path.isabs(text):
                    continue
                text = text.replace(UNKNOWN, "*")
            full = os.path.join(self.cwd, os.path.expanduser(text))
            if glob.has_magic(text):
                matches = itertools.islice(glob.iglob(full), MAX_EXPANSIONS)
                paths.extend(Path(m) for m in matches)
            paths.append(Path(full))
        return paths

    def _write(self, word: str) -> None:
        self.effects.writes.extend(self._paths(word))

    def _command(self, cmd: ShellCommand) -> None:
        for target in cmd.redirects:
            self._write(target)

        words = list(cmd.words)
        assigned: dict[str, list[str]] = {}
        while words:
            head = words[0]
            match = ASSIGNMENT_RE.match(head)
            if match:
                assigned[match.group(1)] = list(self._expand(match.group(2)))
                words.pop(0)
            elif head in KEYWORDS:
                words.pop(0)
            elif _name(head) in WRAPPERS:
                value_options = WRAPPERS[_name(words.pop(0))]
                while words and (words[0].startswith("-") or words[0] == "run" or re.match(r"^\d+[smh]?$", words[0])):
                    if words.pop(0) in value_options and words:
                        words.pop(0)
            else:
                break
        if not words:
            self.variables.update(assigned)
            return

        name, args = _name(words[0]), words[1:]
        if name in ("export", "local", "declare", "readonly"):
            for arg in args:
                match = ASSIGNMENT_RE.match(arg)
                if match:
                    self.variables[match.group(1)] = list(self._expand(match.group(2)))
        elif name == "for" and len(args) >= 2 and args[1] == "in":
            self.variables[args[0]] = [v for w in args[2:] for v in self._loop_values(w)][:MAX_EXPANSIONS] or [UNKNOWN]
        elif name in ("cd", "pushd", "set-location"):
            operands = _operands(args)
            if operands:
                self.cwd = Path(os.path.normpath((self._paths(operands[0]) or [self.cwd])[-1]))
        elif name == "eval" or (name in SHELLS and _short_flag(args, "c")):
            code = " ".join(args) if name == "eval" else _option_value(args, "c")
            self._child().run(_Reader(code).read())
        elif name in SHELLS and not _operands(args):
            for body in cmd.stdin:
                self._child().run(_Reader(body).read())
        elif PYTHON_RE.match(name) or name in SCRIPT_RUNNERS:
            self._script(name, args, cmd.stdin)
        elif name in ("apply_patch", "patch") or (name == "git" and args[:1] == ["apply"]):
            self.effects.patches.extend((text, self.cwd) for text in [*args, *cmd.stdin])
        else:
            self._file_command(name, args)

        if any(LEDGER_WORD_RE.search(w) for w in words) and "freeze" in words:
            # argparse also accepts unambiguous prefixes of --force
            if any(len(w) > 2 and "--force".startswith(w) for w in words):
                self.effects.force_freeze = True

    def _loop_values(self, word: str) -> list[str]:
        if glob.has_magic(word):
            return [str(p) for p in self._paths(word)[:-1]]
        return list(self._expand(word))

    def _file_command(self, name: str, args: list[str]) -> None:
        if name == "git" and args[:1] in (["rm"], ["mv"]) and "--cached" not in args:
            name, args = args[0], args[1:]
        operands = _operands(args)
        if name in WRITE_ALL:
            for operand in operands:
                self._write(operand)
            for operand in operands[:-1] if name in WRITE_LAST else operands:
                self.effects.removed.extend(self._paths(operand))
        if name in WRITE_LAST and operands:
            directory = _option_value(args, "t") if _short_flag(args, "t") and name != "rsync" else ""
            destination, sources = (directory, operands) if directory else (operands[-1], operands[:-1])
            self._write(destination)
            for path in self._paths(destination):
                if path.is_dir():
                    self.effects.writes.extend(path / s.name for src in sources for s in self._paths(src))
        elif name == "dd":
            for arg in args:
                if arg.startswith("of="):
                    self._write(arg[3:])
        elif name == "sed" and any(re.match(r"^(?:-[A-Za-z]*i|--in-place)", a) for a in args):
            for operand in operands:
                self._write(operand)

    def _script(self, name: str, args: list[str], stdin: list[str]) -> None:
        if name == "perl" and any(re.match(r"^-[^MmI-]*i", a) for a in args):
            for operand in _operands(args):
                self._write(operand)
        flag = "c" if PYTHON_RE.match(name) else "e"
        if _short_flag(args, flag):
            codes = [_option_value(args, flag)]
        elif not [a for a in _operands(args) if a != "-"] and "-m" not in args:
            codes = stdin
        else:
            return
        for code in codes:
            self._inline_code(code)

    def _inline_code(self, code: str) -> None:
        rest = code
        for pattern in CODE_DIRECT_WRITE_RES:
            for match in pattern.finditer(rest):
                self.effects.writes.append(self.cwd / next(g for g in match.groups() if g is not None))
            rest = pattern.sub(" ", rest)
        if CODE_ANY_WRITE_RE.search(rest):
            literals = [next(g for g in m.groups() if g is not None) for m in CODE_LITERAL_RE.finditer(rest)]
            literals = [s for s in literals if s and "\0" not in s and len(s) < 512][:MAX_EXPANSIONS]
            joined = [f"{a}/{b}" for a, b in zip(literals, literals[1:], strict=False)]
            self.effects.possible_writes.extend(self.cwd / s for s in [*literals, *joined])


def _name(word: str) -> str:
    base = re.split(r"[/\\]", word)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def _operands(args: list[str]) -> list[str]:
    if "--" in args:
        idx = args.index("--")
        return [a for a in args[:idx] if not a.startswith("-")] + args[idx + 1 :]
    return [a for a in args if not a.startswith("-") or a == "-"]


def _short_flag(args: list[str], flag: str) -> bool:
    return any(re.match(rf"^-[A-Za-z]*{flag}$", a) for a in args)


def _option_value(args: list[str], flag: str) -> str:
    for idx, arg in enumerate(args[:-1]):
        if re.match(rf"^-[A-Za-z]*{flag}$", arg):
            return args[idx + 1]
    return ""


def analyze_command(command: str, cwd: Path) -> Effects:
    """Return the file effects of ``command`` when it runs in ``cwd``."""
    effects = Effects()
    _Interpreter(cwd, {}, effects).run(_Reader(command).read())
    return effects


def evaluate_command(
    command: str, cwd: Path | None = None, workspace_roots: Sequence[Path] | None = None
) -> dict[str, str]:
    """Apply the file-edit rules to every file a shell command writes, moves, or deletes."""
    if not command or not command.strip():
        return {}
    effects = analyze_command(command, cwd if cwd is not None else Path.cwd())
    best: dict[str, str] = {}
    if effects.force_freeze:
        best = {
            "decision": "force_ask",
            "reason": (
                "Command runs `ledger.py freeze --force`, which overwrites protocol_lock. "
                "Confirm intentional re-freeze with the user."
            ),
        }
    for path in effects.writes:
        best = _stricter(best, _evaluate_written_path(path, workspace_roots))
    for path in effects.possible_writes:
        found = _evaluate_written_path(path, workspace_roots)
        if found:
            reason = f"Inline script writes files and names a protected path. {found['reason']}"
            best = _stricter(best, {"decision": "force_ask", "reason": reason})
    for path in effects.removed:
        if best.get("decision") != "deny" and _holds_protected_files(path, workspace_roots):
            reason = f"Command deletes or moves '{path.name}', which holds protected study-folio files."
            best = _stricter(best, {"decision": "force_ask", "reason": reason})
    for patch_text, patch_cwd in effects.patches:
        for raw_path in extract_patch_paths(patch_text):
            best = _stricter(best, _evaluate_written_path(patch_cwd / raw_path, workspace_roots))
    return best


def _holds_protected_files(path: Path, workspace_roots: Sequence[Path] | None) -> bool:
    """Return True if a folder is a study's outputs/, a study, or a topic or portfolio with studies."""
    folder = Path(os.path.normpath(path))
    try:
        if not folder.is_dir():
            return False
        candidates = [folder / "score.json", folder / "manifest.lock.json"]
        for pattern in ("*/manifest.lock.json", "*/*/manifest.lock.json"):
            candidates.extend(itertools.islice(folder.glob(pattern), MAX_EXPANSIONS))
        return any(c.is_file() and _evaluate_written_path(c, workspace_roots) for c in candidates)
    except OSError:
        return False


def _evaluate_written_path(path: Path, workspace_roots: Sequence[Path] | None) -> dict[str, str]:
    best: dict[str, str] = {}
    for target in _resolve_target_path(str(path), {}):
        best = _stricter(best, evaluate_path(target, workspace_roots=workspace_roots))
        if target.name.lower() == "inputs" and target.is_dir():
            best = _stricter(best, evaluate_path(target / "*", workspace_roots=workspace_roots))
    return best


def _command_cwd(payload: dict[str, Any], override: Any = None) -> Path:
    """Return the folder a shell command runs in (Antigravity passes it as the ``Cwd`` argument)."""
    raw = override.strip() if isinstance(override, str) and override.strip() else "."
    return _resolve_target_path(raw, payload)[0]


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
        args = tool_call.get("args")
        tool_cwd = _command_cwd(payload, args.get("Cwd") if isinstance(args, dict) else None)
        if tool_name == "run_command":
            cmd = _extract_command(payload)
            if cmd:
                best = _stricter(best, evaluate_command(cmd, tool_cwd, ws_roots))
        elif tool_name:
            for target in _extract_target_paths(payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
        else:
            for target in _extract_target_paths(payload):
                best = _stricter(best, evaluate_path(target, workspace_roots=ws_roots))
            cmd = _extract_command(payload)
            if cmd:
                best = _stricter(best, evaluate_command(cmd, tool_cwd, ws_roots))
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
                best = _stricter(best, evaluate_command(cmd, _command_cwd(payload), ws_roots))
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
