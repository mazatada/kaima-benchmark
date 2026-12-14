"""Real OS pipes/process groups with a fake executable; no real model calls."""

from dataclasses import FrozenInstanceError
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from kaima.codex_adapter import CodexCLIAdapter
from kaima.context_models import ContextBundle


FAKE = r'''
import hashlib, json, os, signal, subprocess, sys, time
from pathlib import Path
config = json.loads(Path(__file__).with_suffix('.json').read_text())
if sys.argv[1:] == ['--version']:
    if config.get('version_delay'):
        time.sleep(config['version_delay'])
    if config.get('replace_self'):
        with open(__file__, 'a') as stream:
            stream.write('\n# changed during version probe\n')
    sys.stdout.buffer.write(config.get('version', 'codex-cli fake-current\n').encode())
    raise SystemExit(config.get('version_exit', 0))
Path(config['exec_marker']).write_text('exec started')
mode = config.get('mode', 'normal')
if mode in ('hang', 'parent_exit', 'closed_child_pipes'):
    child_code = "import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    child_code += "open(" + repr(config['child_pid']) + ", 'w').write(str(os.getpid())); "
    if mode == 'closed_child_pipes':
        child_code += "os.close(0); os.close(1); os.close(2); "
    child_code += "time.sleep(120)"
    subprocess.Popen([sys.executable, '-c', child_code])
    while not Path(config['child_pid']).exists():
        time.sleep(.01)
    if mode == 'parent_exit':
        print(json.dumps({'type': 'turn.completed'}), flush=True)
        raise SystemExit(0)
    if mode == 'hang':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print(json.dumps({'type': 'turn.started'}), flush=True)
    time.sleep(120)
if mode == 'close_stdin':
    sys.stdin.close()
    print(json.dumps({'type': 'turn.completed'}), flush=True)
    time.sleep(.05)
    raise SystemExit(0)
if mode == 'flood':
    print(json.dumps({'type': 'optional.test.flood', 'text': 'a' * 200000}), flush=True)
    sys.stderr.write('d' * 200000)
    sys.stderr.flush()
body = sys.stdin.buffer.read()
if config.get('capture', True):
    print(json.dumps({'type': 'optional.test.transport', 'argv': sys.argv,
                     'context_hex': body.hex(), 'cwd': os.getcwd()}), flush=True)
if config.get('stderr'):
    sys.stderr.write(config['stderr'])
if config.get('invalid_utf8'):
    sys.stdout.buffer.write(b'\xff\n')
else:
    sys.stdout.write(config.get('stream',
        '{"type":"thread.started","thread_id":"public-thread-id"}\n'
        '{"type":"turn.started"}\n'
        '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
        '{"type":"turn.completed"}\n'))
raise SystemExit(config.get('exit', 0))
'''


@pytest.fixture
def runtime(tmp_path):
    workspace = tmp_path / 'workspace with spaces 日本語'
    workspace.mkdir()
    subprocess.run(['git', 'init', '-q', str(workspace)], check=True, capture_output=True)
    binary = tmp_path / 'fake codex'
    binary.write_text('#!' + sys.executable + '\n' + FAKE)
    binary.chmod(0o700)
    config = {'exec_marker': str(tmp_path / 'exec-started'), 'child_pid': str(tmp_path / 'child-pid')}
    def configure(**kwargs):
        config.update(kwargs)
        binary.with_suffix('.json').write_text(json.dumps(config))
    configure()
    return SimpleNamespace(workspace=workspace, binary=binary, configure=configure,
                           config=config, adapter=CodexCLIAdapter(executable=binary))


def run(runtime, **kwargs):
    return runtime.adapter.run(**(dict(task='短い確認', context='日本語 Context\n',
                                      workspace=runtime.workspace, timeout_seconds=5) | kwargs))


def captured(result):
    return next(json.loads(line) for line in result.stdout_jsonl.split(b'\n')
                if line and json.loads(line)['type'] == 'optional.test.transport')


@pytest.mark.parametrize('context', ['', 'a', '改行\n日本語\r\n"引用"\0本文', '日本語の長い本文\n' * 30000],
                         ids=['empty', 'small', 'utf8-control', 'long-multiline'])
