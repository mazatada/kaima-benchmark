"""Run all regressions and real projection acceptance against isolated runtimes."""

import os
import subprocess
import sys

from isolated_openviking import ROOT, isolated_openviking
from isolated_postgres import isolated_postgres


with isolated_openviking() as provider_env:
    env = os.environ | provider_env
    runtime = os.environ.get("KAIMA_TEST_PG_RUNTIME")
    if runtime:
        with isolated_postgres(runtime) as dsn:
            env.update(KAIMA_TEST_DSN=dsn, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1")
            for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONPATH"):
                env.pop(key, None)
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short", *sys.argv[1:]],
                cwd=ROOT, env=env, timeout=180,
            )
    else:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/test_postgres.py"), "--tb=short", *sys.argv[1:]],
            cwd=ROOT, env=env, timeout=240,
        )
raise SystemExit(result.returncode)
