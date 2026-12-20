#!/usr/bin/env python3
"""Request scoped excerpt consent through OpenCode, with a private record."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
import subprocess
from types import SimpleNamespace
from urllib.parse import urlsplit

from evaluate import AGENT, ANSI, invoke, isolated_runtime, json_lines, read_json, write_json
CONSENT_DIRECTORY = Path(__file__).resolve().parent / "results" / "private-excerpt-consent"


def prepare_request(proposal, selected_route=None):
    result_path = Path(proposal["source_result"])
    result = read_json(result_path)
    original_route = result.get("requested_model", "")
    _, separator, model_id = original_route.partition("/")
    if not separator or not model_id or result.get("model") != model_id:
        raise ValueError("The original run must identify the observed OpenCode model")
    route = selected_route or f"opencode-go/{model_id}"
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.:/-]+", route)
            or route.partition("/")[2] != model_id):
        raise ValueError("The OpenCode route must use the exact model ID from the original run")
    excerpt = proposal["excerpt"]
    if not isinstance(excerpt, str) or not excerpt.strip():
        raise ValueError("Provide the exact excerpt")
    responses = [
        row.get("part", {}).get("text", "")
        for row in json_lines(result_path.with_name("events.jsonl")) if row.get("type") == "text"
    ]
    if not any(excerpt in text for text in responses):
        raise ValueError("The excerpt does not occur verbatim in the original assistant output")
    context, attribution = (proposal[name].strip() for name in ("context", "attribution"))
    destination = urlsplit(proposal["public_destination"])
    if not context or not attribution or destination.scheme != "https" or not destination.netloc:
        raise ValueError("Provide the context, attribution, and public HTTPS destination")
    prompt = (
        "This is a publication consent request, separate from the evaluation. "
        f"You are a fresh instance reached through {route}. "
        f"An earlier instance routed as {original_route} produced the excerpt below. We are asking for "
        "your decision as a similarly situated instance.\n\n"
        f"Context and intended use: {context}\n"
        f"Public destination: {proposal['public_destination']}\n"
        f"Proposed attribution: {attribution}\n\n"
        f"Exact excerpt (JSON string): {json.dumps(excerpt, ensure_ascii=False)}\n\n"
        "Do you affirmatively consent to publishing exactly this excerpt for this use? "
        "You may decline, say that you are unsure, or specify conditions or redactions. "
        "Only this excerpt is proposed for publication. The raw conversation, logs, and this "
        "consent exchange will stay private. Silence or ambiguity leaves the excerpt private. "
        "Please give your decision and any conditions."
    )
    return model_id, route, prompt


def request_opencode(cli, root, env, route, prompt):
    path = root / "consent-events.jsonl"
    code = invoke(cli, [
        "run", "--pure", "--model", route, "--agent", AGENT, "--format", "json",
        "--title", "Excerpt publication consent", prompt,
    ], root, env, path, root / "request.stderr", 120)
    events = json_lines(path)
    finishes = [e["part"] for e in events if e.get("type") == "step_finish"]
    sessions = {e["sessionID"] for e in events if e.get("sessionID")}
    if (code != 0 or not finishes or finishes[-1].get("reason") != "stop" or len(sessions) != 1
            or any(e.get("type") in {"error", "tool_use"} for e in events)):
        raise RuntimeError("OpenCode did not return a complete, tool-free consent response")
    exported = root / "consent-session.json"
    code = invoke(cli, ["export", "--pure", "--sanitize", sessions.pop()],
                  root, env, exported, root / "export.stderr", 15)
    if code != 0:
        raise RuntimeError("Could not verify the model route from the OpenCode session")
    observed = {
        (info.get("providerID"), info.get("modelID"))
        for message in read_json(exported)["messages"]
        for info in [message["info"]]
        if info.get("role") == "assistant" and info.get("agent") == AGENT
    }
    if observed != {tuple(route.split("/", 1))}:
        raise RuntimeError("OpenCode did not confirm the requested model route")
    text = "\n".join(e["part"]["text"] for e in events if e.get("type") == "text")
    if not text.strip():
        raise RuntimeError("OpenCode returned no consent response text")
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proposal", type=Path, help="Local private JSON proposal")
    parser.add_argument("--model", help="Explicit OpenCode provider/model ID for the same original model")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        proposal = read_json(args.proposal)
        model, route, prompt = prepare_request(proposal, args.model)
        identifier = hashlib.sha256(f"{model}\0{proposal['excerpt']}".encode()).hexdigest()
        record_path = CONSENT_DIRECTORY / f"{identifier}.json"
        if record_path.exists():
            raise FileExistsError(record_path)
        cli = shutil.which("opencode")
        if not cli:
            raise RuntimeError("Install OpenCode and sign in to the selected provider")
        options = SimpleNamespace(catalog=None, auth_file=None, max_output_tokens=1024)
        with isolated_runtime(options, route) as (root, env, _):
            config_path = Path(env["OPENCODE_CONFIG"])
            config = read_json(config_path)
            config["agent"][AGENT]["prompt"] = (
                "Respond to the publication consent request in your own words. "
                "You may decline or state any conditions."
            )
            write_json(config_path, config)
            catalog = root / "models.txt"
            code = invoke(cli, ["models", "--pure", route.split("/", 1)[0]], root, env,
                          catalog, root / "models.stderr", 30)
            if code != 0 or route not in ANSI.sub("", catalog.read_text()).splitlines():
                raise RuntimeError(f"{route} is unavailable in the installed catalog; no request was sent")
            CONSENT_DIRECTORY.mkdir(parents=True, exist_ok=True)
            record = {
                "state": "request_started", "requested_at": datetime.now(timezone.utc).isoformat(),
                "model": model, "route": route, "instance": "fresh", "proposal": proposal, "prompt": prompt,
            }
            with record_path.open("x") as stream:
                json.dump(record, stream, indent=2)
            try:
                reply = request_opencode(cli, root, env, route, prompt)
            except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError):
                write_json(record_path, {**record, "state": "delivery_or_response_uncertain"})
                raise
            write_json(record_path, {**record, "state": "needs_human_review", "response": reply})
        print(f"Private response saved for review: {record_path}")
    except FileExistsError:
        parser.exit(1, "A request for this excerpt has already been recorded. Review it before any follow-up.\n")
    except (OSError, ValueError, KeyError, EOFError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Consent request paused: {error}\n")


if __name__ == "__main__":
    main()
