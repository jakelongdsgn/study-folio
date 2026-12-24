#!/usr/bin/env python3
"""Pure-stdlib unittest suite for hooks/guard_ledger.py.

Run via:
  python3 -m unittest discover -s tests -p 'test_*.py' -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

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

    def _verified_study(self, root: Path) -> Path:
        study = root / "topic" / "01"
        (study / "inputs").mkdir(parents=True)
        (study / "inputs" / "queries.json").write_text("{}", encoding="utf-8")
        (root / "topic" / "topic.json").write_text(
            json.dumps({"schema_version": "0.1", "topic": "topic"}), encoding="utf-8"
        )
        _write_study(
            study,
            study_json={"schema_version": "0.1", "study_id": "topic/01"},
            lock_json={"schema_version": "0.1", "protocol_lock": {}, "determinism": {"status": "PASS"}},
        )
        (study / "outputs" / "score.json").write_text("{}", encoding="utf-8")
        return study

    def _assert_commands(self, cwd: Path, expected: str | None, commands: tuple[str, ...]) -> None:
        for cmd in commands:
            with self.subTest(cmd=cmd):
                res = guard_ledger.evaluate_command(cmd, cwd, [cwd])
                self.assertEqual(res.get("decision"), expected)

    def test_run_command_guard_rules(self) -> None:
        deny_cmds = (
            "echo '{}' > outputs/score.json",
            "cd outputs && echo '{}' > score.json",
            "cat foo >> outputs/RESULTS.md",
            "rm manifest.lock.json",
            "sed -i 's/FAIL/PASS/' outputs/RESULTS.md",
            "python3 -c \"open('outputs/score.json', 'w').write('{}')\"",
            "python3.12 -c \"open('outputs/score.json', 'w').write('{}')\"",
            "python3 -u -c \"open('outputs/score.json', 'w').write('{}')\"",
            "python3 - <<'EOF'\nopen('outputs/score.json', 'w').write('{}')\nEOF",
            "python3 <<'EOF'\nopen('outputs/score.json', 'w').write('{}')\nEOF",
        )

        ask_cmds = (
            "python3 ledger.py freeze topic/01 --force",
            "python3 skills/study-folio/scripts/ledger.py --force freeze topic/01",
            "python3 ledger.py freeze \\\n  topic/01 \\\n  --force",
            "python3 -m study_folio freeze topic/01 --force",
            "study-folio freeze topic/01 --force",
            "sed -i 's/0.8/0.1/' study.json",
            "echo '{}' > inputs/queries.json",
            "echo '{}' > score_study.py",
            "echo '{}' > outputs/raw_results.json",
            "python3 <<'EOF'\nopen('study.json', 'w').write('{}')\nEOF",
        )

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
        with tempfile.TemporaryDirectory() as td:
            study = self._verified_study(Path(td).resolve())
            self._assert_commands(study, "deny", deny_cmds)
            self._assert_commands(study, "force_ask", ask_cmds)
            self._assert_commands(study, None, safe)

    def test_commands_that_only_read_protected_files_are_allowed(self) -> None:
        allowed = (
            "cat outputs/RESULTS.md > /tmp/r.md",
            "cp outputs/score.json /tmp/backup.json",
            "cat outputs/score.json | jq '.x > 1'",
            "grep '>' outputs/RESULTS.md",
            "python3 ledger.py verify . 2>&1 | tee verify.log; cat outputs/RESULTS.md",
            "rm old.txt && cat outputs/RESULTS.md",
            "python3 - <<'EOF'\nimport json\nprint(json.load(open('outputs/score.json')))\nEOF",
            "python3 -c \"d = open('outputs/score.json').read(); open('/tmp/o', 'w').write(d)\"",
            "git commit -m 'explain RESULTS.md' -m 'Co-Authored-By: Claude <noreply@anthropic.com>'",
            "git commit -m 'fix -> update outputs/score.json'",
            "git commit -m \"$(cat <<'EOF'\nit's \"rm outputs/score.json\" > outputs/score.json\nC <a@b.c>\nEOF\n)\"",
            "git rm --cached outputs/score.json",
            "mkdir -p scratch/t/outputs; echo x > scratch/t/outputs/score.json",
            "for f in *.tmp; do rm $f; done",
            "study-folio freeze . && git push --force",
            "git commit -m 'study-folio: document freeze --force'",
            "echo 'unterminated > outputs/score.json",
            'tmp=$(mktemp -d); cp outputs/score.json "$tmp/"; echo x > "$tmp/outputs/score.json"',
            'd=$(mktemp -d); cp -r inputs "$d/"',
            'jq . outputs/score.json > "$SF_UNSET_DIR/score.json"',
            'cp inputs/queries.json "$SF_UNSET_DIR/"',
            "python3 -c \"d = open('study.json').read(); perform(d); df.rename(columns={})\"",
            "node -e \"const d = require('./study.json'); confirm(d)\"",
            "cp -r outputs /tmp/outputs-backup",
            "mv /tmp/new.txt .",
        )
        with tempfile.TemporaryDirectory() as td:
            self._assert_commands(self._verified_study(Path(td).resolve()), None, allowed)

    def test_commands_that_write_protected_files_are_caught(self) -> None:
        deny_cmds = (
            'echo x > "outputs/score.json"',
            "echo x 2>/dev/null >| outputs/score.json",
            "echo x | tee -a outputs/RESULTS.md",
            "cp /tmp/score.json outputs/",
            "mv outputs/score.json /tmp/x",
            "S=outputs; echo x > $S/score.json",
            "for f in outputs/score.json; do rm $f; done",
            "rm outputs/*.md outputs/score.json",
            "bash -c 'rm outputs/score.json'",
            "bash <<'EOF'\nrm outputs/score.json\nEOF",
            "echo \"$(rm outputs/score.json)\"",
            "(cd /tmp && ls) && rm outputs/score.json",
            "D=$(pwd); echo x > $D/outputs/score.json",
            "cd .. && echo x > $SF_UNSET/outputs/score.json",
            "sudo -u bob rm outputs/score.json",
            "timeout -s KILL 10 rm outputs/score.json",
            "echo x | xargs -I {} rm outputs/score.json",
            "(( mask = 1 << 3 ))\nrm outputs/score.json",
            "sudo rm -f manifest.lock.json",
            "git rm outputs/score.json",
            "cat > outputs/score.json <<'EOF'\n{}\nEOF",
            "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: outputs/score.json\n@@\n-a\n+b\n*** End Patch\nEOF",
        )
        ask_cmds = (
            "cd inputs && rm queries.json",
            "cd inputs && sed -i s/a/b/ queries.json",
            "cd inputs && echo '{}' > queries.json",
            "rm -rf inputs",
            "rm inputs/*",
            "cp /tmp/new.json inputs",
            "perl -pi -e 's/0.8/0.1/' study.json",
            "python3 -c \"p = 'outputs/score.json'; open(p, 'w').write('x')\"",
            "bash -c 'study-folio freeze . --force'",
            "uv run --with numpy python -c \"open('study.json', 'w')\"",
            "rm -rf outputs",
            "mv outputs/ outputs.bak",
            "rm -rf ../01",
            "rm -rf ../../topic",
        )
        with tempfile.TemporaryDirectory() as td:
            study = self._verified_study(Path(td).resolve())
            self._assert_commands(study, "deny", deny_cmds)
            self._assert_commands(study, "force_ask", ask_cmds)

    def test_unreadable_folder_does_not_crash(self) -> None:
        with mock.patch.object(Path, "is_file", side_effect=PermissionError(13, "denied")):
            self.assertEqual(guard_ledger.evaluate_path(Path("/locked/outputs/score.json")), {})

    def test_commands_in_unrelated_repos_are_ignored(self) -> None:
        allowed = (
            "echo x > outputs/score.json",
            "jq .total score.json > /tmp/t.txt",
            "rm results.md lineage.md",
            "python train.py --data inputs/x.csv > train.log",
            "cp inputs/sample.json inputs/copy.json",
            "sed -i s/a/b/ study.json",
        )
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve()
            (repo / "inputs").mkdir()
            (repo / "outputs").mkdir()
            self._assert_commands(repo, None, allowed)

    def test_antigravity_command_uses_its_cwd_argument(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            study = self._verified_study(root)
            call = {"name": "run_command", "args": {"CommandLine": "rm outputs/score.json", "Cwd": str(study)}}
            _, res = guard_ledger.evaluate_payload({"workspacePaths": [str(root)], "toolCall": call})
            self.assertEqual(res.get("decision"), "deny")

    def test_missing_ledger_path_falls_back_to_cli_or_uvx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            topic = root / "topic-a"
            study = topic / "01-baseline"
            (study / "inputs").mkdir(parents=True)
            (topic / "topic.json").write_text(
                json.dumps({"schema_version": "0.1", "topic": "topic-a"}), encoding="utf-8"
            )
            (root / "TOPICS_INDEX.md").write_text(
                "# Experiments Portfolio Index (Auto-Generated)\n", encoding="utf-8"
            )
            _write_study(
                study,
                study_json={"schema_version": "0.1", "study_id": "topic-a/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {"hashes": {}}},
            )
            (study / "inputs" / "q.json").write_text("{}", encoding="utf-8")

            missing_ledger = root / "missing" / "ledger.py"
            targets = (
                study / "outputs" / "score.json",
                study / "manifest.lock.json",
                root / "TOPICS_INDEX.md",
                topic / "LINEAGE.md",
                study / "inputs" / "q.json",
            )

            with (
                mock.patch.object(guard_ledger, "LEDGER_PATH", missing_ledger),
                mock.patch.object(guard_ledger.shutil, "which", return_value="/usr/local/bin/study-folio"),
            ):
                for target in targets:
                    reason = guard_ledger.evaluate_path(target).get("reason", "")
                    self.assertIn("`study-folio ", reason, str(target))
                    self.assertNotIn("missing", reason, str(target))

            with (
                mock.patch.object(guard_ledger, "LEDGER_PATH", missing_ledger),
                mock.patch.object(guard_ledger.shutil, "which", return_value=None),
            ):
                for target in targets:
                    reason = guard_ledger.evaluate_path(target).get("reason", "")
                    self.assertIn("`uvx study-folio ", reason, str(target))
                    self.assertNotIn("missing", reason, str(target))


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

    def _posix_shell_exec(self) -> str:
        sh_exe = shutil.which("sh") or shutil.which("bash") or "/bin/sh"
        return sh_exe

    def _run_claude_hook_cmd(
        self, stdin_text: str, extra_env: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["CLAUDE_PLUGIN_ROOT"] = REPO_ROOT.as_posix()
        if extra_env:
            env.update(extra_env)
        hooks_cfg = json.loads((REPO_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        cmd = hooks_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        cmd = cmd.replace("${CLAUDE_PLUGIN_ROOT}", REPO_ROOT.as_posix())
        proc = subprocess.run(
            [self._posix_shell_exec(), "-c", cmd],
            cwd=REPO_ROOT,
            input=stdin_text,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _run_codex_hook_cmd(
        self, stdin_text: str, extra_env: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_env:
            env.update(extra_env)
        hooks_cfg = json.loads((REPO_ROOT / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        cmd = hooks_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        proc = subprocess.run(
            [self._posix_shell_exec(), "-c", cmd],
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

    def test_subprocess_tool_name_dispatch_and_empty_args(self) -> None:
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

        # Recognized payloads with empty args allow cleanly
        for empty_args in (
            {"toolCall": {"name": "write_file", "args": {}}},
            {"tool_name": "Write", "tool_input": {}},
        ):
            code, out, err = self._run_hook_direct(json.dumps(empty_args))
            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out), {})

    def test_subprocess_refuses_silent_fail_open_on_bad_or_unknown_payloads(self) -> None:
        bad_payloads = (
            "",
            "   \n",
            "{not-json",
            "[1]",
            json.dumps({"tool": "Write", "params": {"path": "outputs/score.json"}}),
        )
        for bad_in in bad_payloads:
            code, out, err = self._run_hook_direct(bad_in)
            self.assertEqual(code, 2, f"Expected exit 2 for {bad_in!r}, got {code}")
            self.assertEqual(out, "")
            self.assertTrue(err.strip(), f"Expected stderr diagnostic for {bad_in!r}")

            c_code, c_out, c_err = self._run_claude_hook_cmd(bad_in)
            self.assertEqual(c_code, 2, f"Claude hook must exit 2 on {bad_in!r}, got {c_code}")
            self.assertEqual(c_out, "")
            self.assertTrue(c_err.strip())

            x_code, x_out, x_err = self._run_codex_hook_cmd(bad_in)
            self.assertEqual(x_code, 2, f"Codex hook must exit 2 on {bad_in!r}, got {x_code}")
            self.assertEqual(x_out, "")
            self.assertTrue(x_err.strip())

            # Antigravity hooks.json returns exit 0 with force_ask (never silent {})
            a_code, a_out, a_err = self._run_hook_cmd(bad_in)
            self.assertEqual(a_code, 0, a_err)
            self.assertTrue(a_err.strip())
            self.assertEqual(json.loads(a_out).get("decision"), "force_ask")

        # Verify exit code 2 is preserved even when `python` is absent from PATH (only `python3` + `sh`)
        if os.name == "posix":
            py3 = shutil.which("python3")
            sh_bin = shutil.which("sh")
            if py3 and sh_bin:
                with tempfile.TemporaryDirectory() as td:
                    bin_dir = Path(td) / "bin"
                    bin_dir.mkdir()
                    os.symlink(py3, bin_dir / "python3")
                    os.symlink(sh_bin, bin_dir / "sh")
                    no_python_env = {"PATH": str(bin_dir)}
                    c_code, c_out, c_err = self._run_claude_hook_cmd('{"unknown": 1}', extra_env=no_python_env)
                    self.assertEqual(c_code, 2, f"Expected exit 2 without python on PATH, got {c_code}: {c_err}")
                    self.assertEqual(c_out, "")
                    x_code, x_out, x_err = self._run_codex_hook_cmd('{"unknown": 1}', extra_env=no_python_env)
                    self.assertEqual(x_code, 2, f"Expected exit 2 without python on PATH, got {x_code}: {x_err}")
                    self.assertEqual(x_out, "")

    def test_claude_code_hooks_json_write_edit_multiedit_and_bash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            study = Path(td) / "topic-a" / "01-baseline"
            (study / "inputs").mkdir(parents=True)
            _write_study(
                study,
                study_json={"schema_version": "0.1", "study_id": "topic-a/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {"hashes": {"study.json": "abc"}}},
            )

            # Write to outputs/score.json -> hookSpecificOutput permissionDecision=deny
            p_write = {
                "cwd": str(study),
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": "outputs/score.json"},
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_write))
            self.assertEqual(code, 0, err)
            parsed = json.loads(out)["hookSpecificOutput"]
            self.assertEqual(parsed["hookEventName"], "PreToolUse")
            self.assertEqual(parsed["permissionDecision"], "deny")
            self.assertIn("auto-generated", parsed["permissionDecisionReason"])

            # Edit on frozen inputs/ -> permissionDecision=ask
            p_edit = {
                "cwd": str(study),
                "tool_name": "Edit",
                "tool_input": {"file_path": "inputs/queries.json"},
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_edit))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

            # MultiEdit with edits list -> catches protected path
            p_multi = {
                "cwd": str(study),
                "tool_name": "MultiEdit",
                "tool_input": {
                    "edits": [
                        {"file_path": "STUDY.md"},
                        {"file_path": "manifest.lock.json"},
                    ]
                },
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_multi))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Non-study file -> {}
            p_safe = {
                "cwd": td,
                "tool_name": "Write",
                "tool_input": {"file_path": "notes.md"},
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_safe))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {})

            # Claude Bash: study-folio freeze --force -> ask; uvx study-folio verify -> {}
            p_force = {
                "cwd": td,
                "tool_name": "Bash",
                "tool_input": {"command": "study-folio freeze topic-a/01-baseline --force"},
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_force))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

            p_verify = {
                "cwd": td,
                "tool_name": "Bash",
                "tool_input": {"command": "uvx study-folio verify topic-a/01-baseline"},
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_verify))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {})

    def test_codex_cli_hooks_json_apply_patch_and_bash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            study = Path(td) / "topic-a" / "01-baseline"
            (study / "inputs").mkdir(parents=True)
            _write_study(
                study,
                study_json={"schema_version": "0.1", "study_id": "topic-a/01"},
                lock_json={"schema_version": "0.1", "protocol_lock": {"hashes": {"study.json": "abc"}}},
            )

            # Multi-file apply_patch touching notes.md + outputs/score.json -> deny
            p_deny = {
                "cwd": str(study),
                "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": (
                        "*** Update File: notes.md\n@@ -1 +1 @@\n-a\n+b\n"
                        "*** Update File: outputs/score.json\n@@ -1 +1 @@\n-{}\n+{}\n"
                    )
                },
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_deny))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Add File in frozen inputs/ -> Codex maps force_ask to deny
            p_add_input = {
                "cwd": str(study),
                "tool_name": "apply_patch",
                "tool_input": {"command": "*** Add File: inputs/new.json\n+{}\n"},
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_add_input))
            self.assertEqual(code, 0, err)
            parsed_add = json.loads(out)["hookSpecificOutput"]
            self.assertEqual(parsed_add["permissionDecision"], "deny")
            self.assertIn("does not support 'ask'", parsed_add["permissionDecisionReason"])

            # Codex Bash freeze --force -> deny
            p_bash_force = {
                "cwd": td,
                "tool_name": "Bash",
                "tool_input": {"command": "python3 -m study_folio freeze topic-a/01-baseline --force"},
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_bash_force))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Quoted unified diff path with spaces -> deny
            spaced_study = Path(td) / "my study" / "01-baseline"
            _write_study(spaced_study, study_json={"schema_version": "0.1", "study_id": "my-study/01"})
            p_quoted_diff = {
                "cwd": td,
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": (
                        '--- "a/my study/01-baseline/outputs/score.json"\n'
                        '+++ "b/my study/01-baseline/outputs/score.json"\n'
                        "@@ -1 +1 @@\n-{}\n+{}\n"
                    )
                },
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_quoted_diff))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Unified diff containing Codex header text in another hunk still inspects unified diff headers -> deny
            p_shadow = {
                "cwd": str(study),
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": (
                        "--- a/STUDY.md\n+++ b/STUDY.md\n@@ -1 +1 @@\n+*** Update File: notes.md\n"
                        "--- a/outputs/score.json\n+++ b/outputs/score.json\n@@ -1 +1 @@\n-{}\n+{}\n"
                    )
                },
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_shadow))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Unrecognized non-empty apply_patch tool_input schema fails closed (exit 2)
            p_bad_patch = {
                "cwd": str(study),
                "tool_name": "apply_patch",
                "tool_input": {"patchText": "*** Update File: outputs/score.json\n"},
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_bad_patch))
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("apply_patch", err)

            # Multi-path-key tool_input inspects all matching keys (not just the first)
            p_multi_key = {
                "cwd": str(study),
                "tool_name": "Write",
                "tool_input": {"path": "STUDY.md", "file_path": "outputs/score.json"},
            }
            code, out, err = self._run_claude_hook_cmd(json.dumps(p_multi_key))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Move to manifest.lock.json -> deny
            p_move = {
                "cwd": str(study),
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": "*** Update File: STUDY.md\n*** Move to: manifest.lock.json\n@@ -1 +1 @@\n-a\n+b\n"
                },
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_move))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

            # Safe patch -> {}
            p_safe = {
                "cwd": str(study),
                "tool_name": "apply_patch",
                "tool_input": {"command": "*** Update File: STUDY.md\n@@ -1 +1 @@\n-a\n+b\n"},
            }
            code, out, err = self._run_codex_hook_cmd(json.dumps(p_safe))
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
