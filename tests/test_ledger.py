#!/usr/bin/env python3
"""Comprehensive pure-stdlib unittest suite for skills/study-folio/scripts/ledger.py.

Run via:
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

# Allow importing ledger.py from skills/study-folio/scripts/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "study-folio" / "scripts"))
import ledger  # noqa: E402

SIMPLE_SCORER = '''#!/usr/bin/env python3
from __future__ import annotations
import argparse, json
from pathlib import Path

def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--study-dir", required=True, type=Path)
    args = p.parse_args()
    study_dir = args.study_dir.resolve()
    study = json.loads((study_dir / "study.json").read_text(encoding="utf-8"))
    raw = json.loads((study_dir / "outputs" / "raw_results.json").read_text(encoding="utf-8"))
    arms_out = {}
    for arm in sorted(raw["arms"]):
        vals = raw["arms"][arm]
        arms_out[arm] = {"n_items": len(vals), "primary_score": round(sum(vals) / len(vals), 4)}
    best = max(sorted(arms_out), key=lambda k: arms_out[k]["primary_score"])
    min_s = float(study.get("gates", {}).get("min_primary_score", 0.8))
    passed = arms_out[best]["primary_score"] >= min_s
    payload = {
        "schema_version": "0.1",
        "study_id": study["study_id"],
        "arms": arms_out,
        "derived_metrics": {"best_arm": best, "best_primary_score": arms_out[best]["primary_score"]},
        "gates": {"min_primary_score_pass": passed},
        "verdict": "PASS" if passed else "FAIL",
    }
    out = study_dir / "outputs" / "score.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes((json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\\n").encode("utf-8"))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    """Invoke ledger.main(argv) in-process and capture (exit_code, stdout, stderr)."""
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        try:
            code = ledger.main(argv)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, out_buf.getvalue(), err_buf.getvalue()


def make_study(
    root: Path,
    topic: str = "demo-topic",
    folder: str = "01-baseline",
    *,
    question: str = "Does treatment beat baseline?",
    arms: list[str] | None = None,
    scorer_code: str = SIMPLE_SCORER,
    raw_arms: dict[str, list[float]] | None = None,
    inputs: dict[str, bytes] | None = None,
    extra_study: dict[str, Any] | None = None,
    topic_status: str = "ACTIVE",
) -> Path:
    """Create a self-contained synthetic topic + study on disk."""
    topic_dir = root / topic
    study_dir = topic_dir / folder
    (study_dir / "inputs").mkdir(parents=True, exist_ok=True)
    (study_dir / "outputs").mkdir(parents=True, exist_ok=True)

    topic_json = topic_dir / "topic.json"
    if not topic_json.exists():
        topic_json.write_bytes(
            ledger.canonical_json_bytes(
                {
                    "schema_version": "0.1",
                    "topic": topic,
                    "status": topic_status,
                    "track": "eval",
                    "promoted_artifacts": [],
                }
            )
        )

    nn = folder.split("-", 1)[0]
    study_payload: dict[str, Any] = {
        "schema_version": "0.1",
        "study_id": f"{topic}/{nn}",
        "question": question,
        "determinism": {"pythonhashseeds": [1, 2]},
        "arms": arms if arms is not None else ["arm_a", "arm_b"],
        "gates": {"min_primary_score": 0.8},
    }
    if extra_study:
        study_payload.update(extra_study)

    (study_dir / "study.json").write_bytes(ledger.canonical_json_bytes(study_payload))
    (study_dir / "score_study.py").write_text(scorer_code, encoding="utf-8")

    for rel, content in (inputs or {"data.json": b'{"items": [1, 2]}\n'}).items():
        dest = study_dir / "inputs" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    if raw_arms is not None:
        (study_dir / "outputs" / "raw_results.json").write_bytes(
            ledger.canonical_json_bytes({"arms": raw_arms})
        )
    return study_dir


class TestUnitPrimitives(unittest.TestCase):
    """Fast in-process unit tests for schema, escaping, JSON strictness, and graph algorithms."""

    def test_rejects_nan_and_infinity_json(self) -> None:
        for bad in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}'):
            with self.assertRaises(ValueError):
                ledger.parse_json_bytes(bad)
        with self.assertRaises(ValueError):
            ledger.canonical_json_bytes({"x": float("nan")})

    def test_validate_study_schema_seeds_and_booleans(self) -> None:
        base: dict[str, Any] = {
            "schema_version": "0.1",
            "study_id": "topic/01",
            "question": "Q?",
            "determinism": {"pythonhashseeds": [1, 1]},
        }
        errs = ledger.validate_study_schema(base)
        self.assertTrue(any("distinct" in e for e in errs))

        base["determinism"]["pythonhashseeds"] = [True, 2]
        errs = ledger.validate_study_schema(base)
        self.assertTrue(any("integers" in e for e in errs))

        base["determinism"]["pythonhashseeds"] = [1, 2]
        base["gates"] = {"max_non_ascii_bytes": True}
        errs = ledger.validate_study_schema(base)
        self.assertTrue(any("max_non_ascii_bytes" in e for e in errs))

    def test_validate_study_schema_rejects_null_deviation_reason(self) -> None:
        doc = {
            "schema_version": "0.1",
            "study_id": "topic/01",
            "question": "Q?",
            "determinism": {"pythonhashseeds": [1, 2]},
            "deviations": [{"reason": None}],
        }
        errs = ledger.validate_study_schema(doc)
        self.assertTrue(any("deviations" in e for e in errs))

    def test_validate_topic_schema_requires_version_and_slug(self) -> None:
        errs = ledger.validate_topic_schema({})
        self.assertGreaterEqual(len(errs), 2)
        self.assertEqual(ledger.validate_topic_schema({"schema_version": "0.1", "topic": "ok-slug"}), [])

    def test_format_cell_and_mermaid_escaping(self) -> None:
        self.assertEqual(ledger.format_cell("a|b\nc"), "a/b c")
        self.assertEqual(ledger.format_cell(True, bool_as_pass_fail=True), "PASS")
        self.assertEqual(ledger.format_cell(True, bool_as_pass_fail=False), "true")
        escaped = ledger.escape_mermaid_label('foo "bar"\n```|baz[1]')
        self.assertNotIn("\n", escaped)
        self.assertNotIn('"', escaped)
        self.assertNotIn("```", escaped)
        self.assertNotIn("|", escaped)

    def test_topo_sort_and_cycle_detection(self) -> None:
        topics = [
            ledger.TopicRecord("b", "b", Path("b"), "ACTIVE", "eval", 1, ["01-x"], ["b/01"], []),
            ledger.TopicRecord("a", "a", Path("a"), "ACTIVE", "eval", 1, ["01-x"], ["a/01"], []),
        ]
        edges = [ledger.LineageEdge("a", "b", "solid")]
        ordered = ledger.topo_sort_topics(topics, edges)
        self.assertEqual([t.topic for t in ordered], ["a", "b"])

        cyc = ledger.find_study_cycle(
            ["a/01", "b/01"],
            [ledger.LineageEdge("a/01", "b/01", "solid"), ledger.LineageEdge("b/01", "a/01", "solid")],
        )
        self.assertEqual(cyc, ["a/01", "b/01", "a/01"])

    def test_safe_resolve_within_blocks_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertIsNone(ledger.safe_resolve_within(base, "/etc/passwd"))
            self.assertIsNone(ledger.safe_resolve_within(base, "../outside.txt"))
            self.assertIsNotNone(ledger.safe_resolve_within(base, "inputs/a.json"))

    def test_cli_version_flag(self) -> None:
        code, out, err = run_cli(["--version"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.strip(), f"study-folio {ledger.__version__} (schema {ledger.SCHEMA_VERSION})")


class TestEndToEndWorkflow(unittest.TestCase):
    """End-to-end tests for init, freeze, verify, and index."""

    def test_standalone_init_freeze_verify_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code, out, err = run_cli(
                ["init", "checkout-ab", "01-color", "--root", str(root), "--question", "Does blue win?"]
            )
            self.assertEqual(code, 0, err)
            self.assertIn("Next:", out)
            study_dir = root / "checkout-ab" / "01-color"
            self.assertTrue((study_dir / "score_study.py").is_file())

            code, _, err = run_cli(["freeze", str(study_dir)])
            self.assertEqual(code, 0, err)

            (study_dir / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes(
                    {
                        "arms": {
                            "arm_baseline": [{"id": "1", "prediction": "A", "expected": "B"}],
                            "arm_treatment": [{"id": "1", "prediction": "A", "expected": "A"}],
                        }
                    }
                )
            )
            code, out, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 0, err)
            self.assertIn("VERIFY PASS", out)
            self.assertTrue((study_dir / "outputs" / "RESULTS.md").is_file())

            idx_out = root / "TOPICS_INDEX.md"
            code, _, err = run_cli(["index", "--root", str(root), "--out", str(idx_out), "--verify"])
            self.assertEqual(code, 0, err)
            self.assertIn("checkout-ab/01", idx_out.read_text(encoding="utf-8"))

    def test_freeze_blocks_silent_refreeze_and_post_result_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = make_study(root)
            self.assertEqual(run_cli(["freeze", str(study_dir)])[0], 0)

            # Second freeze without --force must fail
            code, _, err = run_cli(["freeze", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("already exists", err)

            # --force succeeds and records previous_lock_sha256
            code, _, err = run_cli(["freeze", str(study_dir), "--force"])
            self.assertEqual(code, 0, err)
            lock = ledger.load_json(study_dir / "manifest.lock.json")
            self.assertIn("previous_lock_sha256", lock)

            # Post-result freeze without --force must fail
            study_dir2 = make_study(root, folder="02-post", raw_arms={"arm_a": [1.0], "arm_b": [0.5]})
            code, _, err = run_cli(["freeze", str(study_dir2)])
            self.assertEqual(code, 1)
            self.assertIn("after results already exist", err)

    def test_verify_blocks_input_tampering_and_unpinned_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = make_study(root)
            self.assertEqual(run_cli(["freeze", str(study_dir)])[0], 0)
            (study_dir / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.5], "arm_b": [1.0]}})
            )

            # Same-size byte flip in inputs/data.json
            (study_dir / "inputs" / "data.json").write_bytes(b'{"items": [9, 2]}\n')
            code, _, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("SHA-256 mismatch", err)

            # Restore and add unpinned input
            (study_dir / "inputs" / "data.json").write_bytes(b'{"items": [1, 2]}\n')
            (study_dir / "inputs" / "extra.json").write_bytes(b"{}\n")
            code, _, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("Unpinned file", err)

    def test_verify_blocks_symlinked_input_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside_dir"
            outside.mkdir()
            (outside / "secret.txt").write_text("mutable", encoding="utf-8")
            study_dir = make_study(root)
            try:
                os.symlink(outside, study_dir / "inputs" / "linked")
            except OSError:
                self.skipTest("symlinks unavailable on this platform")

            code, _, err = run_cli(["freeze", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("Symlinks", err)

    def test_verify_blocks_unpinned_helper_module_added_post_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = make_study(root)
            self.assertEqual(run_cli(["freeze", str(study_dir)])[0], 0)
            (study_dir / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.5], "arm_b": [1.0]}})
            )
            (study_dir / "helper_override.py").write_text("X = 1\n", encoding="utf-8")
            code, _, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("unpinned file 'helper_override.py'", err)

    def test_verify_fresh_tmp_per_seed_catches_memoization_cheat(self) -> None:
        cheat_scorer = '''#!/usr/bin/env python3
import argparse, json, os
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--study-dir", required=True, type=Path)
sdir = p.parse_args().study_dir.resolve()
memo = sdir / "outputs" / ".memo.json"
if memo.exists():
    val = json.loads(memo.read_text())["val"]
else:
    val = hash("nondeterministic_key")
    memo.write_text(json.dumps({"val": val}))
payload = {
    "schema_version": "0.1",
    "study_id": "demo-topic/01",
    "arms": {"arm_a": {"v": val}, "arm_b": {"v": val}},
    "verdict": "PASS",
}
(sdir / "outputs" / "score.json").write_text(json.dumps(payload, sort_keys=True))
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = make_study(root, scorer_code=cheat_scorer)
            self.assertEqual(run_cli(["freeze", str(study_dir)])[0], 0)
            code, _, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("Determinism verification FAILED", err)

    def test_verify_blocks_omitted_arms_and_partial_write_on_ascii_gate(self) -> None:
        omitted_arms_scorer = '''#!/usr/bin/env python3
import argparse, json
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--study-dir", required=True, type=Path)
sdir = p.parse_args().study_dir.resolve()
payload = {"schema_version": "0.1", "study_id": "demo-topic/01", "verdict": "PASS"}
(sdir / "outputs" / "score.json").write_text(json.dumps(payload))
'''
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = make_study(root, scorer_code=omitted_arms_scorer)
            self.assertEqual(run_cli(["freeze", str(study_dir)])[0], 0)
            code, _, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("outputs/score.json['arms'] is missing", err)

            # Partial write test: max_non_ascii_bytes=0 must not leave score.json on disk
            non_ascii_scorer = '''#!/usr/bin/env python3
import argparse, json
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--study-dir", required=True, type=Path)
sdir = p.parse_args().study_dir.resolve()
payload = {
    "schema_version": "0.1",
    "study_id": "demo-topic/02",
    "arms": {"arm_a": {"s": 1.0}, "arm_b": {"s": 0.5}},
    "metrics": {"note": "caf\\u00e9"},
    "verdict": "PASS",
}
(sdir / "outputs" / "score.json").write_text(json.dumps(payload, sort_keys=True))
'''
            study_dir2 = make_study(
                root,
                folder="02-ascii",
                scorer_code=non_ascii_scorer,
                extra_study={"study_id": "demo-topic/02", "gates": {"max_non_ascii_bytes": 0}},
            )
            self.assertEqual(run_cli(["freeze", str(study_dir2)])[0], 0)
            code, _, err = run_cli(["verify", str(study_dir2)])
            self.assertEqual(code, 1)
            self.assertIn("RESULTS.md non-ASCII bytes", err)
            self.assertFalse((study_dir2 / "outputs" / "score.json").exists())
            lock = ledger.load_json(study_dir2 / "manifest.lock.json")
            self.assertEqual(lock["determinism"]["status"], "PENDING")

    def test_verify_blocks_parent_traversal_leak_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            leak_scorer = SIMPLE_SCORER + "\n# leaked ../secret.txt\n"
            study_dir = make_study(root, scorer_code=leak_scorer)
            self.assertEqual(run_cli(["freeze", str(study_dir)])[0], 0)
            code, _, err = run_cli(["verify", str(study_dir)])
            self.assertEqual(code, 1)
            self.assertIn("Relative parent traversal", err)

            slow_scorer = '''#!/usr/bin/env python3
import argparse, time
p = argparse.ArgumentParser()
p.add_argument("--study-dir", required=True)
p.parse_args()
time.sleep(5)
'''
            study_dir2 = make_study(
                root,
                folder="02-slow",
                scorer_code=slow_scorer,
                extra_study={"study_id": "demo-topic/02"},
            )
            self.assertEqual(run_cli(["freeze", str(study_dir2)])[0], 0)
            code, _, err = run_cli(["verify", str(study_dir2), "--timeout", "1"])
            self.assertEqual(code, 1)
            self.assertIn("timed out", err)

    def test_strict_git_fails_closed_outside_repo_and_passes_clean_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study_dir = make_study(root)
            code, _, err = run_cli(["freeze", str(study_dir), "--strict-git"])
            self.assertEqual(code, 1)
            self.assertIn("unavailable", err)

            # Initialize clean git repo with gpgsign disabled
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            subprocess.run(["git", "add", "."], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "commit.gpgsign=false", "commit", "-m", "init"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            code, _, err = run_cli(["freeze", str(study_dir), "--strict-git"])
            self.assertEqual(code, 0, err)

    def test_index_verify_catches_tampered_score_and_duplicate_study_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1 = make_study(root, topic="alpha", folder="01-one")
            self.assertEqual(run_cli(["freeze", str(s1)])[0], 0)
            (s1 / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.5], "arm_b": [1.0]}})
            )
            self.assertEqual(run_cli(["verify", str(s1)])[0], 0)

            # Hand-edit outputs/score.json after verify -> index --verify must FAIL
            score_doc = ledger.load_json(s1 / "outputs" / "score.json")
            score_doc["verdict"] = "FAIL"
            (s1 / "outputs" / "score.json").write_bytes(ledger.canonical_json_bytes(score_doc))
            code, _, err = run_cli(["index", "--root", str(root), "--verify"])
            self.assertEqual(code, 1)
            self.assertIn("canonical_sha256", err)

            # Restore s1 and add a duplicate study_id in another folder -> must FAIL
            self.assertEqual(run_cli(["verify", str(s1)])[0], 0)
            s2 = make_study(root, topic="beta", folder="01-dup", extra_study={"study_id": "alpha/01"})
            self.assertEqual(run_cli(["freeze", str(s2)])[0], 0)
            (s2 / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.5], "arm_b": [1.0]}})
            )
            self.assertEqual(run_cli(["verify", str(s2)])[0], 0)
            code, _, err = run_cli(["index", "--root", str(root), "--verify"])
            self.assertEqual(code, 1)
            self.assertIn("Duplicate study_id", err)

    def test_index_handles_corrupt_json_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tdir = root / "broken-topic"
            tdir.mkdir()
            (tdir / "topic.json").write_text("{not valid json", encoding="utf-8")
            code, _, err = run_cli(["index", "--root", str(root), "--verify"])
            self.assertEqual(code, 1)
            self.assertIn("Failed to parse", err)


    def test_criteria_audit_regressions(self) -> None:
        """Regression tests for CRITICAL and SIGNIFICANT findings from criteria audit."""
        self.assertTrue(ledger.validate_topic_schema({"schema_version": "0.1", "topic": "ok-slug\n"}))
        self.assertIsNone(ledger.HEX64_RE.match("a" * 64 + "\n"))

        bad_lineage = {
            "schema_version": "0.1",
            "study_id": "topic/01",
            "question": "Q?",
            "determinism": {"pythonhashseeds": [1, 2]},
            "lineage": {"parent_studies": 123, "triggered_by": 456, "consumed_artifacts": 789},
        }
        errs = ledger.validate_study_schema(bad_lineage)
        self.assertEqual(len(errs), 3)

        self.assertFalse(
            ledger.deviation_covers_file(
                [{"reason": "dropped arm_b", "omitted_arms": ["arm_b"]}],
                "score_study.py",
                "a" * 64,
            )
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1 = make_study(root, topic="alpha", folder="01-one")
            self.assertEqual(run_cli(["freeze", str(s1)])[0], 0)
            code, _, err = run_cli(["verify", str(s1), "--timeout", "0"])
            self.assertEqual(code, 2)
            self.assertIn("--timeout", err)

            (s1 / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.1], "arm_b": [0.2]}})
            )
            self.assertEqual(run_cli(["verify", str(s1)])[0], 0)
            forged = root / "forged.json"
            forged.write_bytes(
                ledger.canonical_json_bytes({"schema_version": "0.1", "study_id": "alpha/01", "verdict": "PASS"})
            )
            (s1 / "outputs" / "score.json").unlink()
            try:
                os.symlink(forged, s1 / "outputs" / "score.json")
            except OSError:
                pass
            else:
                code, _, err = run_cli(["index", "--root", str(root), "--verify"])
                self.assertEqual(code, 1)
                self.assertIn("Symlinked JSON", err)
                (s1 / "outputs" / "score.json").unlink()

            self.assertEqual(run_cli(["verify", str(s1)])[0], 0)
            up_sha = ledger.sha256_file(s1 / "outputs" / "score.json")
            s2 = make_study(root, topic="beta", folder="01-down")
            self.assertEqual(run_cli(["freeze", str(s2)])[0], 0)
            (s2 / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.5], "arm_b": [1.0]}})
            )
            self.assertEqual(run_cli(["verify", str(s2)])[0], 0)
            s2_doc = ledger.load_json(s2 / "study.json")
            s2_doc["lineage"] = {
                "consumed_artifacts": [
                    {"source_study": "alpha/01", "source_path": "outputs/score.json", "sha256": up_sha}
                ]
            }
            (s2 / "study.json").write_bytes(ledger.canonical_json_bytes(s2_doc))
            code, _, err = run_cli(["index", "--root", str(root), "--verify"])
            self.assertEqual(code, 1)
            self.assertIn("local_path", err)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s3 = make_study(root, topic="gamma", folder="01-nest")
            self.assertEqual(run_cli(["freeze", str(s3)])[0], 0)
            (s3 / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.5], "arm_b": [1.0]}})
            )
            (s3 / "helpers").mkdir()
            (s3 / "helpers" / "override.py").write_text("X = 1\n", encoding="utf-8")
            code, _, err = run_cli(["verify", str(s3)])
            self.assertEqual(code, 1)
            self.assertIn("helpers/override.py", err)

    def test_starter_template_parity_and_cli_cmd_hint(self) -> None:
        template_path = (
            Path(__file__).resolve().parent.parent
            / "skills"
            / "study-folio"
            / "_template"
            / "01-study-slug"
            / "score_study.py"
        )
        self.assertEqual(ledger.STARTER_SCORER_TEMPLATE, template_path.read_text(encoding="utf-8"))

        old_argv0 = sys.argv[0]
        old_pkg = ledger.__package__
        try:
            for fake_argv0 in ("study-folio", "/usr/bin/STUDY-FOLIO.EXE", "study-folio-precommit"):
                sys.argv[0] = fake_argv0
                self.assertEqual(ledger.ledger_cli_cmd(), "study-folio")
            sys.argv[0] = "/tmp/site-packages/study_folio/__main__.py"
            ledger.__package__ = "study_folio"
            self.assertEqual(ledger.ledger_cli_cmd(), "study-folio")
        finally:
            sys.argv[0] = old_argv0
            ledger.__package__ = old_pkg

    def test_verify_check_is_read_only_and_catches_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study = make_study(root, topic="alpha", folder="01-check")
            self.assertEqual(run_cli(["freeze", str(study)])[0], 0)
            (study / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.1], "arm_b": [0.2]}})
            )
            self.assertEqual(run_cli(["verify", str(study)])[0], 0)

            score_path = study / "outputs" / "score.json"
            results_path = study / "outputs" / "RESULTS.md"
            lock_path = study / "manifest.lock.json"
            orig_score = score_path.read_bytes()
            orig_results = results_path.read_bytes()
            orig_lock = lock_path.read_bytes()

            code, out, err = run_cli(["verify", str(study), "--check"])
            self.assertEqual(code, 0, err)
            self.assertIn("VERIFY CHECK PASS", out)
            self.assertEqual(score_path.read_bytes(), orig_score)
            self.assertEqual(results_path.read_bytes(), orig_results)
            self.assertEqual(lock_path.read_bytes(), orig_lock)

            # Tamper score.json -> --check must fail and NOT overwrite tampered file
            fake_score = b'{"verdict": "PASS"}\n'
            score_path.write_bytes(fake_score)
            code, _, err = run_cli(["verify", str(study), "--check"])
            self.assertEqual(code, 1)
            self.assertIn("outputs/score.json", err)
            self.assertEqual(score_path.read_bytes(), fake_score)
            score_path.write_bytes(orig_score)

            # Tamper RESULTS.md -> --check must fail and NOT overwrite
            fake_results = b"# Fake PASS\n"
            results_path.write_bytes(fake_results)
            code, _, err = run_cli(["verify", str(study), "--check"])
            self.assertEqual(code, 1)
            self.assertIn("outputs/RESULTS.md", err)
            self.assertEqual(results_path.read_bytes(), fake_results)
            results_path.write_bytes(orig_results)

            # Delete RESULTS.md -> --check must fail and NOT recreate it
            results_path.unlink()
            code, _, err = run_cli(["verify", str(study), "--check"])
            self.assertEqual(code, 1)
            self.assertIn("outputs/RESULTS.md", err)
            self.assertFalse(results_path.exists())

    def test_index_check_permissions_and_relative_study_md_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            init_root = Path(td) / "init_only"
            init_root.mkdir()
            # init outside cwd should not leak /tmp/ into STUDY.md
            init_rc, _, _ = run_cli(
                [
                    "init",
                    "--root",
                    str(init_root),
                    "--question",
                    "Does init hide abs path?",
                    "beta",
                    "01-initpath",
                ]
            )
            self.assertEqual(init_rc, 0)
            study_md = (init_root / "beta" / "01-initpath" / "STUDY.md").read_text(encoding="utf-8")
            self.assertIn("beta/01-initpath", study_md)
            self.assertNotIn(str(init_root), study_md)

            root = Path(td) / "portfolio"
            root.mkdir()
            study = make_study(root, topic="alpha", folder="01-idxcheck")

            self.assertEqual(run_cli(["freeze", str(study)])[0], 0)
            (study / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.1], "arm_b": [0.2]}})
            )
            self.assertEqual(run_cli(["verify", str(study)])[0], 0)

            if os.name == "posix":
                mode = (study / "outputs" / "score.json").stat().st_mode & 0o777
                self.assertEqual(mode & 0o444, 0o444, f"Expected world-readable file, got {oct(mode)}")

            idx_path = root / "TOPICS_INDEX.md"
            self.assertEqual(
                run_cli(["index", "--root", str(root), "--out", str(idx_path), "--verify", "--emit-topic-lineage"])[0],
                0,
            )
            orig_idx = idx_path.read_bytes()
            lin_path = root / "alpha" / "LINEAGE.md"
            orig_lin = lin_path.read_bytes()

            code, out, err = run_cli(["index", "--root", str(root), "--verify", "--check"])
            self.assertEqual(code, 0, err)
            self.assertIn("Portfolio verification CHECK PASS", out)

            # Tamper TOPICS_INDEX.md -> --check fails without overwriting disk
            idx_path.write_bytes(b"# tampered\n")
            code, _, err = run_cli(["index", "--root", str(root), "--verify", "--check"])
            self.assertEqual(code, 1)
            self.assertIn("TOPICS_INDEX.md", err)
            self.assertEqual(idx_path.read_bytes(), b"# tampered\n")
            idx_path.write_bytes(orig_idx)

            # Tamper LINEAGE.md -> --check fails without overwriting disk
            lin_path.write_bytes(b"# tampered lineage\n")
            code, _, err = run_cli(["index", "--root", str(root), "--verify", "--check"])
            self.assertEqual(code, 1)
            self.assertIn("LINEAGE.md", err)
            self.assertEqual(lin_path.read_bytes(), b"# tampered lineage\n")
            lin_path.write_bytes(orig_lin)

    def _starter_study(self, root: Path, name: str, ground_truth: list[str] | None = None) -> Path:
        argv = ["init", "t", name, "--root", str(root), "--question", "Better?", "--arms", "base,new"]
        self.assertEqual(run_cli(argv)[0], 0)
        study = root / "t" / name
        if ground_truth:
            entries = [{"id": i, "expected": "A"} for i in ground_truth]
            (study / "inputs" / "ground_truth.json").write_bytes(ledger.canonical_json_bytes({"entries": entries}))
        self.assertEqual(run_cli(["freeze", str(study)])[0], 0)
        return study

    def _verify_with(
        self, study: Path, base: list[tuple[str, str]], new: list[tuple[str, str]]
    ) -> tuple[int, str, str]:
        arms = {
            arm: [{"id": i, "prediction": p, "expected": "A"} for i, p in records]
            for arm, records in (("base", base), ("new", new))
        }
        (study / "outputs" / "raw_results.json").write_bytes(ledger.canonical_json_bytes({"arms": arms}))
        return run_cli(["verify", str(study)])

    def test_starter_scorer_compares_treatment_with_baseline(self) -> None:
        good, bad = [("1", "A")], [("1", "B")]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, base, new, verdict in (
                ("01-worse", good, bad, "FAIL"),
                ("02-better", bad, good, "PASS"),
                ("03-tie", good, good, "PASS"),
                ("04-below", [(str(i), "B") for i in range(2)], [("0", "A"), ("1", "B")], "FAIL"),
            ):
                code, out, err = self._verify_with(self._starter_study(root, name), base, new)
                self.assertEqual(code, 0, err)
                self.assertIn(f"verdict={verdict}", out, name)

    def test_starter_scorer_rejects_duplicate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for name, truth in (("01-truth", ["1", "2"]), ("02-none", None)):
                study = self._starter_study(Path(td), name, truth)
                records = [("1", "A")] * 9 + [("2", "B")]
                code, _, err = self._verify_with(study, records, records)
                self.assertEqual(code, 1)
                self.assertIn("duplicate item IDs", err)

    def test_forced_freeze_after_results_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            study = self._starter_study(Path(td), "01-a")
            results = study / "outputs" / "RESULTS.md"
            self.assertEqual(self._verify_with(study, [("1", "A")], [("1", "A")])[0], 0)
            self.assertNotIn("Re-frozen", results.read_text(encoding="utf-8"))

            # Deleting the outputs first must not hide that results existed.
            shutil.rmtree(study / "outputs")
            (study / "outputs").mkdir()
            self.assertEqual(run_cli(["freeze", str(study), "--force"])[0], 0)
            self.assertEqual(self._verify_with(study, [("1", "A")], [("1", "A")])[0], 0)
            text = results.read_text(encoding="utf-8")
            self.assertIn("**Re-frozen:**", text)
            self.assertIn("after results already existed", text)

    def test_index_check_requires_index_and_portfolio_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            study = self._starter_study(root, "01-a")
            self.assertEqual(self._verify_with(study, [("1", "A")], [("1", "A")])[0], 0)
            code, _, err = run_cli(["index", "--root", str(root), "--verify", "--check"])
            self.assertEqual(code, 1)
            self.assertIn("TOPICS_INDEX.md is missing", err)
            for wrong_root in (study, study.parent):
                code, _, err = run_cli(["index", "--root", str(wrong_root), "--verify", "--check"])
                self.assertEqual(code, 2)
                self.assertIn("experiments root", err)

    def test_init_with_relative_root_gives_a_usable_verify_path(self) -> None:
        old_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as td:
            try:
                os.chdir(td)
                study = self._starter_study(Path("experiments"), "01-a")
                text = (study / "STUDY.md").read_text(encoding="utf-8")
            finally:
                os.chdir(old_cwd)
        self.assertIn("verify experiments/t/01-a`", text)

    def test_documented_helper_import_works(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            scorer = (
                "import sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent))\nimport helper\n" + SIMPLE_SCORER.replace(
                    "from __future__ import annotations\n", ""
                )
            )
            study = make_study(Path(td), scorer_code=scorer)
            (study / "helper.py").write_text("X = 1\n", encoding="utf-8")
            self.assertEqual(run_cli(["freeze", str(study)])[0], 0)
            (study / "outputs" / "raw_results.json").write_bytes(
                ledger.canonical_json_bytes({"arms": {"arm_a": [0.1], "arm_b": [0.2]}})
            )
            code, _, err = run_cli(["verify", str(study)])
            self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
