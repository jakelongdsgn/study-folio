#!/usr/bin/env python3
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
    return (json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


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
