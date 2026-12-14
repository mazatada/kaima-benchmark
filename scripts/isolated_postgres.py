"""Optional repository-local PostgreSQL for test hosts without Docker."""

from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile

import psycopg
from psycopg.conninfo import make_conninfo


@contextmanager
def isolated_postgres(runtime):
    runtime = Path(runtime).resolve()
    binaries = runtime / "usr/lib/postgresql/16/bin"
    env = os.environ | {"LD_LIBRARY_PATH": str(runtime / "usr/lib/x86_64-linux-gnu")}

    def run(name, *args):
        subprocess.run([str(binaries / name), *args], env=env, check=True,
                       capture_output=True, text=True, timeout=45)

    with tempfile.TemporaryDirectory(prefix="kaima-pg-") as directory:
        root = Path(directory)
        cluster = root / "cluster"
        password = secrets.token_hex(24)
        pwfile = root / "password"
        pwfile.write_text(password)
        pwfile.chmod(0o600)
        run("initdb", "-D", str(cluster), "-L", str(runtime / "usr/share/postgresql/16"),
            "--username=kaima_test", "--pwfile=" + str(pwfile), "--auth=scram-sha-256", "--encoding=UTF8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        started = False
        try:
            run("pg_ctl", "-D", str(cluster), "-l", str(root / "postgres.log"),
                "-o", f"-h 127.0.0.1 -p {port} -k {root}", "-w", "start")
            started = True
            dsn = make_conninfo(host="127.0.0.1", port=port, dbname="postgres",
                               user="kaima_test", password=password)
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE DATABASE kaima_task3_test")
                version = conn.execute("SHOW server_version").fetchone()[0]
            print(f"Isolated local PostgreSQL {version}", flush=True)
            yield make_conninfo(dsn, dbname="kaima_task3_test")
        finally:
            if started:
                run("pg_ctl", "-D", str(cluster), "-m", "fast", "-w", "stop")
    print("Removed the isolated PostgreSQL cluster.", flush=True)
