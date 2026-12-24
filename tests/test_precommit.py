#!/usr/bin/env python3
"""Pure-stdlib unittest suite for skills/study-folio/scripts/precommit.py.

Run via:
  python3 -m unittest discover -s tests -p 'test_*.py' -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "study-folio" / "scripts"
EXAMPLE_TOPIC = REPO_ROOT / "skills" / "study-folio" / "_example" / "multi-agency-override"
sys.path.insert(0, str(SCRIPTS_DIR))
import ledger  # noqa: E402
import precommit  # noqa: E402


def _make_unfrozen_study(study_dir: Path, study_id: str) -> None:
    (study_dir / "inputs").mkdir(parents=True, exist_ok=True)
    (study_dir / "outputs").mkdir(parents=True, exist_ok=True)
    (study_dir / "study.json").write_text(
        json.dumps(
            {
                "schema_version": "0.1",
                "study_id": study_id,
                "question": "Does treatment beat baseline?",
                "determinism": {"pythonhashseeds": [1, 2]},
                "arms": ["arm_baseline", "arm_treatment"],
                "gates": {"min_primary_score": 0.8},
            }
        ),
        encoding="utf-8",
    )
    (study_dir / "score_study.py").write_text(ledger.STARTER_SCORER_TEMPLATE, encoding="utf-8")


class TestPrecommitWrapper(unittest.TestCase):
    """Tests for precommit.py verify and index commands."""

    def test_verify_pass_tamper_missing_raw_and_skip_preruns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            topic = root / "multi-agency-override"
            shutil.copytree(EXAMPLE_TOPIC, topic)
            verified_study = topic / "01-single-pass-hybrid"

            # 1. Verified study with changed file passes
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc = precommit.main(["verify", str(verified_study / "study.json")])
            self.assertEqual(rc, 0, out_buf.getvalue())
            self.assertIn("VERIFY PASS", out_buf.getvalue())

            # 2. Tampering study.json causes verify failure (preserve raw LF bytes on restore)
            sj = verified_study / "study.json"
            original_sj_bytes = sj.read_bytes()
            sj.write_bytes(original_sj_bytes.replace(b"1.15", b"1.30"))
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_tamper = precommit.main(["verify", str(verified_study / "study.json")])
            self.assertEqual(rc_tamper, 1)
            self.assertIn("protocol_lock violation", err_buf.getvalue())
            sj.write_bytes(original_sj_bytes)

            # 3. Verified study with deleted outputs/raw_results.json still runs verify and fails
            raw_file = verified_study / "outputs" / "raw_results.json"
            raw_backup = raw_file.read_bytes()
            raw_file.unlink()
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_missing_raw = precommit.main(["verify", str(raw_file)])
            self.assertEqual(rc_missing_raw, 1)
            raw_file.write_bytes(raw_backup)

            # 4. Frozen pre-run study (no outputs yet) is skipped cleanly
            prerun = topic / "02-prerun"
            _make_unfrozen_study(prerun, "multi-agency-override/02")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ledger.main(["freeze", str(prerun)]), 0)

            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc_prerun = precommit.main(["verify", str(prerun / "study.json")])
            self.assertEqual(rc_prerun, 0)
            self.assertIn("SKIP (frozen pre-run study without outputs)", out_buf.getvalue())

            # 5. Unfrozen study and scratch/ study are ignored
            unfrozen = topic / "03-unfrozen"
            _make_unfrozen_study(unfrozen, "multi-agency-override/03")
            scratch_study = root / "scratch" / "01-proto"
            shutil.copytree(verified_study, scratch_study)
            (scratch_study / "study.json").write_text("{corrupt", encoding="utf-8")
            self.assertEqual(
                precommit.main(
                    [
                        "verify",
                        str(unfrozen / "study.json"),
                        str(scratch_study / "study.json"),
                    ]
                ),
                0,
            )

            # 6. --all --root scans canonical non-exempt studies only (ignores broken scratch/)
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc_all = precommit.main(["verify", "--all", "--root", str(root)])
            self.assertEqual(rc_all, 0, out_buf.getvalue())
            self.assertIn("VERIFY PASS", out_buf.getvalue())
            self.assertIn("SKIP (frozen pre-run study without outputs)", out_buf.getvalue())

    def test_verify_check_mode_corrupt_or_missing_lock_and_mount_under_scratch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            topic = root / "multi-agency-override"
            shutil.copytree(EXAMPLE_TOPIC, topic)
            study = topic / "01-single-pass-hybrid"

            # --check passes on clean verified study
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc = precommit.main(["verify", "--check", "--all", "--root", str(root)])
            self.assertEqual(rc, 0, out_buf.getvalue())
            self.assertIn("VERIFY CHECK PASS", out_buf.getvalue())

            # Tampered outputs/score.json -> --check fails (1) and does NOT overwrite disk
            score_path = study / "outputs" / "score.json"
            orig_score = score_path.read_bytes()
            score_doc = json.loads(orig_score.decode("utf-8"))
            score_doc["verdict"] = "PASS"
            fake_score = json.dumps(score_doc).encode("utf-8")
            score_path.write_bytes(fake_score)
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_bad_score = precommit.main(["verify", "--check", "--all", "--root", str(root)])
            self.assertEqual(rc_bad_score, 1)
            self.assertIn("outputs/score.json", err_buf.getvalue())
            self.assertEqual(score_path.read_bytes(), fake_score)
            score_path.write_bytes(orig_score)

            # Tampered outputs/RESULTS.md -> --check fails (1) and does NOT overwrite disk
            results_path = study / "outputs" / "RESULTS.md"
            orig_results = results_path.read_bytes()
            results_path.write_bytes(b"# Fake PASS report\n")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_bad_results = precommit.main(["verify", "--check", str(results_path)])
            self.assertEqual(rc_bad_results, 1)
            self.assertIn("outputs/RESULTS.md", err_buf.getvalue())
            self.assertEqual(results_path.read_bytes(), b"# Fake PASS report\n")
            results_path.write_bytes(orig_results)

            # Corrupt manifest.lock.json must fail loudly (never silently skipped!)
            lock_path = study / "manifest.lock.json"
            orig_lock = lock_path.read_bytes()
            lock_path.write_text("<<<<<<< HEAD\n{corrupt\n", encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_corrupt_lock = precommit.main(["verify", "--check", str(lock_path)])
            self.assertEqual(rc_corrupt_lock, 1)
            self.assertIn("manifest.lock.json", err_buf.getvalue())

            # Deleted manifest.lock.json alongside outputs/score.json must also fail loudly
            lock_path.unlink()
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_missing_lock = precommit.main(["verify", "--check", str(study / "study.json")])
            self.assertEqual(rc_missing_lock, 1)
            self.assertIn("manifest.lock.json", err_buf.getvalue())
            lock_path.write_bytes(orig_lock)

            # Canonical repo mounted under <tmp>/scratch/<topic>/<study> (outside cwd) is NOT falsely exempted
            mount_study = root / "scratch" / "multi-agency-override" / "01-single-pass-hybrid"
            shutil.copytree(study, mount_study)
            sj = mount_study / "study.json"
            sj.write_text(sj.read_text(encoding="utf-8").replace("1.15", "1.30"), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_mount = precommit.main(["verify", "--check", str(sj)])
            self.assertEqual(rc_mount, 1)
            self.assertIn("protocol_lock violation", err_buf.getvalue())

    def test_index_discovery_explicit_root_corrupt_topic_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            topic = root / "multi-agency-override"
            shutil.copytree(EXAMPLE_TOPIC, topic)
            study = topic / "01-single-pass-hybrid"

            # A missing TOPICS_INDEX.md fails
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                self.assertEqual(precommit.main(["index", "--root", str(root)]), 1)
            self.assertIn("TOPICS_INDEX.md is missing", err_buf.getvalue())
            shutil.copy(EXAMPLE_TOPIC.parent / "TOPICS_INDEX.md", root / "TOPICS_INDEX.md")

            # Auto-discovers portfolio root from changed file inside topic/study
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc = precommit.main(["index", str(study / "outputs" / "score.json")])
            self.assertEqual(rc, 0, out_buf.getvalue())
            self.assertIn("Portfolio verification CHECK PASS", out_buf.getvalue())

            # Explicit --root
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc_root = precommit.main(["index", "--root", str(root)])
            self.assertEqual(rc_root, 0, out_buf.getvalue())
            self.assertIn("Portfolio verification CHECK PASS", out_buf.getvalue())

            # Tampered TOPICS_INDEX.md fails precommit index without overwriting disk
            idx_path = root / "TOPICS_INDEX.md"
            idx_path.write_bytes(b"# tampered\n")
            for idx_argv in (["index", str(idx_path)], ["index", "--root", str(root)]):
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_idx = precommit.main(idx_argv)
                self.assertEqual(rc_idx, 1)
                self.assertIn("TOPICS_INDEX.md", err_buf.getvalue())
                self.assertEqual(idx_path.read_bytes(), b"# tampered\n")
            idx_path.unlink()

            # Corrupt topic.json in single-topic portfolio must fail (never silently pass!)
            tjson = topic / "topic.json"
            orig_topic = tjson.read_bytes()
            tjson.write_text("{corrupt", encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_bad_topic = precommit.main(["index", str(tjson)])
            self.assertEqual(rc_bad_topic, 1)
            self.assertIn("topic.json", err_buf.getvalue())
            tjson.write_bytes(orig_topic)

            # Tampered score.json fails index --verify
            score_path = study / "outputs" / "score.json"
            score_doc = json.loads(score_path.read_text(encoding="utf-8"))
            score_doc["verdict"] = "PASS"
            score_path.write_text(json.dumps(score_doc), encoding="utf-8")
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_bad = precommit.main(["index", str(study / "outputs" / "score.json")])
            self.assertEqual(rc_bad, 1)
            self.assertIn("Portfolio verification failed", err_buf.getvalue())

    def test_verify_all_covers_root_study_and_symlinked_studies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            real = Path(td) / "real"
            shutil.copytree(EXAMPLE_TOPIC, real / "topic")
            study = real / "topic" / "01-single-pass-hybrid"
            study_json = study / "study.json"
            study_json.write_text(study_json.read_text(encoding="utf-8").replace("1.15", "1.30"), encoding="utf-8")

            roots = [study]
            linked_study = Path(td) / "linked-study"
            (linked_study / "topic").mkdir(parents=True)
            linked_topic = Path(td) / "linked-topic"
            linked_topic.mkdir()
            try:
                (linked_study / "topic" / study.name).symlink_to(study, target_is_directory=True)
                (linked_topic / "topic").symlink_to(study.parent, target_is_directory=True)
                (study.parent / "loop").symlink_to(study.parent, target_is_directory=True)
                roots += [linked_study, linked_topic]
            except OSError:  # Windows without symlink rights
                pass
            for root in roots:
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    self.assertEqual(precommit.main(["verify", "--all", "--check", "--root", str(root)]), 1, root)
                self.assertIn("protocol_lock violation", err_buf.getvalue())

    def test_action_runs_python_isolated_from_the_checkout(self) -> None:
        action = (REPO_ROOT / "action.yml").read_text(encoding="utf-8")
        self.assertIn('"$PYTHON_BIN" -I - <<', action)

    def test_direct_script_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(EXAMPLE_TOPIC, root / "multi-agency-override")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "precommit.py"), "verify", "--check", "--all", "--root", str(root)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("VERIFY CHECK PASS", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
