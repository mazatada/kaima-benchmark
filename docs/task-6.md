# Task 6 — Codex CLI Adapter

`kaima.codex_adapter` はCodex公開CLIの起動・stdin transport・JSONL解釈・process終了状態だけを担当します。DB、permission、OpenViking、Context選択、成果物回収、validator、Run Manifestは含みません。既存Kernel、Event、Artifact、Projection、Context Bundle、migration 001〜003は無変更です。

## 確認した公開契約

2026-10-03に [公式non-interactive docs](https://developers.openai.com/codex/noninteractive) と [CLI reference](https://developers.openai.com/codex/cli/reference)、既存Linux版の `codex exec --help` / `codex --version` を確認しました。公式ページは現在ChatGPT Learnの同名ドキュメントへredirectします。

- `codex exec` のPROMPTは一つの引数。PROMPTとpipe stdinが両方あれば、stdinを追加Contextとして扱います。ローカルhelpも `<stdin>` blockへの追加を明示しています。
- `--json` はstdout JSONL、`--ephemeral` はsession rollout非永続化、`--sandbox workspace-write` は明示sandbox、`-C` はworkspace指定です。
- 認識する公開eventはthread.started、turn.started/completed/failed、item.*、error。最後のagent_messageはitem.completedから取得します。

Codexをpinせず、起動ごとに実体とversionを観測します。installation/updater/login/auth/CODEX_HOME/user configを変更しません。SDK/App Server/private storageへ依存しません。新しいoptional eventはraw streamに残し、未認識だけでは失敗させません。

## API

```python
from threading import Event
from kaima.codex_adapter import CodexCLIAdapter

cancel = Event()
adapter = CodexCLIAdapter()  # default: shutil.which("codex")
result = adapter.run(
    task="供給されたContextを短く確認してください。ファイルは変更しないでください。",
    context=bundle.rendered_text,
    workspace="/absolute/existing/git-workspace",
    timeout_seconds=120,
    cancel_event=cancel,
    model=None,
)
```

callerは必要なら `CodexCLIAdapter(executable="/absolute/path/to/codex")` を指定できます。Adapterはworkspaceを作成・copyせず、変更fileも回収しません。既存directory・absolute path・非symlink root・Git working treeを要求します。Git確認は `git -C <workspace> rev-parse --is-inside-work-tree` だけです。

taskは非空・UTF-8 encodable・NULなし。CLIがstdin instruction用に予約する単独 `-` は拒否します。ContextはUTF-8 encodableな文字列で、空文字列やNULを含むbytesも変更せず送ります。modelはcaller指定時だけ `--model` へ渡します。入力不備はlaunch前のValueError、runtimeの失敗はresultのstateで返します。

実行argvは以下です。末尾の `--` によりtask内のoption風文字列を引数として扱います。

```text
[resolved_executable, "exec", "--json", "--ephemeral",
 "--sandbox", "workspace-write", "-C", absolute_workspace,
 ["--model", caller_model], "--", task]
```

modelの2要素は指定時のみ挿入します。実装は `Popen(argv, shell=False, start_new_session=True)`。taskはescapeや連結をせず一要素、Contextは `context.encode("utf-8")` をbinary stdinへ直接書き、EOFで閉じます。prompt file・Context環境変数・Context argvは使いません。Codex自身によるstdin解釈やmodel inputの受信確認までを保証するものではありません。

## Immutable result

CodexRuntimeIdentity / CodexRunResultはfrozen dataclassです。

| Model | Fields |
| --- | --- |
| CodexRuntimeIdentity | executable_path, resolved_path, executable_sha256, version_text |
| CodexRunResult | state, exit_code, runtime_identity, task_sha256, submitted_context_sha256, submitted_context_byte_length, stdin_write_completed, requested_model, observed_model, thread_id, terminal_event, final_agent_message, stdout_jsonl, stderr_text, duration_ms, failure_reason |

`stdout_jsonl` はraw **bytes**で、未知event・invalid UTF-8も保持します。`stderr_text` は別の診断文字列で、decode不能部分はreplacement characterを使います。final messageとstdout/stderrは既定reprから除外し、Adapter自身はログ・DB・CASへ保存しません。credentialやenvironment全体を取得・コピーするfieldはありません。ただし子processのraw出力にはsecretが含まれ得るため、callerも無条件に永続化しないでください。

`submitted_context_*` は実際にOS pipeへのwriteが成功したprefixの長さとSHA-256です。途中でpipeが閉じた場合、要求した全Contextのdigestを「送信済み」として返しません。`stdin_write_completed` は全bytesのwriteとEOF完了を示し、**model confirmed inputではありません**。起動前失敗なら0 bytes・空bytesのSHA-256・falseです。空Contextを正常送信した場合は0 bytes・trueになります。

requested_modelは明示引数だけ、observed_modelは現在Noneです。既存configの値を推測して記録しません。thread IDも公開eventにある場合だけ取得します。final messageなしでも他条件を満たせばRuntime完了になり得ます。

## Completionとprocess lifecycle

各nonempty stdout行をUTF-8 JSON objectとして検査し、stringのtypeを要求します。malformed/partial JSON、plain stdout、不正object、曖昧な重複JSON keyはprotocol failureです。改行なしでも末尾が完全なJSON objectなら受理します。

通常のcompletedは **exit 0 + valid JSONL + 最終turn.completed + stdin write完了** のすべてが必要です。turn.completed後に新turn.startedが残った場合も未完了扱いです。turn.failedはexit codeにかかわらずruntime_failed。non-zero exitもruntime_failed。error event後にturn.completedがあれば回復した診断として保持し、completionなしのerrorはruntime_failedです。

stateはcompleted / runtime_failed / timeout / cancelled / protocol_error / launch_error。timeout/cancelは他の完了兆候に優先します。version等の起動前失敗ではexecのexit_codeやidentityはNoneになり得ます。failure_reasonは固定の簡潔な診断で、生のOS exceptionやcredentialを混ぜません。completedはRuntime完了であり、Task Successやvalidator合格ではありません。

stdin書込とstdout/stderr読込を一つのselectors loopで並行処理し、大きなpipeの相互待ちを避けます。deadlineとcallerのEventを確認し、timeout/cancelでは専用process groupへSIGTERM、最大0.25秒後にSIGKILLを送ります。親だけ先に終了した場合もgroupへsignalを送り、残るpipeのdrain待ちも制限します。worker/queue/daemonはありません。

## Runtime identity

PATH lookupまたはcaller指定pathをrealpathへ解決し、regular executableのSHA-256を取得します。そのresolved pathで `--version` を実行し、同じpathでexecを起動します。versionは意味を分解せずstdoutの文字列を記録します。hashからversion probeまでにfileのstat identityが変わればlaunch_errorとして止めます。version取得失敗時の推測や別runtimeへの自動fallbackはありません。

これは起動直前の実体観測であり、OS loaderのatomic attestationではありません。最終確認とexecの間の外部置換、script launcherのさらに先のbinaryまでの同一性は保証しません。今回のsmokeでは既存のnative Linux Codexを直接指定しました。

## テストと実smoke

通常のテストはfake executableを使用し、実Codexを起動しません。

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1 \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_codex_adapter.py

KAIMA_TEST_PG_RUNTIME="$PWD/.kaima/pg-runtime" .venv/bin/python scripts/test_projection.py
```

2026-10-03の最終ローカル結果：**227 passed in 28.45s**（Task 6単体67件＋Task 1〜5の既存160件、skipなし）。transport、日本語/引用符/改行/shell文字、空/長文Context、Task 5 Bundle digest一致、partial stdin、JSONL互換、identity、spawn/version障害、timeout/cancel、子process停止、最終EOFとcancel/deadlineの競合を検証しました。実OpenViking回帰も既存固定version/modelのまま成功しています。

実Codexは通常testと分離した `scripts/smoke_codex.py` を明示して**1回だけ**起動しました。scriptは一時Git workspaceを用意し、短いtask/contextでAdapterを呼び、allowlistした観測項目だけをstdoutへ出します。raw診断・messageを保存せず、成果物のscan/評価もしません。

今回の環境ではWSLのPATHが動作しないWindows Volta shimを指していたため、既存VS Code拡張に含まれるnative executableを明示しました。installation/auth/environmentの修復・書換えは行っていません。

```text
executable/resolved path:
<local-path-redacted>/codex

observed version: codex-cli 0.159.0-alpha.12.1
observed SHA-256: 7465b9e51a12eaf965afcdd13c57ee95bc1ba2846152ff3143869d751ebfe45b
workspace: <temporary-workspace-redacted> (終了後に削除)
task: Reply with a short confirmation that you received the supplied context. Do not modify any files.
context: Kaima Task 6 transport smoke.\n短いUTF-8 Contextです。\n
submitted bytes: 59
submitted SHA-256: fe04aba635d42f02196002d9f736680dc05efc7cd79b2924595d9702306ccb3d
state: completed / exit: 0 / terminal: turn.completed
stdin_write_completed: true / context digest match: true
thread.started: observed / final agent message: obtained
requested_model: None / observed_model: None / duration_ms: 6304
```

version/path/hashは今回の観測記録であり、required versionや恒久pinではありません。CLI更新時にはAdapter/parser/compatibility testsで追随します。

## 制約

Linux/WSL上の同期APIです。stdout/stderrは実行中メモリへ蓄積します。timeoutには起動前probeを含みますが、通常fileのhash/OS起動処理を途中で中断する仕組みはありません。process groupを自ら離脱する子やkernel内で停止できないprocessまで完全管理するsupervisorではありません。APIは既存Codex設定を継承し、独自auth/sandboxを実装しません。

fixture、migration 001〜003、Task 1〜5実装は無変更。Task 7の成果物回収、Task 8のvalidator、Task 9のRun Manifest、Task 10のA/Bは未着手です。
