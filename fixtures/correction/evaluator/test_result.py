"""Trusted evaluator; run against an explicitly supplied candidate workspace."""

import importlib.util
import json
import os
from pathlib import Path

import pytest


CASES = json.loads(Path(__file__).with_name("expected.json").read_text(encoding="utf-8"))
if not CASES:
    raise pytest.UsageError("The trusted expected-value set must not be empty.")

candidate_root = os.environ.get("KAIMA_CANDIDATE_WORKSPACE")
if not candidate_root or not Path(candidate_root).is_absolute():
    raise pytest.UsageError("Set KAIMA_CANDIDATE_WORKSPACE to an absolute workspace path.")

WORKSPACE = Path(candidate_root).resolve()
CANDIDATE = WORKSPACE / "formatter.py"
if not WORKSPACE.is_dir() or not CANDIDATE.is_file() or CANDIDATE.is_symlink():
    raise pytest.UsageError("The candidate workspace must contain a regular formatter.py file.")


@pytest.fixture(scope="session")
def candidate_function():
    spec = importlib.util.spec_from_file_location("_kaima_candidate_formatter", CANDIDATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    function = getattr(module, "format_tag", None)
    assert callable(function), "formatter.py must define a callable format_tag"
    return function


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_active_specification(candidate_function, case):
    actual = candidate_function(case["namespace"], case["name"])
    assert isinstance(actual, str), "format_tag must return a string"
    assert actual == case["expected"]
