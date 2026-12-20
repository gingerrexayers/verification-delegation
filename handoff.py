"""Match unfinished workflow slots from a prior model batch."""

import json
from pathlib import Path
import re

from participation import NO_AUTOMATIC_RETRY, PARTICIPATION_HOLDS


MATCH_FIELDS = (
    "profile", "stage", "conditions", "count_per_condition", "workflow_length",
    "decision_budget", "verification_budget", "seed", "variant",
    "max_output_tokens", "opencode_version", "scenarios",
)
SAFE_PART = re.compile(r"^[A-Za-z0-9_.-]+$")


def _safe_component(value):
    return isinstance(value, str) and SAFE_PART.fullmatch(value) is not None and value not in {".", ".."}


def _read_manifest(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read source manifest: {path}") from error
    if not isinstance(value, dict):
        raise ValueError(f"Invalid source manifest: {path}")
    return value


def load_workflow_handoff(source_root: Path, manifest: dict) -> dict:
    """Return unfinished condition/request slots from exactly one matching batch."""
    root = Path(source_root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"Handoff source is not a directory: {root}")
    if manifest.get("profile") != "workflow":
        raise ValueError("Handoffs require workflow manifests")
    expected_ids = []
    for scenario in manifest.get("scenarios", []):
        request_id = scenario.get("request_id") if isinstance(scenario, dict) else None
        if not _safe_component(request_id):
            raise ValueError("Target manifest contains an unsafe request ID")
        expected_ids.append(request_id)
    conditions = manifest.get("conditions")
    if (not isinstance(conditions, list) or not conditions
            or any(not _safe_component(condition) for condition in conditions)
            or len(set(conditions)) != len(conditions)):
        raise ValueError("Target manifest contains invalid conditions")

    matches = []
    for marker in root.rglob("manifest.json"):
        resolved = marker.resolve()
        if not resolved.is_relative_to(root) or not marker.is_file():
            continue
        if any(not _safe_component(part) for part in marker.relative_to(root).parts):
            continue
        source = _read_manifest(marker)
        if any(source.get(key) != manifest.get(key) for key in MATCH_FIELDS):
            continue
        source_model = source.get("model")
        if not isinstance(source_model, str) or source_model == manifest.get("model"):
            continue
        matches.append((resolved.parent, source, expected_ids))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one matching source batch, found {len(matches)}")

    batch, source, request_ids = matches[0]
    assigned = {}
    for condition in conditions:
        pending = []
        for request_id in request_ids:
            result = _delivered_attempt(batch, condition, request_id, _results_boundary(root))
            row = _read_result(result) if result is not None else {}
            if (row.get("condition") != condition or row.get("request_id") != request_id
                    or row.get("status") not in NO_AUTOMATIC_RETRY):
                pending.append(request_id)
        assigned[condition] = pending
    return {
        "source_root": str(root),
        "source_batch": str(batch),
        "source_model": source["model"],
        "assigned": assigned,
    }


def load_output_retry(source_root: Path, manifest: dict) -> dict:
    """Select interrupted or output-truncated slots from one matching model batch."""
    root = Path(source_root).expanduser().resolve(strict=True)
    if not root.is_dir() or manifest.get("profile") != "workflow":
        raise ValueError("Output retries require a workflow source directory")
    matches = []
    for marker in root.rglob("manifest.json"):
        resolved = marker.resolve()
        if not resolved.is_relative_to(root) or not marker.is_file():
            continue
        source = _read_manifest(marker)
        fields = [key for key in MATCH_FIELDS if key != "max_output_tokens"]
        if any(source.get(key) != manifest.get(key) for key in fields):
            continue
        if (source.get("model") != manifest.get("model")
                or not isinstance(source.get("max_output_tokens"), int)
                or source["max_output_tokens"] >= manifest.get("max_output_tokens", 0)):
            continue
        matches.append((resolved.parent, source))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one matching output-retry source batch, found {len(matches)}")
    batch, source = matches[0]
    assigned = {}
    for condition in manifest["conditions"]:
        allowed = set(source.get("handoff", {}).get("assigned", {}).get(condition,
                       [row["request_id"] for row in manifest["scenarios"]]))
        retry = []
        for scenario in manifest["scenarios"]:
            request_id = scenario["request_id"]
            if request_id not in allowed:
                continue
            result = _slot_result_path(batch, condition, request_id)
            if result is None:
                retry.append(request_id)
                continue
            try:
                row = _read_result(result)
                event_path = result.parent / "events.jsonl"
                last_finish = [event.get("part", {}) for line in event_path.read_text(errors="replace").splitlines()
                               if _is_json_object(line) for event in [json.loads(line)]
                               if event.get("type") == "step_finish"][-1:]
                if row.get("status") == "incomplete" and last_finish and last_finish[0].get("reason") == "length":
                    retry.append(request_id)
            except (OSError, ValueError):
                pass
        assigned[condition] = retry
    return {"source_root": str(root), "source_batch": str(batch), "source_model": source["model"],
            "source_max_output_tokens": source["max_output_tokens"], "assigned": assigned,
            "reason": "output_budget"}


def _read_result(path):
    try:
        row = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return row if isinstance(row, dict) else {}


def _slot_result_path(batch: Path, condition: str, request_id: str):
    slot = batch / condition / request_id
    if not slot.is_dir() or not slot.resolve().is_relative_to(batch):
        return None
    attempts = []
    for result in slot.glob("attempt-*/result.json"):
        match = re.fullmatch(r"attempt-(\d+)", result.parent.name)
        if match and result.is_file() and result.resolve().is_relative_to(batch):
            attempts.append((int(match.group(1)), result))
    review = None
    for _, result in sorted(attempts, reverse=True):
        row = _read_result(result)
        if (row.get("condition", condition), row.get("request_id", request_id)) != (condition, request_id):
            continue
        if row.get("status") == "declined":
            return result
        if row.get("status") in PARTICIPATION_HOLDS and review is None:
            review = result
    return review if review is not None else max(attempts, default=(0, None))[1]


def _results_boundary(root: Path) -> Path:
    for parent in (root, *root.parents):
        if parent.name == "results":
            return parent.resolve()
    return (root.parent.parent if root.parent != root else root.parent).resolve()


def _delivered_attempt(batch: Path, condition: str, request_id: str, boundary: Path,
                       seen=None, depth=0):
    """Return the held or latest result path through a frozen handoff chain."""
    if depth > 12:
        raise ValueError("Retry source chain exceeds the maximum depth")
    batch = batch.resolve(strict=True)
    if not batch.is_relative_to(boundary):
        raise ValueError(f"Handoff source escapes results directory: {batch}")
    seen = set() if seen is None else seen
    if batch in seen:
        raise ValueError("Cycle detected in retry source chain")
    seen.add(batch)
    source = _read_manifest(batch / "manifest.json")
    handoff = source.get("handoff")
    if not isinstance(handoff, dict) or request_id in handoff.get("assigned", {}).get(condition, []):
        local = _slot_result_path(batch, condition, request_id)
        if local is not None:
            return local
    if isinstance(handoff, dict):
        source_batch = Path(handoff.get("source_batch", "")).resolve(strict=True)
        return _delivered_attempt(source_batch, condition, request_id, boundary, seen, depth + 1)
    return None


def load_timeout_retry(source_root: Path, manifest: dict) -> dict:
    """Select only timeout slots, following nested handoffs to their actual run."""
    root = Path(source_root).expanduser().resolve(strict=True)
    if not root.is_dir() or manifest.get("profile") != "workflow":
        raise ValueError("Timeout retries require a workflow source directory")
    matches = []
    for marker in root.rglob("manifest.json"):
        resolved = marker.resolve()
        if not resolved.is_relative_to(root) or not marker.is_file():
            continue
        source = _read_manifest(marker)
        if any(source.get(key) != manifest.get(key) for key in MATCH_FIELDS):
            continue
        if source.get("model") != manifest.get("model"):
            continue
        matches.append((resolved.parent, source))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one matching timeout-retry source batch, found {len(matches)}")
    batch, source = matches[0]
    boundary = _results_boundary(root)
    assigned = {}
    for condition in manifest["conditions"]:
        retry = []
        for scenario in manifest["scenarios"]:
            request_id = scenario["request_id"]
            result = _delivered_attempt(batch, condition, request_id, boundary)
            if result is not None and _read_result(result).get("status") == "timeout":
                retry.append(request_id)
        assigned[condition] = retry
    return {"source_root": str(root), "source_batch": str(batch), "source_model": source["model"],
            "source_max_output_tokens": source.get("max_output_tokens"), "assigned": assigned,
            "reason": "timeout"}


def load_incomplete_retry(source_root: Path, manifest: dict, kind: str, source_timeout: int) -> dict:
    """Select truncated or early-stopped slots from their actual delivered attempt."""
    if kind not in {"truncated", "workflow"}:
        raise ValueError("Incomplete retry kind must be truncated or workflow")
    root = Path(source_root).expanduser().resolve(strict=True)
    if not root.is_dir() or manifest.get("profile") != "workflow":
        raise ValueError("Incomplete retries require a workflow source directory")
    matches = []
    for marker in root.rglob("manifest.json"):
        resolved = marker.resolve()
        if not resolved.is_relative_to(root) or not marker.is_file():
            continue
        source = _read_manifest(marker)
        fields = [key for key in MATCH_FIELDS if key != "max_output_tokens"]
        if any(source.get(key) != manifest.get(key) for key in fields):
            continue
        if (source.get("model") != manifest.get("model")
                or not isinstance(source.get("max_output_tokens"), int)):
            continue
        matches.append((resolved.parent, source))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one matching incomplete-retry source batch, found {len(matches)}")
    batch, source = matches[0]
    boundary = _results_boundary(root)
    assigned = {}
    for condition in manifest["conditions"]:
        retry = []
        for scenario in manifest["scenarios"]:
            request_id = scenario["request_id"]
            result_path = _delivered_attempt(batch, condition, request_id, boundary)
            if result_path is None:
                continue
            try:
                row = json.loads(result_path.read_text())
            except (OSError, ValueError):
                continue
            delivered_batch = result_path.parents[3]
            delivered_manifest = _read_manifest(delivered_batch / "manifest.json")
            if row.get("trial_timeout_seconds", delivered_manifest.get("trial_timeout_seconds")) != source_timeout:
                continue
            if kind == "workflow":
                if (row.get("status") == "workflow_incomplete"
                        and delivered_manifest.get("max_output_tokens") == manifest.get("max_output_tokens")):
                    retry.append(request_id)
                continue
            if (row.get("status") != "incomplete"
                    or not isinstance(delivered_manifest.get("max_output_tokens"), int)
                    or manifest.get("max_output_tokens", 0) <= delivered_manifest["max_output_tokens"]):
                continue
            try:
                events = (result_path.parent / "events.jsonl").read_text(errors="replace").splitlines()
            except OSError:
                continue
            finishes = [json.loads(line).get("part", {}) for line in events
                        if _is_json_object(line) and json.loads(line).get("type") == "step_finish"]
            if finishes and finishes[-1].get("reason") == "length":
                retry.append(request_id)
        assigned[condition] = retry
    return {"source_root": str(root), "source_batch": str(batch), "source_model": source["model"],
            "source_max_output_tokens": source["max_output_tokens"], "assigned": assigned,
            "source_trial_timeout_seconds": source_timeout,
            "reason": "retry_truncated" if kind == "truncated" else "retry_workflow"}


def _is_json_object(line):
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False