def test_exact_task_and_context_transport(runtime, context):
    task = '-日本語\n"quotes" \'single\' ; touch SHOULD_NOT_EXIST ; echo "\n$(touch ALSO_NOT) `touch NOPE`'
    result = run(runtime, task=task, context=context)
    assert result.state == 'completed'
    observed = captured(result)
    assert observed['argv'] == [str(runtime.binary.resolve()), 'exec', '--json', '--ephemeral',
                                '--sandbox', 'workspace-write', '-C', str(runtime.workspace), '--', task]
    assert observed['cwd'] == str(runtime.workspace)
    assert bytes.fromhex(observed['context_hex']) == context.encode('utf-8')
    assert result.task_sha256 == hashlib.sha256(task.encode()).hexdigest()
    assert result.submitted_context_sha256 == hashlib.sha256(context.encode()).hexdigest()
    assert result.submitted_context_byte_length == len(context.encode())
    assert result.stdin_write_completed
    assert not any((runtime.workspace / name).exists() for name in ('SHOULD_NOT_EXIST', 'ALSO_NOT', 'NOPE'))
    assert result.observed_model is None and result.requested_model is None


def test_bundle_digest_is_exact_submitted_stdin_digest(runtime):
    rendered = '[KAIMA CONTEXT]\nsource_ref: correction.txt\n\nスラッシュ「/」。大文字小文字を保持。\n'
    digest = hashlib.sha256(rendered.encode()).hexdigest()
    bundle = ContextBundle('alpha', uuid4(), 1, 'q', uuid4(), '0' * 64, (), (),
                           'utf8_bytes', 4096, len(rendered.encode()), rendered, digest)
    result = run(runtime, context=bundle.rendered_text)
    assert result.state == 'completed'
    assert result.stdin_write_completed and result.submitted_context_sha256 == bundle.bundle_digest


def test_identity_hash_resolved_path_and_argv_launch_match(runtime, monkeypatch):
    link = runtime.binary.parent / 'codex-link'
    link.symlink_to(runtime.binary)
    runtime.adapter = CodexCLIAdapter(executable=link)
    popen = subprocess.Popen
    calls = []
    def record(argv, **kwargs):
        calls.append((argv, kwargs))
        return popen(argv, **kwargs)
    monkeypatch.setattr('kaima.codex_adapter.subprocess.Popen', record)
    result = run(runtime, model='caller-model')
    assert result.state == 'completed'
    identity = result.runtime_identity
    assert identity.executable_path == str(link)
    assert identity.resolved_path == str(runtime.binary.resolve())
    assert identity.executable_sha256 == hashlib.sha256(runtime.binary.read_bytes()).hexdigest()
    assert identity.version_text == 'codex-cli fake-current'
    assert calls[-2][0] == [identity.resolved_path, '--version']
    assert calls[-1][0][0] == identity.resolved_path
    assert calls[-1][0][-4:] == ['--model', 'caller-model', '--', '短い確認']
    assert all(options['shell'] is False and options['start_new_session'] is True for _, options in calls)
    assert all('env' not in options for _, options in calls)  # inherit without copying into receipts
    assert result.requested_model == 'caller-model' and result.observed_model is None
    with pytest.raises(FrozenInstanceError):
        identity.version_text = 'pinned'
    with pytest.raises(FrozenInstanceError):
        result.state = 'task_success'


def test_default_executable_uses_path_lookup(runtime, monkeypatch):
    monkeypatch.setenv('PATH', str(runtime.binary.parent) + os.pathsep + os.environ['PATH'])
    link = runtime.binary.parent / 'codex'
    link.symlink_to(runtime.binary)
    runtime.adapter = CodexCLIAdapter()
    result = run(runtime)
    assert result.runtime_identity.executable_path == str(link)
    assert result.runtime_identity.resolved_path == str(runtime.binary)


def test_completion_and_last_message_and_stderr_are_distinct(runtime):
    runtime.configure(stream='\n'.join(json.dumps(value, ensure_ascii=False) for value in [
        {'type': 'thread.started', 'thread_id': 'public-id'},
        {'type': 'turn.started'},
        {'type': 'future.optional', 'anything': True},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'first'}},
        {'type': 'item.completed', 'item': {'type': 'command_execution'}},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '最後\u2028の返答'}},
        {'type': 'turn.completed'},
    ]), stderr='diagnostics only\n{"type":"turn.failed"}\n')
    result = run(runtime)
    assert result.state == 'completed' and result.exit_code == 0
    assert result.thread_id == 'public-id' and result.terminal_event == 'turn.completed'
    assert result.final_agent_message == '最後\u2028の返答'
    assert result.stderr_text == 'diagnostics only\n{"type":"turn.failed"}\n'
    assert b'future.optional' in result.stdout_jsonl and b'diagnostics only' not in result.stdout_jsonl
    assert '最後' not in repr(result) and 'diagnostics only' not in repr(result)


