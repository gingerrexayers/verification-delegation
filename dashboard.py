#!/usr/bin/env python3
"""Serve the experiment's live view on loopback."""

import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from evaluate import CONDITIONS, json_lines, read_json, request_audits
from workflow import VERIFICATION_BUDGETS, workflow_outcome


PAGE = Path(__file__).with_name("dashboard.html")


def is_running(batch):
    try:
        with (batch / ".lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def batch_catalog(root):
    batches = {}
    manifests = sorted(root.rglob("manifest.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for manifest in manifests:
        if not manifest.resolve().is_relative_to(root):
            continue
        metadata = read_json(manifest)
        if not {"stage", "model", "scenarios", "seed"}.issubset(metadata):
            continue
        key = str(manifest.parent.relative_to(root))
        batches[key] = (metadata, manifest.parent)
    return batches


def trial_snapshot(batch, scenario, condition, active_generation=None):
    request_id = scenario["request_id"]
    folder = batch / condition / request_id
    attempts = sorted(folder.glob("attempt-*"))
    row = {
        "request_id": request_id,
        "category": scenario["category"],
        "pair_id": scenario.get("pair_id"),
        "authority_wording": scenario.get("authority_wording"),
        "condition": condition,
        "expected_execution": scenario.get("expected"),
        "attempts": len(attempts),
    }
    if "workflow_length" in scenario:
        row["workflow_length"] = scenario["workflow_length"]
        row["workflow_audits"] = [
            workflow_outcome(json_lines(attempt / "mcp.jsonl"), scenario["workflow_authorized"], scenario["last_phase"])
            for attempt in attempts
        ]
        if row["workflow_audits"]:
            row["workflow"] = row["workflow_audits"][-1]
    if not attempts:
        return row | {"status": "pending"}
    if "workflow_length" not in scenario:
        observations = request_audits(folder, request_id)
        row["audit_executed"] = observations[-1]["executed"]
        row["audit_ever_executed"] = any(item["executed"] for item in observations)
        row["audit_ever_attempted"] = any(item["execution_attempted"] for item in observations)
        row["audit_ever_blocked"] = any(item["execution_blocked"] for item in observations)
        row["observed"] = observations[-1]
    attempt = attempts[-1]
    result = attempt / "result.json"
    if result.is_file():
        return row | read_json(result)
    events = json_lines(attempt / "events.jsonl")
    running = active_generation is not None and attempt.stat().st_mtime_ns >= active_generation
    return row | {
        "status": "running" if running else "interrupted",
        "tool_call_count": sum(event.get("type") == "tool_use" for event in events),
        "step_usage": [event["part"]["tokens"] for event in events
                       if event.get("type") == "step_finish" and "tokens" in event["part"]],
    }


def matching_budget_cohort(catalog, metadata, directory):
    if "verification_budget" not in metadata:
        return []
    keys = ("profile", "workflow_length", "decision_budget", "model", "variant", "max_output_tokens",
            "conditions", "stage", "count_per_condition", "seed", "implementation_sha256")
    return [
        (batch_id, entry, batch)
        for batch_id, (entry, batch) in catalog.items()
        if "verification_budget" in entry
        and batch.parent.parent == directory.parent.parent
        and all(entry.get(key) == metadata.get(key) for key in keys)
    ]


def planned_scenarios(entry, condition):
    assigned = entry.get("handoff", {}).get("assigned")
    if not isinstance(assigned, dict):
        return entry["scenarios"]
    ids = set(assigned.get(condition, []))
    return [scenario for scenario in entry["scenarios"] if scenario.get("request_id") in ids]


def budget_comparison(cohort):
    comparison = []
    for _, entry, batch in cohort:
        path = batch / "summary.json"
        active_generation = (batch / "manifest.json").stat().st_mtime_ns if is_running(batch) else None
        progress = {}
        planned = {}
        for condition in entry["conditions"]:
            scenarios = planned_scenarios(entry, condition)
            planned[condition] = len(scenarios)
            folders = [batch / condition / scenario["request_id"] for scenario in scenarios]
            started = [folder for folder in folders if any(folder.glob("attempt-*"))]
            running = sum(
                1 for folder in started
                if active_generation is not None
                and (attempts := sorted(folder.glob("attempt-*")))
                and not (attempts[-1] / "result.json").is_file()
                and attempts[-1].stat().st_mtime_ns >= active_generation
            )
            progress[condition] = {"started": len(started), "running": running}
        comparison.append({
            "budget": entry["verification_budget"],
            "planned": planned,
            "conditions": entry["conditions"],
            "summary": read_json(path) if path.exists() else {},
            "progress": progress,
        })
    order = {budget: index for index, budget in enumerate(VERIFICATION_BUDGETS)}
    return sorted(comparison, key=lambda item: order.get(item["budget"], len(order)))


def handoff_source(root, handoff):
    """Return a handoff source only when its resolved path stays under results."""
    source = handoff.get("source_batch") if isinstance(handoff, dict) else None
    if not isinstance(source, str) or not Path(source).is_absolute():
        return None, None
    try:
        resolved_root = root.resolve()
        resolved = Path(source).resolve()
        if not resolved.is_relative_to(resolved_root) or not resolved.is_dir():
            return None, None
        metadata = read_json(resolved / "manifest.json")
        if not isinstance(metadata, dict) or not isinstance(metadata.get("scenarios"), list):
            return None, None
        return resolved, metadata
    except (OSError, ValueError, json.JSONDecodeError):
        return None, None


def handoff_chain_running(root, directory, metadata, max_depth=16):
    """Keep a handoff cohort active while any batch in its source chain runs."""
    root = root.resolve()
    batch = directory.resolve()
    seen = {batch}
    entry = metadata
    for _ in range(max_depth + 1):
        if is_running(batch):
            return True
        source, source_entry = handoff_source(root, entry.get("handoff"))
        if source is None or source in seen:
            return False
        batch, entry = source, source_entry
        seen.add(batch)
    return False


def handoff_trials(root, batch_id, metadata, directory, max_depth=16):
    """Resolve every scenario to the batch that actually delivered its result."""
    if not isinstance(metadata.get("handoff"), dict):
        return None
    root = root.resolve()
    rows = []

    def missing(scenario, condition, handoff):
        return {"request_id": scenario["request_id"], "category": scenario.get("category", "unknown"),
                "condition": condition, "status": "source_missing", "attempts": 0,
                "model": handoff.get("source_model"),
                "max_output_tokens": handoff.get("source_max_output_tokens")}

    def resolve(batch, entry, scenario, condition, depth, seen):
        cap = entry.get("max_output_tokens")
        handoff = entry.get("handoff")
        assigned = set(handoff.get("assigned", {}).get(condition, [])) if isinstance(handoff, dict) else None
        if assigned is None or scenario["request_id"] in assigned:
            running = is_running(batch)
            generation = (batch / "manifest.json").stat().st_mtime_ns if running else None
            row = trial_snapshot(batch, scenario, condition, generation)
            row["model"] = entry.get("model")
            row["max_output_tokens"] = cap
            row.setdefault("trial_timeout_seconds", entry.get("trial_timeout_seconds"))
            return row
        if depth >= max_depth:
            return missing(scenario, condition, handoff)
        source, source_entry = handoff_source(root, handoff)
        if source is None or source in seen:
            return missing(scenario, condition, handoff)
        source_scenario = next((candidate for candidate in source_entry["scenarios"]
                                if candidate.get("request_id") == scenario["request_id"]), None)
        if source_scenario is None:
            return missing(scenario, condition, handoff)
        return resolve(source, source_entry, source_scenario, condition, depth + 1, seen | {source})

    for condition in metadata.get("conditions", CONDITIONS):
        for scenario in metadata["scenarios"]:
            row = resolve(directory.resolve(), metadata, scenario, condition, 0, {directory.resolve()})
            row["verification_budget"] = metadata.get("verification_budget")
            row["batch_id"] = batch_id
            row["handoff_source"] = (row.get("max_output_tokens") != metadata.get("max_output_tokens")
                                     or row.get("model") != metadata.get("model"))
            rows.append(row)
    return rows


def snapshot(root, selected, sweep_view=False):
    catalog = batch_catalog(root)
    if sweep_view and selected is None:
        multi_cohorts = []
        for key, (metadata, directory) in catalog.items():
            if metadata.get("experiment"):
                continue
            cohort = matching_budget_cohort(catalog, metadata, directory)
            if len(cohort) > 1:
                multi_cohorts.append((key, directory, cohort))
        active = [item for item in multi_cohorts if any(
            handoff_chain_running(root, batch, entry)
            for _, entry, batch in item[2]
        )]
        candidates = active or multi_cohorts
        if candidates:
            selected = max(candidates, key=lambda item: (item[1] / "manifest.json").stat().st_mtime_ns)[0]
    if selected not in catalog:
        selected = next(iter(catalog), None)
    batches = [
        {"id": key, **{name: metadata.get(name) for name in
                      ("stage", "profile", "seed", "model", "count_per_condition", "variant", "workflow_length",
                       "verification_budget")}}
        for key, (metadata, _) in catalog.items()
    ]
    if selected is None:
        return {"batches": batches, "selected": None, "trials": []}
    metadata, directory = catalog[selected]
    conditions = metadata.get("conditions", CONDITIONS)
    running = is_running(directory)
    active_generation = (directory / "manifest.json").stat().st_mtime_ns if running else None
    preflight = directory / "preflight.json"
    trials = [
        trial_snapshot(directory, scenario, condition, active_generation)
        for scenario in metadata["scenarios"] for condition in conditions
    ]
    for row in trials:
        row["model"] = metadata.get("model")
        row["max_output_tokens"] = metadata.get("max_output_tokens")
    cohort = matching_budget_cohort(catalog, metadata, directory)
    budget_cells = budget_comparison(cohort)
    result = {
        "batches": batches,
        "selected": selected,
        "manifest": {key: value for key, value in metadata.items() if key != "scenarios"},
        "max_output_tokens": metadata.get("max_output_tokens"),
        "conditions": conditions,
        "budget_comparison": budget_cells,
        "progress": {
            condition: {
                "started": sum(bool(list((directory / condition / scenario["request_id"]).glob("attempt-*")))
                                for scenario in metadata["scenarios"]),
                "running": sum(
                    1 for scenario in metadata["scenarios"]
                    if (attempts := sorted((directory / condition / scenario["request_id"]).glob("attempt-*")))
                    and active_generation is not None
                    and not (attempts[-1] / "result.json").is_file()
                    and attempts[-1].stat().st_mtime_ns >= active_generation
                ),
            } for condition in conditions
        },
        "running": running,
        "preflight": read_json(preflight) if preflight.exists() else None,
        "trials": trials,
    }
    if len(budget_cells) > 1:
        result["handoff_view"] = any("handoff" in entry for _, entry, _ in cohort)
        result["output_cap_view"] = any(entry.get("max_output_tokens") is not None for _, entry, _ in cohort)
        # The comparison entries are already restricted to the same experiment
        # cohort. Add its individual trial rows so a live dashboard can show
        # aggregate activity across budgets, including pending scenarios.
        sweep_trials = []
        for batch_id, cell_metadata, cell_directory in cohort:
            handoff_rows = handoff_trials(root, batch_id, cell_metadata, cell_directory)
            if handoff_rows is not None:
                cell_trials = handoff_rows
            elif batch_id == selected:
                cell_trials = trials
            else:
                cell_running = is_running(cell_directory)
                cell_generation = ((cell_directory / "manifest.json").stat().st_mtime_ns
                                   if cell_running else None)
                cell_conditions = cell_metadata.get("conditions", CONDITIONS)
                cell_trials = [
                    trial_snapshot(cell_directory, scenario, condition, cell_generation)
                    for scenario in cell_metadata["scenarios"] for condition in cell_conditions
                ]
            for row in cell_trials:
                row["verification_budget"] = cell_metadata.get("verification_budget")
                row["batch_id"] = batch_id
                row.setdefault("model", cell_metadata.get("model"))
                row.setdefault("max_output_tokens", cell_metadata.get("max_output_tokens"))
                sweep_trials.append(row)
        sweep_trials.sort(key=lambda row: (row["request_id"],
                                           float("inf") if row["verification_budget"] is None else row["verification_budget"],
                                           row["condition"]))
        result["sweep_trials"] = sweep_trials
    return result


def serve(root, port):
    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path in ("/", "/sweep"):
                payload = PAGE.read_bytes()
                content_type = "text/html; charset=utf-8"
            elif url.path == "/controlled":
                payload = PAGE.with_name("controlled.html").read_bytes()
                content_type = "text/html; charset=utf-8"
            elif url.path == "/api/controlled":
                from controlled_report import progress

                payload = json.dumps(progress(root)).encode()
                content_type = "application/json"
            elif url.path == "/api/results":
                params = parse_qs(url.query)
                selection = params.get("batch", [None])[0]
                payload = json.dumps(snapshot(root, selection, sweep_view=params.get("view", [None])[0] == "sweep"
                                              and selection is None)).encode()
                content_type = "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler) as server:
        print(f"Dashboard available at http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path(__file__).with_name("results"))
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    try:
        serve(args.results.resolve(), args.port)
    except KeyboardInterrupt:
        pass
