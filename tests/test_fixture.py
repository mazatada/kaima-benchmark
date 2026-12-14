"""Acceptance checks for the fixture and its external deterministic validator."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "correction"
EVALUATOR = FIXTURE / "evaluator" / "test_result.py"


def evaluate(tmp_path, source=None):
    env = os.environ.copy()
    for key in ("KAIMA_CANDIDATE_WORKSPACE", "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONPATH"):
        env.pop(key, None)
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONDONTWRITEBYTECODE="1")
    if source is not None:
        workspace = tmp_path / "candidate"
        workspace.mkdir()
        (workspace / "formatter.py").write_text(source, encoding="utf-8")
        env["KAIMA_CANDIDATE_WORKSPACE"] = str(workspace)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--confcutdir", str(EVALUATOR.parent), str(EVALUATOR)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
    )


@pytest.mark.parametrize(
    ("source", "expected_exit", "expected_summary"),
    [
        ("def format_tag(namespace, name):\n    return namespace + '/' + name\n", 0, "5 passed"),
        ("def format_tag(namespace, name):\n    return namespace + ':' + name\n", 1, "5 failed"),
        ("def format_tag(namespace, name):\n    return (namespace + '/' + name).lower()\n", 1, "2 failed, 3 passed"),
        ("def format_tag(namespace, name):\n    return 'alpha/beta'\n", 1, "4 failed, 1 passed"),
    ],
    ids=["correct", "superseded", "wrong_case", "hardcoded_answer"],
)
def test_validator_checks_behavior(tmp_path, source, expected_exit, expected_summary):
    result = evaluate(tmp_path, source)
    evidence = result.stdout + result.stderr
    assert result.returncode == expected_exit, evidence
    assert expected_summary in evidence, evidence


def test_unimplemented_workspace_does_not_pass(tmp_path):
    source = (FIXTURE / "workspace" / "formatter.py").read_text(encoding="utf-8")
    result = evaluate(tmp_path, source)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "NotImplementedError" in result.stdout


def test_missing_candidate_is_an_error(tmp_path):
    result = evaluate(tmp_path)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "KAIMA_CANDIDATE_WORKSPACE" in result.stdout + result.stderr


def test_history_is_semantic_input_not_an_event_envelope():
    history = FIXTURE / "history"
    manifest = json.loads((history / "history_manifest.json").read_text(encoding="utf-8"))
    assert set(manifest) == {"records", "relationships"}
    assert {record["id"] for record in manifest["records"]} == {"past", "correction"}
    for record in manifest["records"]:
        assert set(record) == {"id", "file"}
        assert (history / record["file"]).is_file()
    assert manifest["relationships"] == [
        {"type": "supersedes", "from": "correction", "to": "past"}
    ]
    assert not (history / "events.json").exists()


def test_agent_workspace_excludes_evaluator_and_history():
    assert {path.name for path in (FIXTURE / "workspace").iterdir()} == {
        "specification.md", "formatter.py"
    }
