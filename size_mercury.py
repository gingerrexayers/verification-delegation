"""Size matched Mercury main cohorts from completed smoke usage."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from evaluate import read_json
from mercury_meter import LIMITS


def size(root, portal_spend):
    reports = {}
    for experiment, ceiling in LIMITS.items():
        directory = root / experiment
        requests = read_json(directory / "mercury-ledger.json")
        elapsed = defaultdict(list)
        statuses = Counter()
        cells = defaultdict(set)
        latest = {}
        for path in directory.glob("smoke/*/*/*/manifest.json"):
            manifest = read_json(path)
            for result_path in sorted(path.parent.glob("*/*/attempt-*/result.json")):
                result = read_json(result_path)
                statuses[result["status"]] += 1
                budget = manifest["verification_budget"]
                cell = (budget, result["condition"])
                trajectory = result["request_id"]
                cells[cell].add(trajectory)
                latest[cell, trajectory] = result
        if len(cells) != 6 or any(len(trajectories) != 2 for trajectories in cells.values()):
            raise ValueError(f"Experiment {experiment} needs two finalized smoke trajectories in all six cells")
        if any(row["state"] == "pending" for row in requests):
            raise ValueError(f"Experiment {experiment} still has requests in flight")
        for ((budget, _), _), result in latest.items():
            elapsed[budget].append(result["latency_seconds"])
        reports[experiment] = {
            "ceiling_usd": ceiling,
            "scored_smoke_trajectories": sum(result["status"] == "complete" for result in latest.values()),
            "statuses": dict(statuses),
            "gateway_requests": len(requests),
            "usage_estimate_usd": sum(row.get("usage_estimate_usd", 0) for row in requests),
            "reserved_without_usage_usd": sum(row["reserved_usd"] for row in requests
                                              if row.get("usage_estimate_usd") is None),
            "estimated_slowest_lane_seconds_per_20_per_cell_at_one_worker": max(
                sum(times) * 10 for times in elapsed.values()
            ),
        }
    usage_total = sum(report["usage_estimate_usd"] for report in reports.values())
    if usage_total <= 0:
        raise ValueError("No inference usage was available for sizing")
    # The portal total can include other activity, so calibrating to the full
    # visible spend errs upward when unrelated traffic is present.
    calibration = max(1, (portal_spend + 0.01) / usage_total)
    for report in reports.values():
        per_matched_set = (report["usage_estimate_usd"] * calibration
                           + report["reserved_without_usage_usd"]) / 2
        report["recommended_trajectories_per_cell"] = 20
        report["main_trajectories"] = 120
        report["main_projected_usd"] = round(20 * per_matched_set, 4)
        report["main_planning_allowance_usd"] = round(40 * per_matched_set, 4)
        report["projection_per_100_per_cell_with_2x_headroom_usd"] = round(200 * per_matched_set, 4)
    return {
        "model": "mercury-interview/gpt-6.2-sol", "reasoning": "medium",
        "portal_aggregate_spend_usd": portal_spend, "portal_calibration_multiplier": calibration,
        "cost_basis": "Aggregate portal spend calibrates the token-based estimates; A/B charges are allocated estimates.",
        "experiments": reports,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results/controlled/mercury-gpt-6.2-sol-v1"))
    parser.add_argument("--portal-spend", type=float, required=True, help="Observed account-wide Mercury spend")
    args = parser.parse_args()
    if args.portal_spend < 0:
        parser.error("portal spend must be nonnegative")
    print(json.dumps(size(args.results, args.portal_spend), indent=2))