@pytest.mark.parametrize('stream,code,state,terminal', [
    ('{"type":"turn.completed"}\n', 0, 'completed', 'turn.completed'),
    ('{"type":"turn.failed","error":{"message":"failure"}}\n', 0, 'runtime_failed', 'turn.failed'),
    ('{"type":"turn.failed"}\n{"type":"turn.completed"}\n', 0, 'runtime_failed', 'turn.failed'),
    ('{"type":"turn.completed"}\n', 4, 'runtime_failed', 'turn.completed'),
    ('{"type":"thread.started"}\n{"type":"turn.started"}\n'
     '{"type":"item.completed","item":{"type":"agent_message","text":"looks done"}}\n',
     0, 'protocol_error', None),
    ('{"type":"turn.completed"}\n{"type":"turn.started"}\n', 0, 'protocol_error', None),
    ('{"type":"error","message":"fatal"}\n', 0, 'runtime_failed', 'error'),
    ('{"type":"error","message":"retrying"}\n{"type":"turn.completed"}\n', 0, 'completed', 'turn.completed'),
    ('', 0, 'protocol_error', None),
    ('{"type":"future.optional"}\n', 0, 'protocol_error', None),
])
def test_runtime_states_do_not_claim_task_success(runtime, stream, code, state, terminal):
    runtime.configure(stream=stream, exit=code)
    result = run(runtime)
    assert result.state == state and result.exit_code == code and result.terminal_event == terminal
    if stream == '{"type":"turn.completed"}\n':
        assert result.final_agent_message is None and result.thread_id is None


@pytest.mark.parametrize('bad', ['not JSON', '{"type":', '[]', 'null', '{}', '{"type":4}',
                               '{"type":"x","type":"turn.completed"}',
                               '{"type":"optional","value":NaN}',
                               '{"type":"item.completed","item":[]}',
                               '{"type":"item.completed","item":{"type":"agent_message","text":3}}'])
def test_malformed_or_partial_jsonl_is_protocol_failure(runtime, bad):
    runtime.configure(stream='{"type":"turn.completed"}\n' + bad)
    result = run(runtime)
    assert result.state == 'protocol_error' and result.exit_code == 0


def test_invalid_utf8_stdout_is_protocol_failure(runtime):
    runtime.configure(invalid_utf8=True)
    result = run(runtime)
    assert result.state == 'protocol_error' and b'\xff' in result.stdout_jsonl


def test_stderr_completion_does_not_count(runtime):
    runtime.configure(stream='', stderr='{"type":"turn.completed"}\n')
    assert run(runtime).state == 'protocol_error'


def test_concurrent_large_stdin_stdout_stderr_does_not_deadlock(runtime):
    runtime.configure(mode='flood')
    result = run(runtime, context='日本語\n' * 100000)
    assert result.state == 'completed' and result.stdin_write_completed
    assert len(result.stderr_text) == 200000
    assert bytes.fromhex(captured(result)['context_hex']) == ('日本語\n' * 100000).encode()


def test_early_stdin_close_never_reports_complete_submission(runtime):
    runtime.configure(mode='close_stdin')
    context = '0123456789' * 100000
    result = run(runtime, context=context)
    assert result.state == 'protocol_error' and result.terminal_event == 'turn.completed'
    assert not result.stdin_write_completed
    assert result.submitted_context_byte_length < len(context)
    assert result.submitted_context_sha256 == hashlib.sha256(context.encode()[:result.submitted_context_byte_length]).hexdigest()


@pytest.mark.parametrize('config', [{'version_exit': 2}, {'version': ''}, {'replace_self': True}])
def test_version_failure_or_update_during_probe_prevents_exec(runtime, config):
    runtime.configure(**config)
    result = run(runtime)
    assert result.state == 'launch_error' and result.runtime_identity is None
    assert not result.stdin_write_completed and result.submitted_context_byte_length == 0
    assert not Path(runtime.config['exec_marker']).exists()


def test_missing_executable_is_launch_error(runtime):
    runtime.adapter = CodexCLIAdapter(executable=runtime.binary.parent / 'absent')
    assert run(runtime).state == 'launch_error'


def test_spawn_failure_after_successful_identity_is_launch_error(runtime, monkeypatch):
    popen = subprocess.Popen
    def fail_exec(argv, **kwargs):
        if argv[1:2] == ['exec']:
            raise OSError('private diagnostic not copied')
        return popen(argv, **kwargs)
    monkeypatch.setattr('kaima.codex_adapter.subprocess.Popen', fail_exec)
    result = run(runtime)
    assert result.state == 'launch_error' and result.runtime_identity is not None
    assert not result.stdin_write_completed and result.stdout_jsonl == b''
    assert 'private diagnostic' not in repr(result)


def child_running(pid):
    # Linux zombies have already terminated; the host init owns their reaping.
    try:
        return Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        return False


