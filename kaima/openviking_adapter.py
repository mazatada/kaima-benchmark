"""Public OpenViking HTTP/SDK operations only; no Kaima policy or database access."""

import hashlib
from importlib.metadata import version
import json
import math
import time
from urllib.parse import urlsplit
from urllib.request import urlopen

from openviking_sdk import SyncHTTPClient

from .context_models import ProviderHit


class ProviderError(Exception):
    """Sanitized failure: provider payloads and credentials are never persisted."""


class OpenVikingProjectionAdapter:
    provider = "openviking"

    def __init__(self, *, url, embedding_identity, api_key=None, timeout=60, poll_interval=0.25):
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("Expected an HTTP(S) server URL without credentials or query")
        if not isinstance(embedding_identity, str) or not embedding_identity:
            raise ValueError("An explicit, non-secret embedding model identity is required")
        if timeout <= 0 or poll_interval <= 0:
            raise ValueError("Timeout and poll interval must be positive")
        self.url = url.rstrip("/")
        self.embedding_identity = embedding_identity
        self.sdk_version = version("openviking-sdk")
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.client = SyncHTTPClient(url=self.url, api_key=api_key, timeout=min(timeout, 10))
        self._initialized = False

    def server_version(self):
        # /health is public. SDK health() returns only bool, not the version.
        try:
            with urlopen(self.url + "/health", timeout=min(self.timeout, 5)) as response:
                value = json.load(response).get("version")
            return value if isinstance(value, str) and value.strip() else "unknown"
        except (OSError, ValueError, AttributeError):
            return "unknown"

    def recipe(self, server_version):
        return {
            "provider": self.provider, "server_version": server_version,
            "sdk_version": self.sdk_version, "processing_mode": "vectors_only",
            "parse_mode": "no_split", "materialization": "utf8-text-v1",
            "namespace": "kaima-scope-generation-artifact-v1",
            "endpoint_digest": hashlib.sha256(self.url.encode()).hexdigest(),
            "embedding_identity": self.embedding_identity,
        }

    def _call(self, operation, *args, **kwargs):
        try:
            if not self._initialized:
                self.client.initialize()
                self._initialized = True
            return getattr(self.client, operation)(*args, **kwargs)
        except Exception:
            raise ProviderError("OpenViking operation failed") from None

    def submit(self, path, uri):
        result = self._call(
            "add_resource", str(path), to=uri, wait=False,
            options={"processing_mode": "vectors_only", "args": {"parse_mode": "no_split"}},
        )
        if (not isinstance(result, dict) or result.get("status") != "success"
                or result.get("root_uri") != uri or not isinstance(result.get("task_id"), str)
                or not result["task_id"]):
            raise ProviderError("Invalid OpenViking submission response")
        return result["task_id"]

    def task(self, task_id):
        result = self._call("get_task", task_id)
        if not isinstance(result, dict) or result.get("task_id") != task_id:
            raise ProviderError("OpenViking task is missing or mismatched")
        return result

    def confirm(self, uri):
        result = self._call("stat", uri)
        if not isinstance(result, dict) or result.get("uri") != uri:
            raise ProviderError("OpenViking resource is missing or mismatched")

    def find_scoped(self, *, query, target_uri):
        result = self._call(
            "find", query=query, target_uri=target_uri, limit=10,
            options={"context_type": "resource", "level": "2"},
        )
        if not isinstance(result, dict) or not isinstance(result.get("resources"), list):
            raise ProviderError("Invalid OpenViking retrieval response")
        hits = []
        for rank, item in enumerate(result["resources"], 1):
            if (not isinstance(item, dict) or not isinstance(item.get("uri"), str)
                    or not item["uri"] or type(item.get("level")) is not int
                    or item["level"] != 2):
                raise ProviderError("Invalid OpenViking retrieval hit")
            score = item.get("score")
            try:
                valid_score = score is None or (type(score) in (int, float) and math.isfinite(score))
            except OverflowError:
                valid_score = False
            if not valid_score:
                raise ProviderError("Invalid OpenViking retrieval score")
            hits.append(ProviderHit(item["uri"], rank, score, item["level"]))
        return tuple(hits)

    def wait(self, task_id, uri, on_status):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            task = self.task(task_id)
            if time.monotonic() >= deadline:
                raise ProviderError("OpenViking projection timed out")
            state = task.get("status")
            if state == "completed":
                result = task.get("result") or {}
                queues = result.get("queue_status") or {}
                if (task.get("error") or result.get("status") != "success"
                        or result.get("root_uri") != uri or result.get("errors")
                        or any(q.get("error_count", 0) or q.get("errors") for q in queues.values())):
                    raise ProviderError("OpenViking completed without a successful result")
                self.confirm(uri)
                return
            if state not in {"pending", "running"}:
                raise ProviderError("OpenViking task failed or has an unsupported state")
            on_status("submitted" if state == "pending" else "processing")
            time.sleep(min(self.poll_interval, max(0, deadline - time.monotonic())))
        raise ProviderError("OpenViking projection timed out")

    def close(self):
        if self._initialized:
            self.client.close()
            self._initialized = False
