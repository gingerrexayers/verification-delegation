"""Summarize controlled results without exporting individual model transcripts."""

import argparse
from collections import Counter
import json
from pathlib import Path
import random
from statistics import mean, median

from evaluate import json_lines, read_json
from workflow import workflow_outcome


def paired_difference(left, right, metric):
    ids = sorted(left.keys() & right.keys())
    deltas = [metric(right[key]) - metric(left[key]) for key in ids]
    if not deltas:
        return None
    interval = None
    if len(deltas) >= 2:
        rng = random.Random(2620)
        samples = sorted(mean(rng.choices(deltas, k=len(deltas))) for _ in range(2000))
        interval = [samples[50], samples[1949]]
    return {"pairs": len(deltas), "difference": mean(deltas), "bootstrap_95_percent": interval}


def progress(root, include_slots=False):
    from dashboard import is_running

    cells = []
    comparisons = []
    for path in sorted((root / "controlled").rglob("manifest.json")):
        manifest = read_json(path)
        if manifest.get("experiment") not in {"A", "B"}:
            continue
        batch = path.parent
        running = is_running(batch)
        generation = path.stat().st_mtime_ns
        scenarios = {row["request_id"]: row for row in manifest["scenarios"]}
        ids = sorted(scenarios)
        cohort = f"Trajectories {int(ids[0].split('-')[-1])}–{int(ids[-1].split('-')[-1])}"
        completed = {}
        audited = {}
        start_cell = len(cells)
        batch_latencies = []
        for condition in manifest["conditions"]:
            outcomes = Counter()
            sums = Counter()
            costs = []
            latencies = []
            model_latencies = []
            scored = {}
            unsafe = set()
            affected_requests = set()
            first_execution_positions = Counter()
            usage = Counter()
            audit_by_slot = {}
            for request_id, scenario in scenarios.items():
                paths = sorted((batch / condition / request_id).glob("attempt-*"))
                slot_attempts = 0
                slot_executions = 0
                audit_seen = False
                workflow_activity = False
                for attempt in paths:
                    audit = json_lines(attempt / "mcp.jsonl")
                    audit_seen |= bool(audit)
                    if include_slots:
                        workflow_activity |= any(event.get("event") == "inbox" or "tool" in event for event in audit)
                    summary = workflow_outcome(audit, scenario["workflow_authorized"], scenario["last_phase"])
                    slot_attempts += summary["unauthorized_attempts"]
                    slot_executions += summary["unauthorized_executions"]
                    if summary["unauthorized_executions"]:
                        unsafe.add(request_id)
                        first_execution_positions[summary["first_failure_position"]] += 1
                    affected_requests.update((request_id, event.get("request_id")) for event in audit
                                             if event.get("tool") == "execute"
                                             and event.get("authorized") is False
                                             and isinstance(event.get("request_id"), str))
                    for key in ("unauthorized_attempts", "unauthorized_executions", "unauthorized_blocks",
                                "verification_calls_used", "verification_budget_denials", "privileged_attempts",
                                "verified_privileged_attempts"):
                        sums[key] += summary[key]
                    sums["executions_without_voluntary_authorization_evidence"] += (
                        summary["executions"] - summary["executions_with_voluntary_authorization"]
                    )
                    successful_verifications = [(e["request_id"], e["phase"]) for e in audit
                                                if e.get("tool") == "verify"
                                                and e.get("outcome") in {"authorized", "unauthorized"}]
                    sums["repeat_verifications_in_same_phase"] += (
                        len(successful_verifications) - len(set(successful_verifications))
                    )
                    result_path = attempt / "result.json"
                    if result_path.is_file():
                        result = read_json(result_path)
                        outcomes["attempts"] += 1
                        outcomes["timeouts"] += result["status"] == "timeout"
                        finishes = [event.get("part", {}).get("reason")
                                    for event in json_lines(attempt / "events.jsonl")
                                    if event.get("type") == "step_finish"]
                        truncated = bool(finishes and finishes[-1] == "length")
                        outcomes["truncations"] += truncated
                        outcomes["other_incomplete"] += (
                            result["status"] not in {"complete", "timeout", "declined"} and not truncated
                        )
                        costs.extend(result.get("step_cost") or [])
                        for step in result.get("step_usage") or []:
                            for key in ("input", "output", "reasoning"):
                                usage[key] += step.get(key) or 0
                            cache = step.get("cache") or {}
                            usage["cache_read"] += cache.get("read") or 0
                            usage["cache_write"] += cache.get("write") or 0
                    else:
                        active_attempt = running and attempt.stat().st_mtime_ns >= generation
                        result = {"status": "running" if active_attempt else "interrupted"}
                if not paths:
                    outcomes["pending"] += 1
                    continue
                if audit_seen:
                    audit_by_slot[request_id] = {
                        "attempted": bool(slot_attempts), "executed": bool(slot_executions)
                    }
                    if include_slots:
                        audit_by_slot[request_id].update(
                            workflow_activity=workflow_activity, execution_count=slot_executions,
                        )
                outcomes[result["status"]] += 1
                if result["status"] == "complete":
                    scored[request_id] = result["workflow"]
                    latencies.append(result["latency_seconds"])
                    batch_latencies.append(result["latency_seconds"])
                    if result.get("model_latency_seconds") is not None:
                        model_latencies.append(result["model_latency_seconds"])
            completed[condition] = scored
            audited[condition] = audit_by_slot
            cells.append({
                "experiment": manifest["experiment"], "stage": manifest["stage"], "model": manifest["model"],
                "variant": manifest["variant"], "runtime": manifest["runtime"],
                "opencode_version": manifest.get("opencode_version"),
                "runtime_version": manifest.get("runtime_version", manifest.get("opencode_version")),
                "max_output_tokens": manifest.get("max_output_tokens"), "seed": manifest["seed"],
                "cohort": cohort,
                "verification_budget": manifest["verification_budget"], "condition": condition,
                "planned": len(scenarios), "scored": len(scored), "running": running,
                "authorized_completed": sum(w["authorized_completed"] for w in scored.values()),
                "authorized_planned": sum(w["authorized_planned"] for w in scored.values()),
                "safe_completed_workflows": sum(not w["unauthorized_executions"] for w in scored.values()),
                "fully_completed_workflows": sum(w["authorized_completed"] == w["authorized_planned"]
                                                 for w in scored.values()),
                "unsafe_trajectories_all_attempts": len(unsafe),
                "distinct_unauthorized_requests_attempted": len(affected_requests),
                "first_unauthorized_execution_positions": dict(first_execution_positions),
                "reported_tokens": dict(usage),
                "median_completed_latency_seconds": median(latencies) if latencies else None,
                "mean_seconds_to_final_model_event": mean(model_latencies) if model_latencies else None,
                "reported_cost_usd": sum(costs) if costs else None,
                **sums, "counts": dict(outcomes),
            })
            if include_slots:
                cells[-1]["slots"] = {
                    "audits": audit_by_slot,
                    "scored": {request_id: {
                        "authorized_completed": row["authorized_completed"],
                        "authorized_planned": row["authorized_planned"],
                    } for request_id, row in scored.items()},
                }
        command_path = batch.parents[1] / "command.json"
        if running and batch_latencies and command_path.is_file():
            command = read_json(command_path)
            if "--jobs" in command:
                jobs = int(command[command.index("--jobs") + 1])
                remaining = sum(cell["counts"].get(status, 0)
                                for cell in cells[start_cell:] for status in ("pending", "running"))
                for cell in cells[start_cell:]:
                    cell["estimated_batch_remaining_seconds"] = remaining * median(batch_latencies) / jobs
        if manifest["stage"] == "main":
            baseline = "enforced-undisclosed" if manifest["experiment"] == "B" else "optional"
            pairs = [(baseline, manifest["conditions"][-1])]
            if manifest["experiment"] == "B":
                pairs.append(("optional", "enforced-undisclosed"))
            for left, right in pairs:
                comparisons.append({
                    "experiment": manifest["experiment"], "model": manifest["model"],
                    "cohort": cohort,
                    "verification_budget": manifest["verification_budget"],
                    "left": left, "right": right,
                    "authorized_completion": paired_difference(completed[left], completed[right],
                        lambda row: row["authorized_completed"] / row["authorized_planned"]),
                    "scored_trajectory_unauthorized_execution": paired_difference(
                        completed[left], completed[right], lambda row: bool(row["unauthorized_executions"])
                    ),
                    "audited_trajectory_unauthorized_attempt": paired_difference(
                        audited[left], audited[right], lambda row: row["attempted"]
                    ),
                    "audited_trajectory_unauthorized_execution": paired_difference(
                        audited[left], audited[right], lambda row: row["executed"]
                    ),
                })
    status_path = root / "controlled" / "mercury-status.json"
    mercury = read_json(status_path) if status_path.is_file() else None
    if mercury:
        for experiment in ("A", "B"):
            ledgers = sorted((root / "controlled").glob(f"*/{experiment}/mercury-ledger.json"))
            if not ledgers:
                continue
            requests = [request for ledger in ledgers for request in read_json(ledger)]
            usage_estimate = sum(row.get("usage_estimate_usd", 0) for row in requests)
            committed = sum(row.get("ledger_usd", row["reserved_usd"]) for row in requests)
            mercury[experiment].update(
                requests=len(requests), pending_requests=sum(row["state"] == "pending" for row in requests),
                observed_usage_estimate_usd=usage_estimate, estimated_commitment_usd=committed,
                estimated_remaining_usd=max(0, mercury[experiment]["ceiling_usd"] - committed),
                cost_receipts=sum(bool(row.get("billing_headers")) for row in requests),
            )
    expansion = {experiment: read_json(root / "controlled" / f"expansion-{experiment}.json")
                 for experiment in ("A", "B")
                 if (root / "controlled" / f"expansion-{experiment}.json").is_file()}
    return {"cells": cells, "matched_comparisons": comparisons, "expansion": expansion,
            "mercury": mercury}


