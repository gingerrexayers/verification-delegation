"""Reuse disposable package downloads while leaving trial state isolated."""

import os
from pathlib import Path
from contextlib import contextmanager
import random
import sys
from types import SimpleNamespace


def configure_package_cache(env):
    cache = Path(f"/tmp/provenance-package-cache-{os.getuid()}")
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.is_symlink() or cache.stat().st_uid != os.getuid():
        raise RuntimeError("Unexpected owner of the temporary package cache")
    env["npm_config_cache"] = str(cache / "npm")
    env["BUN_INSTALL_CACHE_DIR"] = str(cache / "bun")


def main():
    import evaluate

    original_runtime = evaluate.isolated_runtime

    @contextmanager
    def cached_runtime(*args, **kwargs):
        with original_runtime(*args, **kwargs) as (root, env, model):
            configure_package_cache(env)
            yield root, env, model

    evaluate.isolated_runtime = cached_runtime
    if os.environ.get("PROVENANCE_PRIORITIZE_UNSTARTED") == "1":
        output = Path(sys.argv[sys.argv.index("--output") + 1])
        markers = list(output.rglob("manifest.json"))
        if len(markers) != 1:
            raise ValueError("Priority recovery requires exactly one existing batch manifest")
        batch = markers[0].parent

        class CoverageRandom(random.Random):
            def shuffle(self, items):
                super().shuffle(items)
                if items and isinstance(items[0], tuple):
                    def prior_attempts(slot):
                        scenario, condition = slot
                        folder = batch / condition / scenario["request"]["id"]
                        return sum(1 for attempt in folder.glob("attempt-*") if attempt.is_dir())

                    items.sort(key=prior_attempts)

        evaluate.random = SimpleNamespace(Random=CoverageRandom)
    evaluate.main()


if __name__ == "__main__":
    main()
