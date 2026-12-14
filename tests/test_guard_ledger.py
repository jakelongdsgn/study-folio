#!/usr/bin/env python3
"""Pure-stdlib unittest suite for hooks/guard_ledger.py.

Run via:
  python3 -m unittest discover -s tests -p 'test_*.py' -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
sys.path.insert(0, str(HOOKS_DIR))
import guard_ledger  # noqa: E402


def _write_study(
    study: Path,
    *,
    study_json: dict[str, Any] | None = None,
    lock_json: dict[str, Any] | None = None,
) -> None:
    (study / "outputs").mkdir(parents=True, exist_ok=True)
    if study_json is not None:
        (study / "study.json").write_text(json.dumps(study_json), encoding="utf-8")
    if lock_json is not None:
        (study / "manifest.lock.json").write_text(json.dumps(lock_json), encoding="utf-8")


class TestGuardLedgerUnit(unittest.TestCase):
    """Direct unit tests for guard_ledger.evaluate_path and evaluate_command."""

    def test_denies_auto_generated_study_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            study = Path(td) / "topic-a" / "01-baseline"
            _write_study(study, study_json={"schema_version": "0.1", "study_id": "topic-a/01"})

            for fname in ("score.json", "RESULTS.md"):
                res = guard_ledger.evaluate_path(study / "outputs" / fname)
                self.assertEqual(res.get("decision"), "deny")
                self.assertIn(f'"{guard_ledger.LEDGER_PATH}"', res.get("reason", ""))
                self.assertIn("verify", res.get("reason", ""))

    def test_denies_manifest_lock_even_if_orphaned_and_lineage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            topic = Path(td) / "topic-a"
            study = topic / "01-baseline"
            topic.mkdir(parents=True)
            (topic / "topic.json").write_text(
                json.dumps({"schema_version": "0.1", "topic": "topic-a"}), encoding="utf-8"
            )
            _write_study(
                study,
                lock_json={"schema_version": "0.1", "protocol_lock": {"hashes": {}}},
            )

            lock_res = guard_ledger.evaluate_path(study / "manifest.lock.json")
            self.assertEqual(lock_res.get("decision"), "deny")

            lineage_res = guard_ledger.evaluate_path(topic / "LINEAGE.md")
            self.assertEqual(lineage_res.get("decision"), "deny")

    def test_denies_topics_index_by_header_or_real_sibling_topic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            idx = root / "TOPICS_INDEX.md"
            idx.write_text("# Experiments Portfolio Index (Auto-Generated)\n", encoding="utf-8")
            self.assertEqual(guard_ledger.evaluate_path(idx).get("decision"), "deny")

            root2 = Path(td) / "portfolio2"
            (root2 / "topic-x").mkdir(parents=True)
            (root2 / "topic-x" / "topic.json").write_text(
                json.dumps({"schema_version": "0.1", "topic": "topic-x"}), encoding="utf-8"
            )
            self.assertEqual(guard_ledger.evaluate_path(root2 / "TOPICS_INDEX.md").get("decision"), "deny")

    def test_force_ask_on_frozen_inputs_protocol_files_and_verified_raw(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            study = Path(td) / "topic-a" / "01-baseline"
            (study / "inputs" / "nested").mkdir(parents=True)
            (study / "helpers").mkdir(parents=True)
            _write_study(study, study_json={"schema_version": "0.1", "study_id": "topic-a/01"})

            input_target = study / "inputs" / "nested" / "queries.json"
            raw_target = study / "outputs" / "raw_results.json"

            # Pre-freeze: allowed
            self.assertEqual(guard_ledger.evaluate_path(input_target), {})
            self.assertEqual(guard_ledger.evaluate_path(study / "study.json"), {})
            self.assertEqual(guard_ledger.evaluate_path(study / "score_study.py"), {})
            self.assertEqual(guard_ledger.evaluate_path(raw_target), {})

            # Post-freeze (not yet verified): inputs + protocol_lock require force_ask; raw_results allowed
            _write_study(
                study,
                lock_json={
                    "schema_version": "0.1",
                    "protocol_lock": {"hashes": {"study.json": "abc"}},
                    "determinism": {"status": "PENDING"},
                },
            )
            self.assertEqual(guard_ledger.evaluate_path(input_target).get("decision"), "force_ask")
            self.assertEqual(guard_ledger.evaluate_path(study / "study.json").get("decision"), "force_ask")
            self.assertEqual(guard_ledger.evaluate_path(study / "score_study.py").get("decision"), "force_ask")
            self.assertEqual(guard_ledger.evaluate_path(study / "run_study.py").get("decision"), "force_ask")
            self.assertEqual(
                guard_ledger.evaluate_path(study / "helpers" / "util.py").get("decision"),
                "force_ask",
            )
            self.assertEqual(guard_ledger.evaluate_path(raw_target), {})

            # Post-verify: raw_results.json also requires force_ask
            _write_study(
                study,
                lock_json={
                    "schema_version": "0.1",
                    "protocol_lock": {"hashes": {"study.json": "abc"}},
                    "determinism": {"status": "PASS"},
                    "verified_hashes": {"raw_outputs": [{"path": "outputs/raw_results.json"}]},
                },
            )
            self.assertEqual(guard_ledger.evaluate_path(raw_target).get("decision"), "force_ask")

    def test_case_insensitive_matching(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            topic = Path(td) / "topic-a"
            study = topic / "01-baseline"
            topic.mkdir(parents=True)
            (topic / "topic.json").write_text(
                json.dumps({"schema_version": "0.1", "topic": "topic-a"}), encoding="utf-8"
            )
            _write_study(
                study,
                study_json={"schema_version": "0.1", "study_id": "topic-a/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {"hashes": {}}},
            )
            self.assertEqual(guard_ledger.evaluate_path(study / "Outputs" / "SCORE.JSON").get("decision"), "deny")
            self.assertEqual(guard_ledger.evaluate_path(study / "MANIFEST.LOCK.JSON").get("decision"), "deny")
            self.assertEqual(guard_ledger.evaluate_path(Path(td) / "TOPICS_INDEX.MD").get("decision"), "deny")
            self.assertEqual(guard_ledger.evaluate_path(study / "Inputs" / "q.json").get("decision"), "force_ask")

    def test_exemptions_and_scratch_mount_prefix_not_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # Frozen study directly inside workspace scratch/ must be editable
            scratch_study = root / "scratch" / "01-proto"
            (scratch_study / "inputs").mkdir(parents=True)
            _write_study(
                scratch_study,
                study_json={"schema_version": "0.1", "study_id": "scratch/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {}},
            )
            self.assertEqual(guard_ledger.evaluate_path(scratch_study / "outputs" / "score.json"), {})
            self.assertEqual(guard_ledger.evaluate_path(scratch_study / "inputs" / "a.json"), {})

            # Nested study inside workspace scratch/ with workspace_roots set is also exempt
            deep_scratch = root / "scratch" / "team" / "01-proto"
            _write_study(
                deep_scratch,
                study_json={"schema_version": "0.1", "study_id": "team/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {}},
            )
            self.assertEqual(
                guard_ledger.evaluate_path(deep_scratch / "outputs" / "score.json", workspace_roots=[root]),
                {},
            )

            # Repo mounted UNDER /scratch/... must NOT be exempt!
            mount_repo = root / "scratch" / "alice" / "my-repo"
            canonical_under_mount = mount_repo / "topic-a" / "01-baseline"
            _write_study(
                canonical_under_mount,
                study_json={"schema_version": "0.1", "study_id": "topic-a/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {}},
            )
            self.assertEqual(
                guard_ledger.evaluate_path(
                    canonical_under_mount / "outputs" / "score.json",
                    workspace_roots=[mount_repo],
                ).get("decision"),
                "deny",
            )
            self.assertEqual(
                guard_ledger.evaluate_path(canonical_under_mount / "outputs" / "score.json").get("decision"),
                "deny",
            )

            # _template/topic.json must not block repo-root TOPICS_INDEX.md or _template/LINEAGE.md
            tmpl = root / "_template"
            tmpl.mkdir(exist_ok=True)
            (tmpl / "topic.json").write_text(
                json.dumps({"schema_version": "0.1", "topic": "<topic-slug>"}), encoding="utf-8"
            )
            self.assertEqual(guard_ledger.evaluate_path(root / "TOPICS_INDEX.md"), {})
            self.assertEqual(guard_ledger.evaluate_path(tmpl / "LINEAGE.md"), {})

            # Non-study-folio repo with unrelated study.json {"foo": 1}
            other = root / "other-project"
            (other / "outputs").mkdir(parents=True)
            (other / "study.json").write_text('{"foo": 1}', encoding="utf-8")
            self.assertEqual(guard_ledger.evaluate_path(other / "outputs" / "score.json"), {})

    def test_run_command_guard_rules(self) -> None:
        risky = (
            "python3 ledger.py freeze topic/01 --force",
            "python3 skills/study-folio/scripts/ledger.py --force freeze topic/01",
            "python3 ledger.py freeze \\\n  topic/01 \\\n  --force",
            "echo '{}' > outputs/score.json",
            "cd outputs && echo '{}' > score.json",
            "cat foo >> outputs/RESULTS.md",
            "rm manifest.lock.json",
            "sed -i 's/FAIL/PASS/' outputs/RESULTS.md",
            "sed -i 's/0.8/0.1/' study.json",
            "echo '{}' > inputs/queries.json",
            "echo '{}' > score_study.py",
            "echo '{}' > outputs/raw_results.json",
            "python3 -c \"open('outputs/score.json', 'w').write('{}')\"",
            "python3.12 -c \"open('outputs/score.json', 'w').write('{}')\"",
            "python3 - <<'EOF'\nopen('outputs/score.json', 'w').write('{}')\nEOF",
        )
        for cmd in risky:
            self.assertEqual(guard_ledger.evaluate_command(cmd).get("decision"), "force_ask", cmd)

        safe = (
            "python3 skills/study-folio/scripts/ledger.py verify topic/01",
            "python3 skills/study-folio/scripts/ledger.py index --root . --out TOPICS_INDEX.md --verify",
            "python3 skills/study-folio/scripts/ledger.py index --root . --out TOPICS_INDEX.md --verify 2>&1",
            "cat outputs/RESULTS.md 2>/dev/null",
            "ls -la manifest.lock.json 2>/dev/null",
            "cat outputs/RESULTS.md >/dev/null",
            "python3 -m unittest discover -s tests -v",
            "git status --short",
        )
        for cmd in safe:
            self.assertEqual(guard_ledger.evaluate_command(cmd), {}, cmd)


class TestGuardLedgerCLI(unittest.TestCase):
    """Subprocess stdin/stdout contract tests matching hooks.json invocation."""

    def _run_hook_cmd(self, stdin_text: str) -> tuple[int, str, str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        hooks_cfg = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
        cmd = hooks_cfg["study-folio-ledger-guard"]["PreToolUse"][0]["hooks"][0]["command"]
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=REPO_ROOT,
            input=stdin_text,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _run_hook_direct(self, stdin_text: str, extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, "./hooks/guard_ledger.py"],
            cwd=REPO_ROOT,
            input=stdin_text,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def test_subprocess_hooks_json_command_denies_and_resolves_arg_variants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            study = Path(td) / "topic-a" / "01-baseline"
            _write_study(study, study_json={"schema_version": "0.1", "study_id": "topic-a/01"})

            # Variant 1: Path + cwd
            p1 = {"cwd": str(study), "toolCall": {"name": "write_file", "args": {"Path": "outputs/score.json"}}}
            code, out, err = self._run_hook_cmd(json.dumps(p1))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out).get("decision"), "deny")

            # Variant 2: AbsolutePath without cwd
            p2 = {
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"AbsolutePath": str(study / "outputs" / "RESULTS.md")},
                }
            }
            code, out, err = self._run_hook_cmd(json.dumps(p2))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out).get("decision"), "deny")

            # Variant 3: workspacePaths fallback without cwd
            p3 = {
                "workspacePaths": [str(study)],
                "toolCall": {"name": "edit_file", "args": {"filePath": "manifest.lock.json"}},
            }
            code, out, err = self._run_hook_cmd(json.dumps(p3))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out).get("decision"), "deny")

    def test_subprocess_tilde_expansion_and_symlinked_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study = root / "topic-a" / "01-baseline"
            _write_study(
                study,
                study_json={"schema_version": "0.1", "study_id": "topic-a/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {}},
            )

            # Tilde expansion check (HOME for POSIX, USERPROFILE for Windows)
            p_tilde = {
                "cwd": str(root / "other"),
                "toolCall": {"name": "write_file", "args": {"Path": "~/topic-a/01-baseline/outputs/score.json"}},
            }
            code, out, err = self._run_hook_direct(
                json.dumps(p_tilde),
                extra_env={"HOME": str(root), "USERPROFILE": str(root)},
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out).get("decision"), "deny")

            # Symlinked inputs/ directory caught by lexical path check
            if hasattr(os, "symlink"):
                external = root / "external_data"
                external.mkdir()
                try:
                    os.symlink(external, study / "inputs")
                except OSError:
                    return
                p_sym = {
                    "cwd": str(study),
                    "toolCall": {"name": "write_file", "args": {"Path": "inputs/queries.json"}},
                }
                code, out, err = self._run_hook_direct(json.dumps(p_sym))
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out).get("decision"), "force_ask")

    def test_subprocess_tool_name_dispatch_and_fail_open(self) -> None:
        # run_command evaluates command even if stray Path arg is present
        p_cmd = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python3 ledger.py freeze topic/01 --force"},
            }
        }
        code, out, err = self._run_hook_cmd(json.dumps(p_cmd))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out).get("decision"), "force_ask")

        # write_file ignores unrelated CommandLine-like key and checks only file path
        with tempfile.TemporaryDirectory() as td:
            p_edit = {
                "cwd": td,
                "toolCall": {
                    "name": "write_file",
                    "args": {"Path": "notes.md", "CommandLine": "rm manifest.lock.json"},
                },
            }
            code, out, err = self._run_hook_direct(json.dumps(p_edit))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {})

        for bad_in in ("", "{not-json", json.dumps({"toolCall": {"name": "write_file", "args": {}}}) ):
            code, out, err = self._run_hook_direct(bad_in)
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