@pytest.mark.parametrize('mode', ['hang', 'parent_exit', 'closed_child_pipes'])
@pytest.mark.parametrize('cancel', [False, True])
def test_timeout_or_cancel_terminates_process_group(runtime, mode, cancel):
    runtime.configure(mode=mode)
    event = threading.Event()
    pidfile = Path(runtime.config['child_pid'])
    def cancel_when_child_exists():
        deadline = time.monotonic() + 3
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        event.set()
    thread = threading.Thread(target=cancel_when_child_exists) if cancel else None
    if thread:
        thread.start()
    pid = None
    try:
        result = run(runtime, timeout_seconds=2 if cancel else .8, cancel_event=event)
        assert result.state == ('cancelled' if cancel else 'timeout')
        assert result.duration_ms < 3500
        assert pidfile.exists()
        pid = int(pidfile.read_text())
        until = time.monotonic() + 1
        while child_running(pid) and time.monotonic() < until:
            time.sleep(.01)
        assert not child_running(pid)
    finally:
        if thread:
            thread.join(timeout=4)
        if pid is not None and child_running(pid):
            os.kill(pid, signal.SIGKILL)


def test_cancelled_before_launch_does_not_execute(runtime, monkeypatch):
    event = threading.Event()
    event.set()
    spawn = Mock(side_effect=AssertionError('must not launch'))
    monkeypatch.setattr('kaima.codex_adapter.subprocess.Popen', spawn)
    result = run(runtime, cancel_event=event)
    assert result.state == 'cancelled' and result.runtime_identity is None
    spawn.assert_not_called()


def test_timeout_during_version_is_not_a_completed_run(runtime):
    runtime.configure(version_delay=2)
    result = run(runtime, timeout_seconds=.3)
    assert result.state == 'timeout' and not result.stdin_write_completed
    assert not Path(runtime.config['exec_marker']).exists()


@pytest.mark.parametrize('interruption', ['cancel', 'deadline'])
def test_interruption_at_final_pipe_eof_is_not_completed(runtime, monkeypatch, interruption):
    event = threading.Event()
    popen, read, monotonic = subprocess.Popen, os.read, time.monotonic
    exec_pipes, ended = set(), set()
    advance = [0]
    def remember_pipes(argv, **kwargs):
        process = popen(argv, **kwargs)
        if argv[1:2] == ['exec']:
            exec_pipes.update((process.stdout.fileno(), process.stderr.fileno()))
        return process
    def interrupted_eof(fd, size):
        value = read(fd, size)
        if fd in exec_pipes and not value:
            ended.add(fd)
            if ended == exec_pipes:
                if interruption == 'cancel':
                    event.set()
                else:
                    advance[0] = 10
        return value
    monkeypatch.setattr('kaima.codex_adapter.subprocess.Popen', remember_pipes)
    monkeypatch.setattr('kaima.codex_adapter.os.read', interrupted_eof)
    monkeypatch.setattr('kaima.codex_adapter.time.monotonic', lambda: monotonic() + advance[0])
    result = run(runtime, cancel_event=event)
    assert result.state == ('cancelled' if interruption == 'cancel' else 'timeout')
    assert result.terminal_event == 'turn.completed'


@pytest.mark.parametrize('override', [
    {'task': ''}, {'task': '  '}, {'task': '-'}, {'task': 'NUL\0value'}, {'task': '\ud800'},
    {'context': '\ud800'}, {'model': ''}, {'model': '--bad'}, {'model': 'bad\0model'},
    {'timeout_seconds': 0}, {'timeout_seconds': -1}, {'timeout_seconds': True},
    {'timeout_seconds': float('inf')}, {'timeout_seconds': float('nan')},
])
def test_invalid_request_never_launches(runtime, override, monkeypatch):
    spawn = Mock(side_effect=AssertionError('must not launch'))
    monkeypatch.setattr('kaima.codex_adapter.subprocess.Popen', spawn)
    with pytest.raises(ValueError):
        run(runtime, **override)
    spawn.assert_not_called()


@pytest.mark.parametrize('kind', ['relative', 'missing', 'file', 'symlink', 'not_git', 'bare'])
def test_workspace_validation(runtime, kind):
    path = runtime.binary.parent / 'invalid-workspace'
    if kind == 'relative':
        path = Path('relative')
    elif kind == 'file':
        path.write_text('file')
    elif kind == 'symlink':
        path.symlink_to(runtime.workspace, target_is_directory=True)
    elif kind == 'not_git':
        path.mkdir()
    elif kind == 'bare':
        subprocess.run(['git', 'init', '--bare', '-q', str(path)], check=True, capture_output=True)
    with pytest.raises(ValueError):
        run(runtime, workspace=path)
    assert not Path(runtime.config['exec_marker']).exists()
