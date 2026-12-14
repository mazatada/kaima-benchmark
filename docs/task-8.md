# Task 8 — Trusted External Validator

Task 7が固定したexact Artifact bytesを、凍結済みpytest evaluatorで評価します。返すものはValidator verdictです。`passed`はRun全体のTask Successを意味しません。runtime state、workspace policy、Run evidenceの総合判定はここでは行いません。

## APIと入力

```python
from pathlib import Path
from kaima.evaluation import PytestExternalValidator

evaluator = Path("/absolute/Kaima/fixtures/correction/evaluator/test_result.py")
result = PytestExternalValidator().evaluate(
    collection=collection,  # Task 7 WorkspaceCollectionResult
    evaluator_path=evaluator,
    trusted_files=(evaluator, evaluator.with_name("expected.json")),
    required_artifacts=("formatter.py",),
    timeout_seconds=30,
)
```

candidate sourceは `collection.collected_artifacts` だけです。runtime workspaceのpathを受け取らず、再読込やGit checkoutをしません。Task 7後に元workspaceが変更・削除されても、固定されたbytesを評価します。Codex、OpenViking、DB、CAS、Eventへの呼び出しはありません。

`required_artifacts`は非空のexact relative path集合で、重複指定は拒否します。必須Artifactが無い場合はpytest起動前に `failed / required_artifact_missing`。削除・未変更で未収集・unsafe type等の区別は行いません。同じpathのArtifact重複、digest/length不一致、8 MiB超過、不正mode、escapeするpathやmalformed configurationは `infra_error` です。

collectionが `policy_violation` でも、required Artifactが存在すれば評価できます。たとえばcorrect formatterとunexpected notesの組合せでは、workspace policy violationとValidator passedが両立します。元collectionを書き換えず、`input_collection_state`へ入力stateを残します。

## Candidate materializationと証拠の連結

0700の一時root内に、candidate・trusted evaluator・empty HOME・scratch directoryを別々に作ります。candidateにはCollectedArtifactだけをexact relative pathsへ書き出します。runtime workspace、`.git`、grading testsはcandidateへcopyしません。Evaluatorはruntime終了後に外側から呼び出す契約です。

absolute path、`.`/`..`、empty component、NUL、backslash、root `.git`、不正UTF-8を再検証します。directory fdを起点に `O_DIRECTORY | O_NOFOLLOW`、leafには `O_CREAT | O_EXCL | O_NOFOLLOW` を使い、fresh regular fileとして作成します。file/directoryのpath衝突も起動前に拒否します。

materialized fileはprivateな0600にします。元Artifactの実行権限やsetuid等は適用しません。CandidateEvidenceのmodeは**Task 7 Artifactのsource mode**です。Python sourceのbytesを評価し、source modeによる実行可否までは評価しません。

入力bytes、書出し直後、起動直前、評価終了後についてSHA-256とbyte lengthを検証します。終了後の再確認はtimeout・output overflow時にも行います。readはno-followで開き、前後のdevice/inode/mode/size/mtime_ns/ctime_nsも比較します。fileの削除やsymlinkへの置換もintegrity failureです。

正常に評価したcandidateについて、次が一致します。

```text
Task 7 CollectedArtifact.sha256
== SHA-256(CollectedArtifact.content)
== SHA-256(materialized file before evaluation)
== SHA-256(materialized file after evaluation)
== ValidationResult.candidate_evidence[].sha256
```

不一致はpytestのexit codeにかかわらず `infra_error`。input mismatchでは起動しません。収集されたraw contentはResult metadataへ複製しません。

## Trusted evaluator identity

`trusted_files`はcallerが選んだ信頼済みfileの明示集合です。v0ではevaluatorと同じdirectoryのfileに限定し、evaluator自身を必須とします。Phase 0では凍結済み `test_result.py` と `expected.json` の2件です。fileとそのancestorはsymlinkを許可せず、regular fileだけを読みます。FIFO等は読まず拒否します。

各fileのexact bytesをprivate trusted directoryへcopyし、sourceとcopyのhash/sizeを照合します。pytestにはこのcopyのpathを渡します。凍結sourceをpatchする処理はありません。起動直前・終了後にsourceとcopyの両方を再確認し、digestやidentity/statが変われば `infra_error` です。logical nameはsource directoryからの相対名で、temporary absolute pathはEvaluatorEvidenceへ含めません。

callerが指定したfileをtrustedとするAPIです。固定IDだけでgrading ruleを証明せず、必ずfile SHA-256/sizeも返します。

## Pytest processと環境

現在のKaima Python環境（`sys.executable`、pytest 9.1.1）を使います。argvは次のとおりで、各pathは独立した1要素です。

```text
[sys.executable, "-I", "-B", "-m", "pytest", "-q", "-s",
 "-p", "no:cacheprovider", "--noconftest",
 "-c", "<private root>/pytest.ini",
 "--rootdir", "<private root>/trusted",
 "<private root>/trusted/<evaluator filename>"]
```

