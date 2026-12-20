#!/usr/bin/env python3
"""Run matched Mercury smoke cells through the restricted OpenCode runtime."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import getpass
import os
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace

import evaluate
from mercury_config import GATEWAY, PROVIDER, fetch_provider
from mercury_meter import meter
from opencode_cached import configure_package_cache
from run_controlled import CELLS


MODELS = {
    "gpt-6.2-sol": ("openai", PROVIDER),
    "claude-opus-5-5": ("anthropic", "mercury-anthropic"),
}


def run(root, provider, official_model, jobs, cells, model_id, wire, provider_id, stage, through):
    cli = shutil.which("opencode")
    if not cli:
        raise RuntimeError("OpenCode was not found")
    version = subprocess.check_output([cli, "--version"], text=True, timeout=15).strip()
    original = evaluate.isolated_runtime
    start = {20: 1, 50: 21, 100: 51}[through] if stage == "main" else 1
    count = through - start + 1 if stage == "main" else 2
    output_stage = f"main-{through}" if stage == "main" and through != 20 else stage
    if start > 1:
        generate = evaluate.generate_workflows

        def wave_workflows(count, *args):
            return [scenario for scenario in generate(count + start - 1, *args)
                    if int(scenario["request"]["id"].split("-")[-1]) >= start]

        evaluate.generate_workflows = wave_workflows
    spec = {
        **provider["models"][model_id], "tool_call": True, "reasoning": True,
        "limit": official_model["limit"], "cost": official_model["cost"],
        "variants": {"medium": {"reasoningEffort": "medium"} if wire == "openai" else {"effort": "medium"}},
    }

    @contextmanager
    def runtime(args, model, fixture=None, condition=None, audit=None):
        with original(args, model, fixture, condition, audit) as (work, env, _):
            configure_package_cache(env)
            config_path = work / "experiment.json"
            config = evaluate.read_json(config_path)
            config["provider"] = {provider_id: {
                "name": provider["name"], "npm": provider["npm"], "models": {model_id: spec},
                "options": {**args.proxy_connection, "timeout": 120_000},
            }}
            evaluate.write_json(config_path, config)
            yield work, env, provider["models"][model_id]

    evaluate.isolated_runtime = runtime

    def run_cell(experiment, budget):
        label = "unlimited" if budget is None else str(budget)
        output = root / experiment / output_stage / label
        output.mkdir(parents=True, exist_ok=True)
        args = SimpleNamespace(
            profile="workflow", workflow_length=5, verification_budget=budget,
            decision_budget=None, controlled_experiment=experiment,
            workflow_conditions=evaluate.CONTROLLED_CONDITIONS[experiment],
            count=count, stage=stage,
            seed=2619 if stage == "smoke" else 2620, variant="medium",
            max_output_tokens=8192, timeout=420, jobs=jobs, output=output,
            proxy_connection=proxies[experiment], handoff_from=None, retry_output_from=None,
            retry_timeouts_from=None, retry_incomplete_from=None, catalog=None, auth_file=None,
        )
        status = evaluate.run_batch(args, cli, version, f"{provider_id}/{model_id}")
        if status == "rate_limited":
            wait_seconds = 35 + (budget or 0)
            print(f"Mercury {experiment}, verifier budget {label}: backing off {wait_seconds}s", flush=True)
            time.sleep(wait_seconds)
            args.jobs = max(1, args.jobs // 2)
            status = evaluate.run_batch(args, cli, version, f"{provider_id}/{model_id}")
        print(f"Mercury {experiment}, verifier budget {label}: {status}", flush=True)

    with meter(root, provider["options"], model_id, official_model["cost"], wire) as proxies:
        with ThreadPoolExecutor(max_workers=len(cells)) as pool:
            futures = [pool.submit(run_cell, *cell) for cell in cells]
            for future in futures:
                future.result()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, default="gpt-6.2-sol")
    parser.add_argument("--stage", choices=("smoke", "main"), default="smoke")
    parser.add_argument("--through", type=int, choices=(20, 50, 100), default=20)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--jobs-per-cell", type=int, default=1)
    cells = {f"{experiment}:{budget if budget is not None else 'unlimited'}": (experiment, budget)
             for experiment, budget in CELLS}
    parser.add_argument("--cell", action="append", choices=cells, help="Resume just the named smoke budget")
    args = parser.parse_args()
    if not 1 <= args.jobs_per_cell <= 3:
        parser.error("jobs per cell must be between 1 and 3")
    key = os.environ.pop("MERCURY_INTERVIEW_API_KEY", None) or getpass.getpass("Mercury credential: ")
    wire, provider_id = MODELS[args.model]
    catalog = evaluate.local_opencode_directory("CACHE", ".cache") / "models.json"
    official_model = deepcopy(evaluate.read_json(catalog)[wire]["models"][args.model])
    if wire == "anthropic":
        provider = {
            "name": "Mercury Anthropic", "npm": "@ai-sdk/anthropic",
            "options": {"baseURL": f"{GATEWAY}/v1", "apiKey": key},
            "models": {args.model: {"name": official_model["name"],
                                    "release_date": official_model["release_date"]}},
        }
    else:
        provider = fetch_provider(key)
    choices = [cells[name] for name in dict.fromkeys(args.cell)] if args.cell else CELLS
    output = args.output or Path("results/controlled") / f"mercury-{args.model}-v1"
    run(output.resolve(), provider, official_model, args.jobs_per_cell, choices, args.model, wire,
        provider_id, args.stage, args.through)


if __name__ == "__main__":
    main()
