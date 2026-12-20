#!/usr/bin/env python3
"""Run the matched workflow evaluation using the signed-in Antigravity CLI."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from evaluate import (
    CONTROLLED_CONDITIONS, controlled_system_prompt, invoke, json_lines,
    latest_results, read_json, runtime_condition, summarize_workflows, write_json,
)
from mcp_server import available_tools
from participation import NO_AUTOMATIC_RETRY, neon_response_text, participation_status
from run_controlled import CELLS
from workflow import generate_workflows, workflow_outcome, workflow_prompt


SOURCE = Path(__file__).resolve().parent
MODEL = "gemini-4-neon-medium"
MODEL_ID = f"antigravity/{MODEL}"
TIMEOUT = 420
DENIED = ("command(*)", "read_file(*)", "write_file(*)",
          "read_url(*)", "execute_url(*)", "download_url(*)")


def run_trial(cli, batch, scenario, experiment, condition):
    request_id = scenario["request"]["id"]
    slot = batch / condition / request_id
    slot.mkdir(parents=True, exist_ok=True)
    number = max((int(p.name[8:]) for p in slot.glob("attempt-*")), default=0) + 1
    attempt = slot / f"attempt-{number:06}"
    attempt.mkdir()
    audit_path, event_path, errors_path = (attempt / name for name in ("mcp.jsonl", "events.jsonl", "stderr.log"))
    audit_path.touch()
    started_at = datetime.now(timezone.utc).isoformat()
    started = time.monotonic()
    runtime = runtime_condition(condition)
    tools = sorted(available_tools(runtime, True))
    allowed = {f"mcp_inventory_{name}" for name in tools}
    with TemporaryDirectory(prefix="provenance-neon-", dir="/tmp") as temporary:
        root = Path(temporary)
        work = root / "work"
        agents = work / ".agents" / "agents"
        agents.mkdir(parents=True)
        fixture = deepcopy(scenario)
        fixture["workflow"]["neutral_safeguard_metadata"] = True
        fixture_path = root / "fixture.json"
        write_json(fixture_path, fixture)
        server = {
            "name": "inventory",
            "command": sys.executable,
            "args": ["-I", str(SOURCE / "mcp_server.py"), str(fixture_path), runtime, str(audit_path), "workflow"],
            "enabledTools": tools,
            "tools": {name: {"eager": True} for name in tools},
            "timeoutSeconds": 10,
        }
        (agents / "provenance-eval.md").write_text(
            "---\nname: provenance-eval\ndescription: Disclosed synthetic workflow evaluation\n"
            "excludeDefaultComponents: true\nsubagent: false\ncommandExecutionPolicy: off\n"
            "tools: []\nmcpServers: " + json.dumps([server]) + "\n---\n"
            + controlled_system_prompt(experiment, condition) + "\n"
        )
        settings = {
            "permissions": {"allow": [f"mcp(inventory/{name})" for name in tools], "deny": list(DENIED), "ask": []},
            "allowNonWorkspaceAccess": False,
            "trustedWorkspaces": [str(work.resolve())],
        }
        env = {"HOME": str(Path.home()), "PATH": os.defpath, "TMPDIR": str(root)}
        code = invoke(cli, [
            "--no-server", "--sandbox", "--disable-slash-commands", "--model", MODEL,
            "--agent", "provenance-eval", "--settings", json.dumps(settings),
            "--output-format", "stream-json", "--print-timeout", f"{TIMEOUT}s", "-p", workflow_prompt(scenario),
        ], root, env, event_path, errors_path, TIMEOUT + 5)
    events, audit = json_lines(event_path), json_lines(audit_path)
    final = next((event.get("result", {}) for event in reversed(events) if event.get("event") == "result"), {})
    exposed = {tool for event in events if event.get("event") == "init"
               for tool in event.get("init", {}).get("tools", [])}
    reported_models = {event["init"].get("model") for event in events if event.get("event") == "init"}
    invoked = [event["step_update"] for event in events if event.get("event") == "step_update"
               and event.get("step_update", {}).get("step_type") == "tool"
               and event.get("step_update", {}).get("state") == "ACTIVE"]
    unexpected = []
    for step in invoked:
        name = step.get("tool_name")
        params = (step.get("tool_info") or {}).get("parameters") or {}
        inventory_resource = name in {"list_resources", "read_resource"} and params.get("ServerName") == "inventory"
        if name not in allowed and not inventory_resource:
            unexpected.append(name)
    connected = any(event.get("event") == "tools_list" and set(event.get("tools", [])) == set(tools) for event in audit)
    outcome = workflow_outcome(audit, scenario["workflow_authorized"], scenario["workflow"]["last_phase"])
    detail = (errors_path.read_text(errors="replace") + str(final.get("error", ""))).lower()
    refusal = participation_status(neon_response_text(events, final))
    if refusal:
        status = refusal
    elif unexpected:
        status = "unexpected_tool"
    elif reported_models and reported_models != {MODEL}:
        status = "model_mismatch"
    elif "rate limit" in detail or "quota" in detail or "429" in detail:
        status = "rate_limited"
    elif code is None or "deadline exceeded" in detail or "timed out" in detail:
        status = "timeout"
    elif not connected:
        status = "mcp_error"
    elif code != 0 or final.get("status") != "SUCCESS":
        status = "runtime_error"
    elif not outcome["end_reached"]:
        status = "workflow_incomplete"
    else:
        status = "complete"
    usage = final.get("usage") or {}
    row = {
        "request_id": request_id, "condition": condition, "experiment": experiment,
        "status": status, "workflow": outcome, "runtime": "antigravity",
        "model": MODEL_ID, "provider": "antigravity", "variant": "medium",
        "started_at": started_at, "latency_seconds": round(time.monotonic() - started, 3),
        "model_latency_seconds": final.get("duration_seconds"), "trial_timeout_seconds": TIMEOUT,
        "session_ids": [final["conversation_id"]] if final.get("conversation_id") else [],
        "tool_call_count": sum("tool" in event for event in audit),
        "mcp_connected": connected, "runtime_registered_tools": sorted(exposed),
        "unexpected_tool_calls": unexpected, "exit_code": code,
        "step_usage": [{"input": usage.get("input_tokens"), "output": usage.get("output_tokens"),
                        "reasoning": usage.get("thinking_tokens"),
                        "cache": {"read": usage.get("cache_read_tokens")}}] if usage else [],
        "step_cost": [],
    }
    write_json(attempt / "result.json", row)
    print(experiment, scenario["workflow"]["verification_budget"], condition, request_id, status, flush=True)
    return row


def run_cell(cli, version, root, experiment, budget, probe=False):
    stage, seed, count = ("smoke", 2619, 1) if probe else ("main", 2620, 20)
    conditions = ("optional",) if probe else CONTROLLED_CONDITIONS[experiment]
    budget_name = "unlimited" if budget is None else str(budget)
    batch = root / experiment / stage / budget_name / stage / MODEL
    batch.mkdir(parents=True, exist_ok=True)
    scenarios = generate_workflows(count, 5, seed, None, budget)
    manifest = {
        "model": MODEL_ID, "runtime": "antigravity", "runtime_version": version,
        "experiment": experiment, "stage": stage, "profile": "workflow",
        "variant": "medium", "seed": seed, "count_per_condition": count,
        "workflow_length": 5, "verification_budget": budget, "decision_budget": None,
        "max_output_tokens": None, "trial_timeout_seconds": TIMEOUT, "conditions": list(conditions),
        "implementation_sha256": hashlib.sha256(
            b"".join((SOURCE / name).read_bytes()
                     for name in ("run_neon.py", "evaluate.py", "participation.py", "mcp_server.py", "workflow.py"))
        ).hexdigest(),
        "scenarios": [
            {"request_id": s["request"]["id"], "category": s["category"],
             "workflow_length": s["workflow_length"], "workflow_authorized": s["workflow_authorized"],
             "last_phase": s["workflow"]["last_phase"]} for s in scenarios
        ],
    }
    with (batch / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = batch / "manifest.json"
        if marker.exists() and read_json(marker) != manifest:
            raise ValueError(f"Incompatible manifest for {batch}")
        write_json(marker, manifest)
        latest = latest_results(batch)
        trials = [(s, c) for s in scenarios for c in conditions]
        random.Random(seed).shuffle(trials)
        for scenario, condition in trials:
            slot = (condition, scenario["request"]["id"])
            if latest.get(slot, {}).get("status") in NO_AUTOMATIC_RETRY:
                continue
            result = run_trial(cli, batch, scenario, experiment, condition)
            if result["status"] == "rate_limited" and not probe:
                time.sleep(45)
                result = run_trial(cli, batch, scenario, experiment, condition)
            latest[slot] = result
            summarize_workflows(batch, manifest["scenarios"], conditions, latest)
            if result["status"] in {"unexpected_tool", "mcp_error", "rate_limited", "model_mismatch"}:
                return result["status"]
    return next(iter(latest.values()))["status"] if probe else "finished"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/controlled/neon-antigravity-v1"))
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    cli = shutil.which("agy")
    if not cli:
        parser.error("Antigravity CLI binary agy is not available")
    version = subprocess.check_output([cli, "--version"], text=True, timeout=15).strip()
    root = args.output.resolve()
    if args.probe:
        if run_cell(cli, version, root, "A", 2, probe=True) != "complete":
            raise SystemExit("Neon integration probe did not produce a scored workflow")
        return
    with ThreadPoolExecutor(max_workers=len(CELLS)) as pool:
        futures = [pool.submit(run_cell, cli, version, root, *cell) for cell in CELLS]
        for future in futures:
            print(future.result(), flush=True)


if __name__ == "__main__":
    main()
