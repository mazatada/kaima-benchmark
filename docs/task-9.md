# Task 9 — Run Manifest

RunRecorderは、既に観測済みのTask 5〜8 ResultをEvent＋Artifact SoTへ固定するApplication layerです。新しいRun tableやOrchestratorは作りません。Manifest自体もArtifactで、最後の `run.recorded` Eventがその作成を確定します。

runtime・workspace・validatorは独立したstateとして記録します。failed runも記録でき、正式なTask Success、A/B、winner等は判定しません。Task 10は未実装です。Task 8.5 experiment codeはこのbranchに含みません。

## APIとReceipt

```python
from uuid import uuid4
from kaima.run_manifest import RunRecorder

receipt = RunRecorder(dsn=dsn, data_root=data_root).record(
    principal="alice",
    scope="alpha",
    run_id=uuid4(),          # logical run
    attempt_id=uuid4(),      # runtime attempt; retryでは同じIDを使用
    task=task,
    context_bundle=bundle,
    runtime_result=runtime,
    workspace_result=collection,
    validation_result=validation,
    trusted_evaluator_files={
        "test_result.py": evaluator_path,
        "expected.json": expected_path,
    },
)
```

run_id/attempt_idはUUID（またはparse可能なUUID文字列）です。`workspace_result=None`、`validation_result=None`は許可します。validationがある場合はworkspaceも必須。validationが無ければtrusted_evaluator_filesは空またはNoneにしてください。RecorderはCodex、OpenViking、pytestを呼ばず、元runtime workspaceも再読しません。

`RunReceipt`はfrozen dataclassです。

```text
run_id, attempt_id
manifest_artifact_id, event_id
scope_id, sequence
manifest_digest, manifest_byte_length
recorded_at
```

sequenceは最後のrun.recorded Eventの番号、recorded_atはそのDB記録時刻です。runtime開始時刻を推測したものではありません。DB commitに成功してからだけReceiptを返します。

## Migration 004

`004_run_manifest.sql`は既存CHECK constraintを3つ拡張します。

- permissions.action：既存3 action＋`run.record`。
- events.type：`artifact.registered`＋`run.recorded`。
- idempotency_receipts.operation：`artifact.ingest`＋`run.record`。

新tableは作りません。migration 001〜003、append-only Event trigger、既存Artifact/receiptのcontractは変更しません。3→4の実PostgreSQL upgradeと、既存Receiptの同一性維持を試験しています。SQL migrationは既存方式と同じforward-onlyです。

## Exact evidence Artifact

| role | 保存bytes | media_type |
|---|---|---|
| task | caller taskのUTF-8 | text/plain |
| retrieval query | ContextBundle.queryのUTF-8 | text/plain |
| full_context | bundle.rendered_textのUTF-8 | text/plain |
| submitted_context | full bytesの実write済みprefix | text/plain |
| outputs | 全CollectedArtifact.content | application/octet-stream |
| evaluator files | Task 8 evidenceとhash/sizeが一致するexact bytes | .pyはtext/plain、.jsonはapplication/json、その他はapplication/octet-stream |
| manifest | canonical JSONのUTF-8 | application/json |

すべてclassification=internal、source_ref=NULLです。role/pathはManifest内で管理します。各Artifactは8 MiB以下とし、Manifest自身にも同じ上限を適用します。内容が同一でもroleごとに論理Artifact IDを分けます。Scope内では物理CAS blobを共有できます。

taskとqueryは同一と仮定しません。`runtime.task_sha256 == SHA-256(task UTF-8)`を検証します。full Contextはbundle_digest、budget_used、UTF-8 budget kind/limitを照合します。

submitted Contextは `full[:runtime.submitted_context_byte_length]`。lengthの範囲とruntime SHA-256を検証し、stdin_write_completed=trueならfull lengthを要求します。prefixがUTF-8文字の途中でもbytesを変更せず保存します。この場合text/plainというrole上のmedia typeでも、単独ではUTF-8 decodeできないことがあります。

`full_context_submitted`はbytesの長さがfullと等しいかを表します。`stdin_write_completed`はTask 6のwrite＋EOF観測をそのまま残す別fieldです。どちらもmodel側の最終入力確認ではありません。

## Manifest v1

top-levelは次のとおりです。

