"""Disposable OpenViking process for Kaima tests; no existing provider state."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import time
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
MODEL_SHA256 = "ab9b81d9cd329c712eee379cf0068eabe6a5e2a01d0def61535eba9384085e2c"
MODEL_NAME = "bge-small-zh-v1.5-f16"


@contextmanager
def isolated_openviking(*, port=None):
    # A rebuild can keep the real endpoint/recipe while discarding every data file.
    # Existing callers still get an automatically selected port.
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("Expected a TCP port in 1..65535")
    executable = ROOT / ".kaima/openviking-venv/bin/openviking-server"
    model = ROOT / f".kaima/models/{MODEL_NAME}.gguf"
    if not executable.is_file() or not model.is_file():
        raise RuntimeError("Prepare the isolated server environment and model; see docs/task-4.md")
    if hashlib.sha256(model.read_bytes()).hexdigest() != MODEL_SHA256:
        raise RuntimeError("Local embedding model checksum mismatch")
    with tempfile.TemporaryDirectory(prefix="kaima-task4-") as directory:
        root = Path(directory)
        with socket.socket() as sock:
            if port is not None:
                # Permit a stopped server's TIME_WAIT sockets, never an active listener.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port if port is not None else 0))
            port = sock.getsockname()[1]
        config = {
            "storage": {"workspace": str(root / "data"),
                        "agfs": {"backend": "local"}, "vectordb": {"backend": "local"}},
            "embedding": {"dense": {"provider": "local", "model": MODEL_NAME,
                                    "model_path": str(model), "dimension": 512}},
            "vlm": {},
            "server": {"host": "127.0.0.1", "port": port, "auth_mode": "dev"},
            "telemetry": {"enabled": False},
        }
        config_path = root / "ov.conf"
        config_path.write_text(json.dumps(config))
        sdk_config = root / "ovcli.conf"
        sdk_config.write_text("{}")
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "LANG": "C.UTF-8",
               "OPENVIKING_CONFIG_FILE": str(config_path),
               "LITELLM_LOCAL_MODEL_COST_MAP": "True", "HF_HUB_OFFLINE": "1",
               "PYTHONDONTWRITEBYTECODE": "1"}
        with (root / "server.log").open("w+") as log:
            process = subprocess.Popen(
                [str(executable), "--config", str(config_path)],
                cwd=root, env=env, stdout=log, stderr=log, start_new_session=True,
            )
            try:
                url = f"http://127.0.0.1:{port}"
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        log.seek(0)
                        raise RuntimeError("Isolated OpenViking exited: " + log.read()[-4000:])
                    try:
                        with urlopen(url + "/ready", timeout=1) as response:
                            if response.status == 200:
                                break
                    except OSError:
                        pass
                    time.sleep(0.25)
                else:
                    raise RuntimeError("Isolated OpenViking startup timed out")
                with urlopen(url + "/health", timeout=2) as response:
                    version = json.load(response).get("version", "unknown")
                print(f"Isolated OpenViking {version}; local model SHA-256 {MODEL_SHA256}", flush=True)
                yield {"KAIMA_TEST_OPENVIKING_URL": url,
                       "OPENVIKING_CLI_CONFIG_FILE": str(sdk_config),
                       "KAIMA_TEST_OPENVIKING_PID": str(process.pid)}
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
        print("Removed the isolated OpenViking test process and data.", flush=True)
