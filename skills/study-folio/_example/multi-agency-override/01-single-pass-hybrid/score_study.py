#!/usr/bin/env python3
"""Study-specific deterministic scorer for multi-agency-override/01 (study-folio)."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def score_records(records: list[dict[str, Any]], ground_truth: dict[str, dict[str, Any]], label: str) -> dict[str, Any]:
    if not isinstance(records, list) or not records:
        raise ValueError(f"{label} must be a non-empty list of per-query raw records")
    seen_ids = [str(r["id"]) for r in records]
    expected_ids = set(ground_truth.keys())
    if len(seen_ids) != len(set(seen_ids)) or set(seen_ids) != expected_ids:
        raise ValueError(f"{label} IDs do not match frozen inputs/ground_truth.json")

    n = len(records)
    correct_decisions = 0
    correct_rules = 0
    neg_total = 0
    neg_correct = 0
    tool_ms: list[float] = []
    e2e_ms: list[float] = []

    for rec in records:
        gt = ground_truth[str(rec["id"])]
        if rec.get("decision") == gt["decision"]:
            correct_decisions += 1
        if rec.get("controlling_rule") == gt["controlling_rule"]:
            correct_rules += 1
        if gt.get("is_negative_control"):
            neg_total += 1
            if rec.get("decision") == gt["decision"]:
                neg_correct += 1
        tool_ms.append(float(rec["tool_wall_ms"]))
        e2e_ms.append(float(rec["end_to_end_wall_ms"]))

    return {
        "n_items": n,
        "all_of_n_accuracy": round(correct_decisions / n, 4),
        "controlling_rule_f1": round(correct_rules / n, 4),
        "negative_control_specificity": round(neg_correct / neg_total, 4) if neg_total else 1.0,
        "median_tool_wall_ms": round(float(statistics.median(tool_ms)), 2),
        "median_end_to_end_wall_ms": round(float(statistics.median(e2e_ms)), 2),
    }


def compute_scores(study_dir: Path, study: dict[str, Any]) -> dict[str, Any]:
    queries_doc = load_json(study_dir / "inputs" / "queries.json")
    gt_doc = load_json(study_dir / "inputs" / "ground_truth.json")
    ground_truth = gt_doc["ground_truth"]
    query_count = len(queries_doc.get("queries", []))
    if query_count <= 0 or query_count != len(ground_truth):
        raise ValueError("inputs/queries.json and inputs/ground_truth.json count mismatch")

    raw = load_json(study_dir / "outputs" / "raw_results.json")
    gates_cfg = study["gates"]
    arms_raw = raw["arms"]

    prose = score_records(arms_raw["arm_prose"], ground_truth, "arm_prose")
    cold = score_records(arms_raw["arm_cold_start"], ground_truth, "arm_cold_start")
    gold = score_records(arms_raw["arm_gold_mcp"], ground_truth, "arm_gold_mcp")

    raw_grid = arms_raw["arm_hybrid_single_pass"]["grid_cells"]
    grid = {
        cell: score_records(raw_grid[cell], ground_truth, f"arm_hybrid_single_pass.{cell}")
        for cell in sorted(raw_grid.keys())
    }

    best_cell = max(
        sorted(grid.keys()),
        key=lambda k: (grid[k]["all_of_n_accuracy"], -grid[k]["median_end_to_end_wall_ms"]),
    )
    best = grid[best_cell]

    gain_vs_prose = round(best["all_of_n_accuracy"] - prose["all_of_n_accuracy"], 4)
    gap_vs_gold = round(gold["all_of_n_accuracy"] - best["all_of_n_accuracy"], 4)
    latency_ratio = round(
        best["median_end_to_end_wall_ms"] / prose["median_end_to_end_wall_ms"], 4
    )

    acc_pass = best["all_of_n_accuracy"] >= gates_cfg["min_all_of_n_accuracy"]
    gain_pass = gain_vs_prose >= gates_cfg["min_gain_vs_prose"]
    gap_pass = gap_vs_gold <= gates_cfg["max_gap_vs_gold_mcp"]
    neg_pass = best["negative_control_specificity"] >= gates_cfg["min_negative_control_specificity"]
    lat_promote_pass = latency_ratio <= gates_cfg["max_latency_ratio_promote"]
    lat_opt_in_pass = latency_ratio <= gates_cfg["max_latency_ratio_opt_in"]

    core_quality_pass = acc_pass and gain_pass and gap_pass and neg_pass
    overall_pass = core_quality_pass and lat_promote_pass
    opt_in_pass = core_quality_pass and (not lat_promote_pass) and lat_opt_in_pass

    if overall_pass:
        verdict = "PASS"
        triggered_branch = "branch_spawn_02_stress"
    elif opt_in_pass:
        verdict = "PARTIAL"
        triggered_branch = "branch_close_opt_in"
    else:
        verdict = "FALSIFIED"
        triggered_branch = "branch_close_kill"

    return {
        "schema_version": study["schema_version"],
        "study_id": study["study_id"],
        "query_count": query_count,
        "trials_per_arm": raw.get("trials_per_arm", 1),
        "arms": {
            "arm_prose": prose,
            "arm_cold_start": cold,
            "arm_hybrid_single_pass": {
                "best_cell": best_cell,
                "n_items": best["n_items"],
                "all_of_n_accuracy": best["all_of_n_accuracy"],
                "controlling_rule_f1": best["controlling_rule_f1"],
                "negative_control_specificity": best["negative_control_specificity"],
                "median_tool_wall_ms": best["median_tool_wall_ms"],
                "median_end_to_end_wall_ms": best["median_end_to_end_wall_ms"],
                "grid_cells": grid,
            },
            "arm_gold_mcp": gold,
        },
        "derived_metrics": {
            "hybrid_best_acc": best["all_of_n_accuracy"],
            "hybrid_best_negative_control_specificity": best["negative_control_specificity"],
            "hybrid_gain_vs_prose": gain_vs_prose,
            "hybrid_gap_vs_gold_mcp": gap_vs_gold,
            "hybrid_latency_ratio": latency_ratio,
        },
        "gates": {
            "min_all_of_n_accuracy_pass": acc_pass,
            "min_gain_vs_prose_pass": gain_pass,
            "max_gap_vs_gold_mcp_pass": gap_pass,
            "min_negative_control_specificity_pass": neg_pass,
            "max_latency_ratio_promote_pass": lat_promote_pass,
            "max_latency_ratio_opt_in_pass": lat_opt_in_pass,
            "overall_pass": overall_pass,
            "opt_in_pass": opt_in_pass,
        },
        "verdict": verdict,
        "triggered_branch": triggered_branch,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Study-specific deterministic scorer.")
    parser.add_argument("--study-dir", required=True, type=Path, help="Study directory containing study.json.")
    args = parser.parse_args()

    study_dir = args.study_dir.resolve()
    payload = compute_scores(study_dir, load_json(study_dir / "study.json"))
    out_path = study_dir / "outputs" / "score.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(canonical_json_bytes(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
