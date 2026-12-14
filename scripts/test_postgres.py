"""Run the full suite against a disposable Kaima-only PostgreSQL container.

Requires Docker and the existing postgres:16 image. No shared DB or host PG
configuration is used. The container and its anonymous volume are removed.
"""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]


def docker(*args, env=None):
    return subprocess.run(
        ["docker", *args], check=True, text=True, capture_output=True, timeout=60, env=env,
    ).stdout.strip()


def main():
    name = f"kaima-task3-test-{uuid4().hex[:12]}"
    password = secrets.token_hex(24)
    created = False
    try:
        # Publish on localhost only, at an automatically allocated port.
        # Credentials live only in this disposable test environment.
        docker(
            "run", "--detach", "--pull=never", "--name", name,
            "--label", "kaima.task=task3-test", "--publish", "127.0.0.1::5432",
            "--env", "POSTGRES_DB=kaima_task3_test",
            "--env", "POSTGRES_PASSWORD", "postgres:16",
            env=os.environ | {"POSTGRES_PASSWORD": password},
        )
        created = True
        port = docker("port", name, "5432/tcp").rsplit(":", 1)[1]
        env = os.environ.copy()
        for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONPATH"):
            env.pop(key, None)
        env.update(
            KAIMA_TEST_DSN=(f"host=127.0.0.1 port={port} dbname=kaima_task3_test "
                            f"user=postgres password={password}"),
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1",
        )
        # pg_isready alone can briefly see the image's temporary init server.
        import psycopg
        for _ in range(60):
            try:
                with psycopg.connect(env["KAIMA_TEST_DSN"], connect_timeout=1) as conn:
                    version = conn.execute("SHOW server_version").fetchone()[0]
                break
            except psycopg.OperationalError:
                time.sleep(0.5)
        else:
            raise RuntimeError("Isolated PostgreSQL did not become ready")
        print(f"Isolated PostgreSQL {version}; image {docker('inspect', '--format', '{{.Image}}', name)}", flush=True)
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *sys.argv[1:]],
            cwd=ROOT, env=env, timeout=180,
        ).returncode
    except subprocess.CalledProcessError as error:
        print(f"Docker operation failed (exit {error.returncode}). Requires local postgres:16 image.", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("Test setup or execution timed out.", file=sys.stderr)
        return 1
    finally:
        if created:
            docker("rm", "--force", "--volumes", name)
            print("Removed the isolated Kaima test container and volume.", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