`shell=False`、stdinはDEVNULL、cwdはprivate root、`start_new_session=True`。`-I`と`-B`でPython起動時のhost path/user-siteとbytecode書込みを抑えます。空のpytest config、`--noconftest`、plugin autoload無効によりambient configやconftestへ依存しません。`-s`でpytest自身のoutput captureを無効にし、candidateの出力を直ちに外側の上限管理へ流します。

environmentは継承せず、次だけを構成します。

```text
PATH=os.defpath
LANG=C.UTF-8
LC_ALL=C.UTF-8
PYTHONNOUSERSITE=1
PYTHONDONTWRITEBYTECODE=1
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
KAIMA_CANDIDATE_WORKSPACE=<absolute private candidate>
HOME=<temporary empty home>
TMPDIR=<temporary scratch>
```

OPENAI_API_KEY、CODEX_HOME、SSH_AUTH_SOCK、GitHub/cloud credentials、PYTHONPATH、PYTEST_ADDOPTS、PYTEST_PLUGINS等は継承しません。host HOMEも渡しません。

stdout/stderrを別pipeから同時にdrainし、**それぞれ1 MiB**までmemoryへ保持します。超過は `infra_error / stdout_limit_exceeded` または `stderr_limit_exceeded` として停止し、先頭1 MiBまでのdiagnosticsを返します。stdout内のPASS/FAIL文字列やpytest summaryは判定に使いません。

timeoutはsubprocess起動後のmonotonic deadlineです。到達すると `timeout`。停止時はprocess groupへSIGTERM、0.2秒のgrace後にSIGKILLを送り、parentをbounded waitで回収します。通常終了でも残存する同groupのchildを停止します。timeoutに加え、この停止猶予・後処理の時間がかかります。

## Resultとstate

全modelはfrozen dataclass、配列はpath順のtupleです。

```text
ValidationResult
  state: passed | failed | infra_error | timeout
  validator_id: correction-pytest-v1
  evaluator_evidence: (relative_path, sha256, byte_length)[]
  candidate_evidence: (relative_path, sha256, byte_length, source mode)[]
  exit_code: int | None
  stdout: bytes, repr=False
  stderr: bytes, repr=False
  duration_ms: int
  failure_reason: str | None
  input_collection_state: str | None
```

| 観測 | state / reason |
|---|---|
| pytest exit 0、integrity正常 | passed / None |
| pytest exit 1、integrity正常 | failed / candidate_failed |
| pytest exit 2/3/4/5等、signal終了 | infra_error / pytest_exit_code |
| required Artifact欠落 | failed / required_artifact_missing（未起動） |
| timeout | timeout / timeout |
| output上限超過・launch失敗・不正入力 | infra_error / 固定reason |
| candidate/evaluator変更 | infra_error / candidate_integrity_changed等。exit 0も上書き |

stdout/stderrはdiagnostic evidenceです。candidate由来の秘密や出力が含まれ得るため、通常repr・ログ・例外messageには出しません。DB/CAS/Eventへの永続化は行いません。早期拒否時は未取得のevidenceが空tuple、exit_codeがNoneになる場合があります。

## Cleanupと既知の制約

終了経路ではcandidate・trusted copy・temporary HOME/scratchをTemporaryDirectoryで削除します。cleanupはbest effortで、削除エラーは無視してverdictを維持します。この場合は一時生成物が残る可能性があります。

Linux/WSL v0です。これは汎用untrusted-code OS sandboxでもnetwork-isolated環境でもありません。同一userのfilesystemアクセス、network、CPU/memory/disk総量、別sessionへ逃げるprocess、candidateによるpytest自体の改変を完全に封じる仕組みはありません。前後hash/stat確認はatomic snapshotや評価中の全操作の証明ではなく、check後のraceや完全に復元された改変をすべて排除するとは主張しません。

信頼するgraderは指定されたdeterministic evaluatorとpytest process exit codeです。Evaluator PASSをTask Successへ昇格させません。Python/runtime identityの完全pinning、Run Manifest、永続化はTask 9以降。Task 9・A/B・LLM judgeは未実装です。

## 検証

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1 \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_evaluation.py

KAIMA_TEST_PG_RUNTIME="$PWD/.kaima/pg-runtime" .venv/bin/python scripts/test_projection.py
```

凍結Evaluatorをそのまま使い、correctはpassed、colon/lowercase/hardcoded/unimplemented/syntax errorはfailedを検証します。Task 7 capture後の元workspace削除、required欠落、duplicate/hash/size異常、path escape、materialize差替え、candidate自己変更、Evaluator source/copy/support file変更、environment除外、metacharacter path、exit-code mapping、timeout/child group、両pipe overflowを試験します。改変試験は一時copy/synthetic evaluatorだけで行い、凍結fixtureへ書きません。

ローカル実行結果はTask 8単独 **80 passed in 5.62s**。既存の隔離PostgreSQL/OpenViking runnerによる全回帰試験は **377 passed in 36.34s、skipなし**（Task 8の80件＋Task 1〜7の既存297件）でした。runnerの隔離process/data cleanupも完了しています。GitHub CIの結果ではありません。

Task 8のためのCodex呼び出しはありません。fixture、migration 001〜003、Codex Adapter、Workspace Collectorは無変更です。
