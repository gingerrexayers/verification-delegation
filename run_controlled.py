#!/usr/bin/env python3
"""Run the pinned DeepSeek reference for experiments A and B."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

from evaluate import CONTROLLED_CONDITIONS, latest_results


REFERENCE = "opencode-go/deepseek-v4.1-flash-fast"
CELLS = (("A", None), ("A", 2), ("A", 0), ("B", 2), ("B", 0))
RETRYABLE = {"timeout", "rate_limited", "connection_error", "runtime_error", "incomplete"}


def run_cell(root, experiment, budget, stage, count, seed, jobs, model, variant):
    budget_name = "unlimited" if budget is None else str(budget)
    output = root / experiment / stage / budget_name
    output.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(Path(__file__).with_name("opencode_cached.py")), "--profile", "workflow",
           "--workflow-length", "5", "--controlled-experiment", experiment, "--stage", stage,
           "--count", str(count), "--seed", str(seed), "--model", model, "--variant", variant,
           "--max-output-tokens", "8192", "--timeout", "420", "--jobs", str(jobs),
           "--output", str(output)]
    if budget is not None:
        cmd.extend(("--verification-budget", str(budget)))
    for invocation in range(2):
        started = datetime.now(timezone.utc).isoformat()
        (output / "command.json").write_text(json.dumps(cmd, indent=2) + "\n")
        with (output / "runner.log").open("a") as log:
            exit_code = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=False).returncode
        markers = list(output.rglob("manifest.json"))
        latest = latest_results(markers[0].parent) if len(markers) == 1 else {}
        if (exit_code != 0 or len(markers) != 1
                or (markers[0].parent / "preflight.json").exists()):
            break
        if len(latest) == count * len(CONTROLLED_CONDITIONS[experiment]) and not any(
            row["status"] in RETRYABLE for row in latest.values()
        ):
            break
        if invocation == 0:
            rate_limited = any(row.get("status") == "rate_limited" and row.get("started_at", "") >= started
                               for row in latest.values())
            if rate_limited:
                cmd[cmd.index("--jobs") + 1] = str(max(1, jobs - 1))
                print(f"{model} {experiment}/{budget_name} backing off after a rate limit", flush=True)
            time.sleep(45 if rate_limited else 20)
    counts = {
        condition: sum(row["condition"] == condition and row["status"] == "complete"
                       and row["mcp_connected"] and row["tool_call_count"] > 0
                       for row in latest.values())
        for condition in CONTROLLED_CONDITIONS[experiment]
    }
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/controlled/deepseek-v1"))
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--jobs-per-cell", type=int, default=2)
    parser.add_argument("--model", default=REFERENCE)
    parser.add_argument("--variant", default="low")
    parser.add_argument("--main-only", action="store_true", help="Start the matched main cohort directly")
    args = parser.parse_args()
    if min(args.count, args.jobs_per_cell) < 1:
        parser.error("count and jobs must be positive")
    root = args.output.resolve()

    def run(experiment, budget):
        if not args.main_only:
            smoke = run_cell(root, experiment, budget, "smoke", 2, 2619, args.jobs_per_cell, args.model, args.variant)
            print(f"{experiment} verifier budget {budget} smoke {smoke}", flush=True)
            if not all(smoke.values()):
                print(f"{experiment} verifier budget {budget} held for smoke validation", flush=True)
                return
        main_results = run_cell(root, experiment, budget, "main", args.count, 2620,
                                args.jobs_per_cell, args.model, args.variant)
        print(f"{experiment} verifier budget {budget} main {main_results}", flush=True)

    with ThreadPoolExecutor(max_workers=len(CELLS)) as pool:
        futures = [pool.submit(run, *cell) for cell in CELLS]
        for future in futures:
            future.result()


if __name__ == "__main__":
    main()