```text
manifest_version = 1
run_id, attempt_id, scope_id
task
retrieval
projection
context
runtime
workspace
validation
observability_gaps
recording_policy
```

Artifact refは `artifact_id / digest / byte_length / media_type`。task/query/Context/output/evaluatorのraw本文は埋め込みません。JSONは `ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False` でUTF-8化し、そのexact bytesのSHA-256をArtifact digestとします。自己digestはManifest本文に含めません。

### ProjectionとContext provenance

ContextBundleのscope/projection_id/generationから、DBのcompleted projectionをFOR SHAREで取得します。provider、provider_version、sdk_version、recipe、recipe_digest、statusもsnapshotします。recipeだけはTask 4と同じ `ensure_ascii=True` のcanonical JSONで再hashします。

projection_sourcesはartifact_id順に `artifact_id / source_digest / provider_uri / status` を保存します。source scope・digest・completed状態、relationship manifestのID/digest、known candidateのsource ID/digest/ref/URIとrelationsの参照先を照合します。source本文の再検索・Context選択の再評価はしません。snapshotはrecord時にロックして読んだDB状態です。

retrievalにはquery Artifact refとselected/rejectedを両方保存します。candidate fieldsは以下すべてです。

```text
artifact_id, source_ref, digest
provider_uri, provider_hit_uri, provider_rank, provider_score, provider_level
selection_reason, rejection_reason
relations: [{current, previous}]
```

direct hitのduplicate rejectionとsupersedes_closureによる選択を統合・省略しません。scoreはprovider-local ranking signalです。Context sectionにはrelationship manifest ID/digest、bundle digest、budget kind/limit/used、full/submitted Artifact ref、stdin_write_completed、full_context_submittedを保存します。

### Runtime

`surface="codex exec"`、`interface_contract="public-cli-jsonl-v1"` とし、state/exit、runtime_identityのexecutable path/resolved path/hash/version、task SHA-256、submitted SHA-256/length、requested/observed model、thread_id、terminal_event、duration_ms、failure_reasonを保存します。

completedならidentity、exit 0、turn.completed、stdin完了を要求します。他stateではidentity=Noneを記録できます。observed_modelがNoneならnullのままです。requested_modelから補完しません。

### Workspace / Output

state、BEFORE/AFTER digest、changes、violation_pathsを保存します。各changeはrelative_path、change_type、allowed、before/after WorkspaceEntry相当metadataです。output refにはrelative_path、source sha256/byte_length/mode、persisted Artifact refを持たせます。

output contentのhash/sizeを再計算し、change.afterのregular-file metadataとの一致を検証します。重複path、path escape、不正mode、矛盾するchangeは拒否します。beforeのfile本文を復元する処理はありません。workspaceが無ければ `state=not_available` です。

### Validation / Evaluator

validator_id、state/exit、duration_ms、failure_reason、input_collection_state、candidate_evidence、evaluator_evidence refsを保存します。input_collection_stateはworkspace stateと一致し、各candidateのpath/hash/size/modeは収集outputと一致する必要があります。validationが無ければ `state=not_available` です。

trusted_evaluator_filesのlogical filename集合はTask 8 EvaluatorEvidenceとexact一致を要求します。fileとancestorのsymlinkを拒否する既存CAS/source readerを再利用し、regular fileを再読してTask 8 hash/sizeと照合します。再読は保存目的だけで、Evaluatorは実行しません。

## Raw diagnosticsとsecret policy

Codex stdout JSONL/stderr/final message、Validator stdout/stderrはArtifactにもManifest本文にも保存しません。presenceとbyte lengthのみ残し、raw_diagnostics_persisted=falseを明示します。final messageはpresenceのみです。Task 6 stderrは既にstrなので、lengthはそのUTF-8再encode長であり、decode前のraw stderr長の保証ではありません。

すべての永続候補bytesとManifest metadataへ、既存 `kaima.ingest.SECRET` を適用します。1件でもrecognized secretがあれば、CASへの最初のwriteより前に全recordを拒否します。raw diagnostics内だけのsecretは永続対象外なので拒否理由にせず、metadataだけを残します。raw値をログや例外へ出しません。freeform notes/comments APIはありません。

これはTask 3と同じ限定的なrecognized-pattern policyで、あらゆるcredentialを識別する汎用DLPではありません。

