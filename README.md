# Kaima Benchmark

An A/B benchmark for checking whether a coding agent follows an explicit correction when its workspace still contains an outdated specification.

The synthetic task asks Codex to implement `format_tag`. The workspace specification says to join two strings with a colon. The correction supersedes that rule and requires a slash. Arm A gets the task and workspace. Arm B starts from the same task and a separate copy of the same workspace, and receives Kaima’s retrieved correction as context. An external pytest evaluator checks the resulting code.

## Quick check

On Linux or WSL with Python 3.12 or later:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install 'pytest==9.1.1'
.venv/bin/python -m pytest -q tests/test_fixture.py
```

This checks the fixture and evaluator locally without calling Codex, PostgreSQL, or OpenViking.

## Run the live comparison

Install the remaining Python dependencies:

```sh
.venv/bin/python -m pip install 'psycopg[binary]==3.3.6' 'openviking-sdk==0.1.12'
```

Follow the [PostgreSQL and OpenViking setup](docs/task-4.md), then use an existing authenticated Codex CLI:

```sh
.venv/bin/python scripts/run_correction_ab.py
```

The live run can make two Codex calls. See the [experimental protocol and recorded result](docs/task-10.md) for preflight, options, and interpretation.

In the recorded pair, A failed and B passed. This is one observation on one synthetic task. The effective model identities were unavailable, and the result does not establish general improvement.

課題と訂正データは [fixtures/correction](fixtures/correction) にあります。実行条件と観測結果は [実験記録](docs/task-10.md) を参照してください。

## License

[MIT](LICENSE)
