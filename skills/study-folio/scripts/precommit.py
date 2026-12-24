#!/usr/bin/env python3
"""Pure-stdlib pre-commit and CI batch wrapper for study-folio."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import ledger
else:
    try:
        from . import ledger
    except ImportError:
        import ledger

EXEMPT_DIRS: frozenset[str] = frozenset({"scratch", "_template", "_standards", "_example"})
PRUNE_SCAN_DIRS: frozenset[str] = frozenset({".git", "__pycache__", ".venv", "venv", "node_modules"})
TOPICS_INDEX_HEADER = "# Experiments Portfolio Index (Auto-Generated)"


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _has_marker_keys(path: Path, keys: tuple[str, ...]) -> bool:
    doc = _load_json_dict(path)
    return doc is not None and any(k in doc for k in keys)


def _is_study_dir(path: Path) -> bool:
    return _has_marker_keys(path / "study.json", ("schema_version", "study_id")) or _has_marker_keys(
        path / "manifest.lock.json", ("schema_version", "protocol_lock")
    )


def _is_frozen_study(path: Path) -> bool:
    return _has_marker_keys(path / "manifest.lock.json", ("schema_version", "protocol_lock"))


def _has_lock_or_score(study_dir: Path) -> bool:
    lock_path = study_dir / "manifest.lock.json"
    score_path = study_dir / "outputs" / "score.json"
    return lock_path.exists() or lock_path.is_symlink() or score_path.exists() or score_path.is_symlink()


def _cwd_bases() -> tuple[Path, ...]:
    lexical = Path(os.path.normpath(str(Path.cwd())))
    resolved = Path.cwd().resolve()
    return (lexical,) if lexical == resolved else (lexical, resolved)


def _is_exempt_relative(path: Path, bases: Sequence[Path]) -> bool:
    cands = [path]
    try:
        res = path.resolve(strict=False)
    except OSError:
        res = path
    if res != path:
        cands.append(res)

    for base in bases:
        for cand in cands:
            try:
                rel_parts = cand.relative_to(base).parts
            except ValueError:
                continue
            return any(part.lower() in EXEMPT_DIRS for part in rel_parts)

    return path.name.lower() in EXEMPT_DIRS or path.parent.name.lower() in EXEMPT_DIRS


def _find_enclosing_study(path: Path, bases: Sequence[Path]) -> Path | None:
    base_dir = bases[0] if bases else Path.cwd()
    resolved = path if path.is_absolute() else (base_dir / path)
    resolved = Path(os.path.normpath(str(resolved)))
    candidates = [resolved] if resolved.is_dir() else []
    candidates.extend(resolved.parents)
    base_set = set(bases)
    for cand in candidates:
        if _is_study_dir(cand):
            if _is_exempt_relative(cand, bases):
                return None
            return cand
        if cand in base_set:
            break
    return None


def _should_scan(path: Path) -> bool:
    """Skip pruned and exempt folders, and symlinks that do not lead to a topic or study."""
    if path.name in PRUNE_SCAN_DIRS or path.name.lower() in EXEMPT_DIRS:
        return False
    return not path.is_symlink() or (path / "topic.json").is_file() or _is_study_dir(path)


def _scan_studies(root: Path) -> list[Path]:
    """Find every study under root, including root itself and symlinked topics or studies."""
    found: list[Path] = []
    seen: set[Path] = set()
    for dirpath, dirnames, _ in os.walk(root.resolve(), followlinks=True):
        cur = Path(dirpath).resolve()
        if cur in seen:
            dirnames[:] = []
            continue
        seen.add(cur)
        dirnames[:] = sorted(d for d in dirnames if _should_scan(Path(dirpath) / d))
        if _is_study_dir(cur):
            found.append(cur)
            dirnames[:] = []
    return sorted(set(found))


def _study_has_outputs_or_verified(study_dir: Path) -> bool:
    out_dir = study_dir / "outputs"
    if (out_dir / "score.json").is_file():
        return True
    if out_dir.is_dir() and any(p.is_file() for p in out_dir.glob("raw_*.json")):
        return True
    lock = _load_json_dict(study_dir / "manifest.lock.json")
    if lock is None:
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


def _is_portfolio_root(candidate: Path) -> bool:
    if not candidate.is_dir() or candidate.name.lower() in EXEMPT_DIRS:
        return False
    idx = candidate / "TOPICS_INDEX.md"
    if idx.is_file():
        try:
            with idx.open("r", encoding="utf-8", errors="replace") as fh:
                if fh.readline().rstrip("\r\n").startswith(TOPICS_INDEX_HEADER):
                    return True
        except OSError:
            pass
    try:
        for child in candidate.iterdir():
            if not child.is_dir() or child.name.lower() in EXEMPT_DIRS:
                continue
            tjson = child / "topic.json"
            if tjson.exists() or tjson.is_symlink():
                return True
    except OSError:
        return False
    return False


def _find_portfolio_root(path: Path, bases: Sequence[Path]) -> Path | None:
    base_dir = bases[0] if bases else Path.cwd()
    resolved = path if path.is_absolute() else (base_dir / path)
    resolved = Path(os.path.normpath(str(resolved)))
    candidates = [resolved] if resolved.is_dir() else []
    candidates.extend(resolved.parents)
    base_set = set(bases)
    for cand in candidates:
        if _is_portfolio_root(cand):
            return cand
        if cand in base_set:
            break
    return None


def cmd_verify(args: argparse.Namespace) -> int:
    """Verify affected or discovered frozen study-folio studies that have outputs."""
    bases = _cwd_bases()
    if args.all or (args.root is not None and not args.paths):
        scan_root = (args.root if args.root is not None else Path(".")).resolve()
        if not scan_root.is_dir():
            sys.stderr.write(f"ERROR: Root directory does not exist: {scan_root}\n")
            return 2
        studies = _scan_studies(scan_root)
    else:
        found_set: set[Path] = set()
        for raw in args.paths:
            study = _find_enclosing_study(Path(raw), bases=bases)
            if study is not None:
                found_set.add(study.resolve())
        studies = sorted(found_set)

    if not studies:
        return 0

    rc = 0
    for study_dir in studies:
        if not _has_lock_or_score(study_dir):
            continue
        score_path = study_dir / "outputs" / "score.json"
        if (
            _is_frozen_study(study_dir)
            and not score_path.exists()
            and not score_path.is_symlink()
            and not _study_has_outputs_or_verified(study_dir)
        ):
            print(f"SKIP (frozen pre-run study without outputs): {study_dir}")
            continue
        verify_argv = ["verify", str(study_dir)]
        if args.strict_git:
            verify_argv.append("--strict-git")
        if args.timeout is not None:
            verify_argv.extend(["--timeout", str(args.timeout)])
        if args.check:
            verify_argv.append("--check")
        res = ledger.main(verify_argv)
        if res != 0:
            rc = 1
    return rc


def cmd_index(args: argparse.Namespace) -> int:
    """Verify portfolio lineage and verdicts for affected or explicit roots."""
    bases = _cwd_bases()
    if args.root is not None:
        roots = [args.root.resolve()]
    else:
        found_roots: set[Path] = set()
        for raw in args.paths:
            p = Path(raw)
            if p.name.lower() == "topics_index.md":
                cand = (p if p.is_absolute() else (bases[0] / p)).parent
                cand = Path(os.path.normpath(str(cand)))
                if _is_portfolio_root(cand):
                    found_roots.add(cand.resolve())
                    continue
            root = _find_portfolio_root(p, bases=bases)
            if root is not None:
                found_roots.add(root.resolve())
        roots = sorted(found_roots)

    if not roots:
        return 0

    rc = 0
    for root in roots:
        res = ledger.main(["index", "--root", str(root), "--verify", "--check"])
        if res != 0:
            rc = 1
    return rc


def build_parser() -> argparse.ArgumentParser:
    """Construct the pre-commit / CI batch wrapper parser."""
    parser = argparse.ArgumentParser(
        description="study-folio pre-commit and CI batch verification wrapper.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_verify = sub.add_parser("verify", help="Verify frozen study-folio studies with outputs.")
    p_verify.add_argument("paths", nargs="*", help="Changed file or study paths.")
    p_verify.add_argument("--root", type=Path, default=None, help="Root directory to scan when --all is set.")
    p_verify.add_argument("--all", action="store_true", help="Verify all non-exempt frozen studies under --root.")
    p_verify.add_argument("--strict-git", action="store_true", help="Pass --strict-git to ledger verify.")
    p_verify.add_argument("--timeout", type=int, default=None, help="Per-run timeout in seconds.")
    p_verify.add_argument(
        "--check",
        action="store_true",
        help="Read-only check: fail if committed score.json, manifest.lock.json, or RESULTS.md is missing or stale.",
    )
    p_verify.set_defaults(func=cmd_verify)

    p_index = sub.add_parser("index", help="Verify portfolio index and lineage.")
    p_index.add_argument("paths", nargs="*", help="Changed file or topic paths.")
    p_index.add_argument("--root", type=Path, default=None, help="Explicit experiments portfolio root.")
    p_index.set_defaults(func=cmd_index)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for study-folio-precommit."""
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = args.func
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
