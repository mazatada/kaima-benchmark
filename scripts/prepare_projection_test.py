"""Explicit, one-time preparation of repository-local provider test dependencies."""

import hashlib
import subprocess
from urllib.request import urlretrieve
import venv

from isolated_openviking import ROOT, MODEL_NAME, MODEL_SHA256


directory = ROOT / ".kaima"
environment = directory / "openviking-venv"
if not (environment / "bin/python").exists():
    venv.EnvBuilder(with_pip=True).create(environment)
subprocess.run(
    [str(environment / "bin/python"), "-m", "pip", "install",
     "openviking[local-embed]==0.4.22", "llama-cpp-python==0.3.36"], check=True,
)
models = directory / "models"
models.mkdir(exist_ok=True)
model = models / f"{MODEL_NAME}.gguf"
if not model.exists():
    temporary = model.with_suffix(".part")
    try:
        urlretrieve(
            "https://huggingface.co/CompendiumLabs/bge-small-zh-v1.5-gguf/resolve/"
            "5bf683e6a1bd454bbb60ba051088c50731d63fcb/bge-small-zh-v1.5-f16.gguf",
            temporary,
        )
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != MODEL_SHA256:
            raise RuntimeError("Embedding model checksum mismatch")
        temporary.rename(model)
    finally:
        temporary.unlink(missing_ok=True)
if hashlib.sha256(model.read_bytes()).hexdigest() != MODEL_SHA256:
    raise RuntimeError("Embedding model checksum mismatch")
print("Isolated server dependencies and local embedding model are ready.")
