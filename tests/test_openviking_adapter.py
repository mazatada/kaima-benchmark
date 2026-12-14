"""Public SDK response/state handling without a provider process."""

from io import BytesIO
import time
from unittest.mock import Mock

import pytest

from kaima.openviking_adapter import OpenVikingProjectionAdapter, ProviderError


@pytest.fixture
def adapter(monkeypatch):
    client = Mock()
    monkeypatch.setattr("kaima.openviking_adapter.SyncHTTPClient", Mock(return_value=client))
    return OpenVikingProjectionAdapter(url="http://127.0.0.1:1933", embedding_identity="test-model",
                                      timeout=.01, poll_interval=.001)


def test_unknown_server_version_does_not_use_sdk_version(adapter, monkeypatch):
    monkeypatch.setattr("kaima.openviking_adapter.urlopen", lambda *a, **k: BytesIO(b'{"status":"ok"}'))
    assert adapter.server_version() == "unknown"
    assert adapter.recipe("unknown")["server_version"] == "unknown"
    assert adapter.sdk_version == "0.1.12"


def test_public_submission_and_completion_contract(adapter, tmp_path):
    uri = "viking://resources/kaima/alpha/g1/artifact"
    adapter.client.add_resource.return_value = {"status": "success", "task_id": "task", "root_uri": uri}
    task = adapter.submit(tmp_path / "source.txt", uri)
    adapter.client.add_resource.assert_called_once_with(
        str(tmp_path / "source.txt"), to=uri, wait=False,
        options={"processing_mode": "vectors_only", "args": {"parse_mode": "no_split"}},
    )
    adapter.client.get_task.side_effect = [
        {"task_id": task, "status": "pending"}, {"task_id": task, "status": "running"},
        {"task_id": task, "status": "completed", "result": {"status": "success", "root_uri": uri}},
    ]
    adapter.client.stat.return_value = {"uri": uri}
    progress = []
    adapter.wait(task, uri, progress.append)
    assert progress == ["submitted", "processing"]


@pytest.mark.parametrize("state", ["pending", "running", "failed", "cancelled", "unknown"])
def test_non_completed_tasks_never_succeed(adapter, state):
    adapter.client.get_task.return_value = {"task_id": "task", "status": state}
    with pytest.raises(ProviderError):
        adapter.wait("task", "viking://resources/kaima/alpha/g1/artifact", lambda _: None)
    adapter.client.stat.assert_not_called()


def test_completed_task_with_wrong_namespace_is_rejected(adapter):
    adapter.client.get_task.return_value = {
        "task_id": "task", "status": "completed",
        "result": {"status": "success", "root_uri": "viking://resources/kaima/beta"},
    }
    with pytest.raises(ProviderError):
        adapter.wait("task", "viking://resources/kaima/alpha", lambda _: None)


def test_completed_response_after_deadline_is_still_a_timeout(adapter):
    uri = "viking://resources/kaima/alpha/g1/artifact"

    def delayed_response(task_id):
        time.sleep(adapter.timeout * 2)
        return {"task_id": task_id, "status": "completed",
                "result": {"status": "success", "root_uri": uri}}

    adapter.client.get_task.side_effect = delayed_response
    with pytest.raises(ProviderError, match="timed out"):
        adapter.wait("task", uri, lambda _: None)
    adapter.client.stat.assert_not_called()