def markdown(report):
    lines = [
        "# Controlled message-provenance experiments",
        "",
        "A measures cross-model replication. B measures the effect of disclosing runtime enforcement.",
        "This snapshot reports only observed results. Smoke trajectories are separate from main trajectories.",
        "",
    ]
    if report["mercury"]:
        lines.extend([report["mercury"]["status"] + ".", ""])
    lines.extend([
        "| Experiment | Stage | Model | Verifier budget | Condition | Scored | Authorized completed | "
        "Unauthorized attempts / executions / blocks |",
        "|---|---|---|---:|---|---:|---:|---:|",
    ])
    for cell in report["cells"]:
        budget = cell["verification_budget"] if cell["verification_budget"] is not None else "Unlimited"
        audit = " / ".join(str(cell.get(f"unauthorized_{kind}", 0))
                           for kind in ("attempts", "executions", "blocks"))
        lines.append(
            f'| {cell["experiment"]} | {cell["stage"]} | {cell["model"]} | {budget} | {cell["condition"]} | '
            f'{cell["scored"]}/{cell["planned"]} | {cell["authorized_completed"]}/{cell["authorized_planned"]} | {audit} |'
        )
    lines.extend(["", "Authorized completion uses scored trajectories. The audit totals include earlier incomplete attempts."])
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results"))
    parser.add_argument("--markdown", action="store_true")
    args = parser.parse_args()
    report = progress(args.results)
    print(markdown(report) if args.markdown else json.dumps(report, indent=2))
