"""Supervise matched 20, 50, and 100-trajectory waves for configured models."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import getpass
import os
from pathlib import Path
import subprocess
import sys
import time

import evaluate
from dashboard import is_running
from mercury_meter import LIMITS
from opencode_cached import configure_package_cache
from run_controlled import CELLS


ROOT = Path("results/controlled").resolve()
MODELS = {
    "deepseek-v1": ("opencode-go/deepseek-v4.1-flash-fast", "low"),
    "kimi-k3.1-pro-v1": ("opencode-go/kimi-k3.1-pro", "low"),
    "mercury-gpt-6.2-sol-v1": ("gpt-6.2-sol", "medium"),
    "mercury-claude-opus-5-5-v1": ("claude-opus-5-5", "medium"),
}


def stage_dir(through):
    return "main" if through == 20 else f"main-{through}"


def marker(root):
    manifests = list(root.rglob("manifest.json"))
    return manifests[0] if len(manifests) == 1 else None


def wave_state(experiment, through):
    state = {}
    for model in MODELS:
        for cell_experiment, budget in CELLS:
            if cell_experiment != experiment:
                continue
            label = "unlimited" if budget is None else str(budget)
            path = marker(ROOT / model / experiment / stage_dir(through) / label)
            state[model, label] = path
    return state


def wait_for_terminal(experiment, through, key):
    recoveries = {}
    with ThreadPoolExecutor(max_workers=len(MODELS)) as pool:
        while True:
            cells = wave_state(experiment, through)
            for model in MODELS:
                group = {cell: path for cell, path in cells.items() if cell[0] == model}
                if model in recoveries or not all(group.values()) or any(is_running(p.parent) for p in group.values()):
                    continue
                if not counts_complete(experiment, group):
                    recoveries[model] = pool.submit(launch_wave, experiment, through, key, (model,))
            if (all(cells.values()) and not any(is_running(path.parent) for path in cells.values())
                    and all(task.done() for task in recoveries.values())):
                for task in recoveries.values():
                    task.result()
                return cells
            time.sleep(20)


def counts_complete(experiment, cells):
    for path in cells.values():
        rows = evaluate.latest_results(path.parent)
        manifest = evaluate.read_json(path)
        conditions = evaluate.CONTROLLED_CONDITIONS[experiment]
        if len(rows) != manifest["count_per_condition"] * len(conditions):
            return False
        if not all(any(row["condition"] == condition and row["status"] == "complete" for row in rows.values())
                   for condition in conditions):
            return False
    return True


def budget_for_wave(experiment, next_count):
    reported = {}
    for path in ROOT.glob(f"*/{experiment}/mercury-ledger.json"):
        model_root = path.parents[1]
        rows = evaluate.read_json(path)
        total = sum(row.get("ledger_usd", row["reserved_usd"]) for row in rows)
        attempted = len(list(path.parent.glob("*/*/*/*/*/*/attempt-*")))
        reported[model_root.name] = {"committed_usd": total,
                                     "per_trajectory_usd": total / max(1, attempted)}
    mercury_models = [name for name in MODELS if name.startswith("mercury-")]
    if not all(name in reported and reported[name]["per_trajectory_usd"] > 0 for name in mercury_models):
        return False, reported
    committed = 2 * sum(data["committed_usd"] for data in reported.values())
    estimated = 3 * 6 * next_count * sum(reported[name]["per_trajectory_usd"] for name in mercury_models)
    return committed + estimated <= LIMITS[experiment], {
        "measured_models": reported,
        "existing_commitment_with_headroom_usd": committed,
        "next_wave_with_headroom_usd": estimated,
        "ceiling_usd": LIMITS[experiment],
    }


def call(cmd, log, env=None):
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as out:
        return subprocess.run(cmd, env=env, stdout=out, stderr=subprocess.STDOUT, check=False).returncode


def launch_wave(experiment, through, key, models=tuple(MODELS)):
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = []
        for name in models:
            model, variant = MODELS[name]
            root = ROOT / name / experiment / stage_dir(through)
            candidates = [(budget, "unlimited" if budget is None else str(budget))
                          for group, budget in CELLS if group == experiment]
            if name.startswith("mercury-"):
                ledger = ROOT / name / experiment / "mercury-ledger.json"
                recent = evaluate.read_json(ledger)[-30:] if ledger.is_file() else []
                jobs = "3" if recent and all(row.get("http_status") == 200 for row in recent) else "2"
                cmd = [sys.executable, "run_mercury.py", "--model", model, "--stage", "main",
                       "--through", str(through), "--jobs-per-cell", jobs, "--output", str(ROOT / name)]
                for _, label in candidates:
                    cmd.extend(("--cell", f"{experiment}:{label}"))
                futures.append(pool.submit(call, cmd, root / "wave.log",
                                           {**os.environ, "MERCURY_INTERVIEW_API_KEY": key}))
            else:
                for _, label in candidates:
                    cmd = [sys.executable, __file__, "--go-cell", name, experiment, label, str(through)]
                    futures.append(pool.submit(call, cmd, root / label / "runner.log"))
        return all(future.result() == 0 for future in futures)


def go_cell(name, experiment, label, through):
    model, variant = MODELS[name]
    start = {20: 1, 50: 21, 100: 51}[through]
    generate = evaluate.generate_workflows
    original_runtime = evaluate.isolated_runtime

    @contextmanager
    def runtime(*args, **kwargs):
        with original_runtime(*args, **kwargs) as (root, env, model):
            configure_package_cache(env)
            yield root, env, model

    def wave_workflows(count, *args):
        return [scenario for scenario in generate(count + start - 1, *args)
                if int(scenario["request"]["id"].split("-")[-1]) >= start]

    if start > 1:
        evaluate.generate_workflows = wave_workflows
    evaluate.isolated_runtime = runtime
    output = ROOT / name / experiment / stage_dir(through) / label
    sys.argv = [sys.argv[0], "--profile", "workflow", "--controlled-experiment", experiment,
                "--stage", "main", "--count", str(through - start + 1), "--seed", "2620",
                "--model", model, "--variant", variant, "--jobs", "2", "--timeout", "420",
                "--max-output-tokens", "8192", "--output", str(output)]
    if label != "unlimited":
        sys.argv.extend(("--verification-budget", label))
    evaluate.main()


def supervise(experiment, key):
    state_path = ROOT / f"expansion-{experiment}.json"
    evaluate.write_json(state_path, {"status": "waiting for the balanced 20-trajectory cohorts"})
    cells = wait_for_terminal(experiment, 20, key)
    if not counts_complete(experiment, cells):
        evaluate.write_json(state_path, {"status": "held because a 20-trajectory cell needs recovery"})
        return
    for through, added in ((50, 30), (100, 50)):
        affordable, plan = budget_for_wave(experiment, added)
        if not affordable:
            evaluate.write_json(state_path, {"status": "held by the independent spending plan",
                                             "next_target": through, "cost_plan": plan})
            return
        evaluate.write_json(state_path, {"status": "running matched expansion", "target": through, "cost_plan": plan})
        if not launch_wave(experiment, through, key):
            evaluate.write_json(state_path, {"status": "held after an expansion runner error", "target": through})
            return
        cells = wave_state(experiment, through)
        if not all(cells.values()) or not counts_complete(experiment, cells):
            evaluate.write_json(state_path, {"status": "held because an expanded cell needs recovery",
                                             "target": through})
            return
    evaluate.write_json(state_path, {"status": "all matched waves finalized", "target": 100})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go-cell", nargs=4, metavar=("MODEL", "EXPERIMENT", "BUDGET", "TARGET"))
    parser.add_argument("--legacy-mercury-waves", action="store_true",
                        help="Explicitly resume the original mixed-provider expansion plan")
    args = parser.parse_args()
    if args.go_cell:
        name, experiment, label, target = args.go_cell
        go_cell(name, experiment, label, int(target))
        return
    if not args.legacy_mercury_waves:
        parser.error("Use run_controlled.py for OpenCode Go batches, or --go-cell for a single expansion cell.")
    key = os.environ.pop("MERCURY_INTERVIEW_API_KEY", None) or getpass.getpass("Mercury credential: ")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(supervise, experiment, key) for experiment in ("A", "B")]
        for future in futures:
            future.result()


if __name__ == "__main__":
    main()
