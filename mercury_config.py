"""Discover and verify Mercury's native OpenCode provider without inference."""

import getpass
import json
import os
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit


GATEWAY = "https://interview-llm-gateway.mercury.com"
PROVIDER = "mercury-interview"


def fetch_provider(key):
    if not key or not key.isascii() or not all(c.isalnum() or c in "_-" for c in key):
        raise ValueError("A valid Mercury credential is required")
    response = subprocess.run(
        ["curl", "--fail", "--silent", "--show-error", "--max-time", "20", "--config", "-",
         f"{GATEWAY}/v1/hal10k/opencode-config"],
        input=f'header = "Authorization: Bearer {key}"\n',
        capture_output=True, text=True, check=False,
    )
    if response.returncode:
        raise RuntimeError(f"Mercury configuration request failed (curl exit {response.returncode})")
    config = json.loads(response.stdout)
    selected = config["provider"][PROVIDER]
    base_url = selected["options"]["baseURL"].replace("{env:MERCURY_INTERVIEW_BASE_URL}", GATEWAY)
    endpoint = urlsplit(base_url)
    gateway = urlsplit(GATEWAY)
    if (endpoint.scheme, endpoint.netloc) != (gateway.scheme, gateway.netloc):
        raise ValueError("Mercury returned an unexpected provider endpoint")
    if selected.get("npm") != "@ai-sdk/openai":
        raise ValueError("Mercury returned an unexpected OpenCode provider package")
    return {
        "name": selected.get("name", "Mercury Interview"),
        "npm": selected["npm"],
        "options": {"baseURL": base_url, "apiKey": key},
        "models": selected["models"],
    }


def check_opencode(provider):
    executable = shutil.which("opencode")
    if executable is None:
        raise RuntimeError("OpenCode was not found")
    catalog_provider = {
        **provider, "options": {**provider["options"], "apiKey": "catalog-check-no-inference"},
    }
    with tempfile.TemporaryDirectory(prefix="provenance-mercury-catalog-") as root:
        env = {
            "HOME": root,
            "PATH": os.defpath,
            "XDG_CACHE_HOME": root,
            "XDG_CONFIG_HOME": root,
            "XDG_DATA_HOME": root,
            "XDG_STATE_HOME": root,
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "true",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_CONFIG_CONTENT": json.dumps({
                "enabled_providers": [PROVIDER],
                "permission": {"*": "deny"},
                "provider": {PROVIDER: catalog_provider},
            }),
        }
        result = subprocess.run(
            [executable, "models", "--pure", PROVIDER], cwd=root, env=env,
            capture_output=True, text=True, timeout=30, check=False,
        )
    if result.returncode:
        raise RuntimeError(f"OpenCode catalog verification failed (exit {result.returncode})")
    return sorted(line.strip() for line in result.stdout.splitlines() if line.startswith(f"{PROVIDER}/"))


def main():
    key = os.environ.pop("MERCURY_INTERVIEW_API_KEY", None) or getpass.getpass("Mercury credential: ")
    provider = fetch_provider(key)
    models = check_opencode(provider)
    print(json.dumps({
        "provider": PROVIDER,
        "configured_models": models,
        "configured_models_with_cost": sorted(
            model for model, spec in provider["models"].items() if spec.get("cost")
        ),
    }, indent=2))


if __name__ == "__main__":
    main()