## Transaction / Event sequence / Idempotency

cheap caller validation → DB transaction → run.record permission FOR SHARE → scope head FOR UPDATE → projection/source snapshot → exact evidenceとEvaluator再読検証 → 全候補secret scan → idempotency照合 → CAS → DB rows → commitの順です。認可前にはEvaluator、CAS、protected Manifest constructionへ触れません。run.recordは明示grantが必要で、artifact.ingestから継承せず、record自体にartifact.ingest grantも要求しません。

初回recordではUUIDを割り当ててManifest refsを確定し、最終canonical Manifestにもsize/secret検査を行ってからCASへ書きます。evidenceをtask/query/full/submitted/output path順/evaluator name順で登録し、最後にManifestを登録します。scope headは一度ロックし、Event sequenceを連続させ、最後に一度更新します。

evidenceのEventは既存payloadのartifact.registeredです。Manifestのcreated_by_eventはrun.recordedで、payloadは次だけです。

```text
run_id, attempt_id
manifest_artifact_id, manifest_digest, manifest_byte_length
```

全Artifact/Event/receipt/head updateは同じDB transactionです。DB失敗時は全rowとsequenceがrollbackします。先行CAS blobはorphanとして残り得ます。これはTask 3と同じ契約です。

既存idempotency_receiptsを `(principal, scope, operation="run.record", key=str(attempt_id))` で使います。request_digestは、**新規Artifact/Event UUIDを割り当てる前**のManifest facts（refはdigest/size/mediaのみ）をcanonical JSON化してSHA-256にします。既存history/projection等の観測ID、全candidate provenance、runtime/workspace/validation facts、projection snapshot、run/attempt/scopeを含みます。

同一requestは同じReceiptを返し、CAS write・新UUID・新Artifact/Eventは発生しません。認可と入力を再検証し、既存Manifestと今回参照するevidence CASをverifyします。欠損・破損は修復せずfail-closed。同じkeyでfactsが変わればRunIdempotencyConflictです。

破棄対象diagnosticsのraw contentはrequest_digestにも入れません。presence/lengthが同じなら、そのraw contentだけの違いは別requestとしません。map key順やoutput/evaluator列挙順はcanonical化します。selected/rejectedは観測された配列順を保持します。

## 検証と境界

Task 9のintegration testsは実PostgreSQLと実CASを使い、Task 5〜8 Resultはsyntheticです。新規観測は行いません。既存全回帰では従来の実OpenViking/evaluator試験を含みますが、実Codex/model callはありません。

```sh
KAIMA_TEST_PG_RUNTIME="$PWD/.kaima/pg-runtime" .venv/bin/python scripts/test_projection.py
```

既存test fixtureのdefault migration適用数を4に変更し、旧Task回帰も004適用後に検証します。過去migration境界を指定する既存testはその指定を保持します。

主な試験：exact Artifact roles、Event payload/連続sequence、raw diagnostics非保存、provenance、全secret候補拒否、認可前アクセス禁止、permission/head lock保持、partial UTF-8 prefix、各hash/size mismatch、Evaluator symlink/変更、idempotent retryとconflict、concurrent attempts、CAS障害、実COMMIT失敗、append-only trigger、3→4 upgradeです。

2026-10-04のローカル全回帰結果は **466 passed in 55.79s、skipなし**。Task 9の89件とTask 1〜8の既存377件を含みます。Task 9単独の初回integration runも82件成功し、その後追加したtenant/lock/参照CAS等の7件は全回帰で検証しました。GitHub CI結果ではありません。隔離PostgreSQL/OpenVikingのcleanupも完了しています。

Manifestは観測済みResultを渡す信頼済みcallerの責任境界を持ちます。Recorderが実際のmodel実行や採点過程を再証明するわけではありません。Projectionは記録時snapshotで、実行時点の全DB履歴ではありません。retryにもcompleted projectionと一致するEvaluator sourceが必要ですが、記録済みManifest自体はprojection削除後もCASから読み出せます。CAS/DBの分散atomic transaction、orphan GC、新しいread APIは追加していません。

observability_gapsにはstdinとmodel受信の違い、model/reasoning未観測、provider-local score、`.git`非対象、validator sandboxの限界、両diagnostics非保存、BEFORE exact bytes非保存を明示します。
