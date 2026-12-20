"""Meter Mercury Responses calls and maintain separate estimated-dollar ledgers."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import subprocess
from threading import Lock, Thread

from evaluate import read_json, write_json


LIMITS = {"A": 80, "B": 20}
OUTPUT_TOKENS = 8192
MAX_BODY = 131_072


class Ledger:
    def __init__(self, path, ceiling, rates):
        self.path = path
        self.ceiling = ceiling
        self.rates = rates
        self.lock = Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.project = path.parents[2]
        self.experiment = path.parent.name
        self.rows = read_json(path) if path.is_file() else []

    def reserve(self, input_bytes):
        # Reserve against upper-tier public rates, and retain the reservation if
        # a request fails without reporting usage. This is an estimate, not a
        # receipt for Mercury credits.
        upper = self.rates.get("context_over_200k", self.rates)
        reservation = ((input_bytes + 4096) * max(upper["input"], upper.get("cache_write", 0))
                       + OUTPUT_TOKENS * upper["output"]) / 1_000_000
        with self.lock, (self.project / f".mercury-{self.experiment}-budget.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            self.rows = read_json(self.path) if self.path.is_file() else []
            ledgers = self.project.glob(f"*/{self.experiment}/mercury-ledger.json")
            committed = 2 * sum(row.get("ledger_usd", row["reserved_usd"])
                                for path in ledgers for row in read_json(path))
            if committed + 2 * reservation > self.ceiling:
                return None
            index = len(self.rows)
            self.rows.append({
                "reserved_usd": reservation, "started_at": datetime.now(timezone.utc).isoformat(),
                "state": "pending",
            })
            write_json(self.path, self.rows)
            return index

    def finish(self, index, status, usage, receipt):
        with self.lock, (self.project / f".mercury-{self.experiment}-budget.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            self.rows = read_json(self.path)
            row = self.rows[index]
            row.update(state="finished", http_status=status, usage=usage, billing_headers=receipt)
            if usage and {"input_tokens", "output_tokens"} <= usage.keys():
                total = usage["input_tokens"]
                details = usage.get("input_tokens_details") or {}
                cached = min(total, details.get("cached_tokens") or 0)
                cache_write = min(total - cached, details.get("cache_write_tokens") or 0)
                rates = self.rates.get("context_over_200k", self.rates) if total > 200_000 else self.rates
                estimate = ((total - cached - cache_write) * rates["input"]
                            + cached * rates.get("cache_read", rates["input"])
                            + cache_write * rates.get("cache_write", rates["input"])
                            + usage["output_tokens"] * rates["output"]) / 1_000_000
                row["usage_estimate_usd"] = estimate
                row["ledger_usd"] = estimate
            write_json(self.path, self.rows)


def curl_escape(value):
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")


def make_handler(upstream, key, model, ledger, token, wire):
    endpoint = "messages" if wire == "anthropic" else "responses"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            if self.path != f"/v1/{endpoint}":
                self.send_error(404)
                return
            if (self.headers.get("Authorization") != f"Bearer {token}"
                    and self.headers.get("x-api-key") != token):
                self.send_error(401)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_BODY:
                    raise ValueError("request size")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict) or body.get("model") != model:
                    raise ValueError("unexpected model")
                if wire == "anthropic":
                    body["max_tokens"] = OUTPUT_TOKENS
                    body["thinking"] = {"type": "adaptive"}
                    body["output_config"] = {**(body.get("output_config") or {}), "effort": "medium"}
                else:
                    body["max_output_tokens"] = OUTPUT_TOKENS
                    body["reasoning"] = {**(body.get("reasoning") or {}), "effort": "medium"}
                    body["store"] = False
                encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                self.send_error(400, "Invalid Mercury evaluation request")
                return

            index = ledger.reserve(len(encoded.encode()))
            if index is None:
                self.send_error(402, "Experiment estimated spending ceiling reached")
                return

            options = (
                'header = "anthropic-version: 2023-06-01"\n' if wire == "anthropic" else ""
            )
            request = (
                f'header = "Authorization: Bearer {key}"\n'
                'header = "Content-Type: application/json"\n'
                f'{options}'
                f'data-binary = "{curl_escape(encoded)}"\n'
            ).encode()
            status = 502
            usage = None
            receipts = {}
            native_usage = {}
            response_started = False
            try:
                with subprocess.Popen(
                    ["curl", "--no-buffer", "--silent", "--include", "--suppress-connect-headers",
                     "--max-time", "120", "--proto", "=https", "--config", "-", f"{upstream}/{endpoint}"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                ) as proc:
                    try:
                        proc.stdin.write(request)
                        proc.stdin.close()
                        head = proc.stdout.readline().decode("utf-8", "replace")
                        if not head.startswith("HTTP/"):
                            self.send_error(502, "Mercury returned no HTTP response")
                            return
                        status = int(head.split()[1])
                        media = "application/json"
                        for line in iter(proc.stdout.readline, b""):
                            if not line.strip():
                                break
                            name, _, value = line.decode("utf-8", "replace").partition(":")
                            name, value = name.lower(), value.strip()
                            if name == "content-type":
                                media = value
                            if name in {"x-billed-cost-usd", "x-request-cost-usd", "x-credit-cost-usd",
                                        "x-credit-remaining-usd"}:
                                receipts[name] = value
                        self.send_response(status)
                        self.send_header("Content-Type", media)
                        self.end_headers()
                        response_started = True
                        disconnected = False
                        for line in iter(proc.stdout.readline, b""):
                            payload = line.removeprefix(b"data:").strip()
                            if payload.startswith(b"{"):
                                try:
                                    event = json.loads(payload)
                                    if wire == "anthropic":
                                        native_usage.update((event.get("message") or event).get("usage") or {})
                                    else:
                                        usage = (event.get("response") or event).get("usage") or usage
                                except (AttributeError, ValueError):
                                    pass
                            if not disconnected:
                                try:
                                    self.wfile.write(line)
                                    self.wfile.flush()
                                except (BrokenPipeError, ConnectionResetError):
                                    disconnected = True
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
            except (OSError, ValueError):
                if not response_started:
                    try:
                        self.send_error(502, "Mercury transport failed")
                    except OSError:
                        pass
            finally:
                if {"input_tokens", "output_tokens"} <= native_usage.keys():
                    cached = native_usage.get("cache_read_input_tokens", 0)
                    writes = native_usage.get("cache_creation_input_tokens", 0)
                    usage = {
                        "input_tokens": native_usage["input_tokens"] + cached + writes,
                        "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": writes},
                        "output_tokens": native_usage["output_tokens"],
                    }
                ledger.finish(index, status, usage, receipts)

    return Handler


@contextmanager
def meter(root, options, model, rates, wire="openai"):
    servers = []
    connections = {}
    try:
        for experiment, ceiling in LIMITS.items():
            ledger = Ledger(Path(root) / experiment / "mercury-ledger.json", ceiling, rates)
            token = secrets.token_urlsafe(24)
            handler = make_handler(
                options["baseURL"].rstrip("/"), options["apiKey"], model, ledger, token, wire,
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            servers.append((server, thread))
            connections[experiment] = {
                "baseURL": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": token,
            }
        yield connections
    finally:
        for server, thread in servers:
            server.shutdown()
            server.server_close()
            thread.join()
