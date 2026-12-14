# Task 4 — OpenViking Projection

正本はPostgreSQL Event + Artifact metadata + Project-scoped CASです。OpenVikingは作り直せるProjectionとして扱います。Task 4が確認するのはProjection生成と出典対応までです。

## 採用した公開契約

2026-10-02に公式release、SDK metadata、固定tagのAPI仕様を確認しました。

- [Server v0.4.22 release](https://github.com/volcengine/OpenViking/releases/tag/v0.4.22)、source commit `e8716760934d95ef73414484a45bfe475b9296e2`。
- [openviking-sdk 0.1.12](https://pypi.org/project/openviking-sdk/0.1.12/)。Kaima環境にはSDKだけをoptional dependencyとして追加します。
- [Resource API](https://github.com/volcengine/OpenViking/blob/v0.4.22/docs/en/api/02-resources.md)：`add_resource(path, to, options)` でローカル一時fileをuploadし、`processing_mode=vectors_only`、`args.parse_mode=no_split` を使用します。reason、watch、memory抽出は指定しません。
- [Task API](https://github.com/volcengine/OpenViking/blob/v0.4.22/docs/en/api/17-tasks.md)：`get_task()` の `pending/running/completed/failed/cancelled` を確認します。受付応答だけでは成功にしません。
- [公開 /health endpoint](https://github.com/volcengine/OpenViking/blob/v0.4.22/openviking/server/routers/system.py) の `version` をServer versionとして使います。値が取得できなければ `unknown`。SDK versionは別fieldです。
- [Server設定](https://github.com/volcengine/OpenViking/blob/v0.4.22/docs/en/configuration/01-server.md) と [組み込みlocal Embedding](https://github.com/volcengine/OpenViking/blob/v0.4.22/openviking/models/embedder/local_embedders.py)：VLM設定なしで `vectors_only` を使い、local GGUF Embeddingを実行しました。private APIの呼び出しやupstream改変はありません。

## ApplicationとAdapter

`kaima.projection.ProjectionApplication.project(...)` が以下を行います。

1. principal、scope、Kaima Artifact UUID集合、正のgeneration番号を検証。
2. DB transaction内で `artifact.project` permissionを `FOR SHARE` で確認。未認可ならCASもProviderも読みません。ingest権限からの暗黙継承はありません。
3. 同一scope / provider / generationの並行処理をPG advisory transaction lockで排他。他のScopeやingestのhead行はlockしません。
4. 同じScopeのArtifact metadataを `FOR SHARE` で取得。登録済みlifecycleとtext/json media typeを確認し、すべてのCAS bytesのSHA-256 / byte lengthとUTF-8を検証。
5. 検証済みbytesをmode `0700` の専用temporary directory内のmode `0600` fileへ保存。本文を変更せず、textとして投影するため拡張子を `.txt` に固定。
6. Adapterで投影し、別DB接続でgeneration / sourceごとの進捗を確定。認可とsource metadataのlockはこの間も保持。
7. 全sourceの完了後だけgenerationを `completed` にしてReceiptを返却。一時fileは成功・失敗のどちらでも削除。

`kaima.openviking_adapter.OpenVikingProjectionAdapter` は公開SDKによるupload・task確認・URI存在確認と、公開HTTPでのversion確認だけを担当します。Kaima DB操作・Policy判断・Event appendを行いません。`find/search/grep`、ranking、Context選択は実装していません。

## Schemaとidentity

`migrations/002_projection.sql` を一度だけtransaction内で適用します。`001_initial.sql`、Event schema、`artifact.registered`、Task 3 ingest APIは変更していません。

- permissionsの許可actionに `artifact.project` を追加。既存grantはそのままで、投影権限の自動付与はしません。
- artifactsへ `lifecycle_state` を追加。既存Artifact / 新規ingestともdefaultは `registered`。`withdrawn` は投影不可。Task 4ではlifecycle変更APIを作りません。
- `projections`：Kaima UUID、Scope、provider、Server / SDK version、generation、recipe / SHA-256、status、created_at。
- `projection_sources`：projection UUID、Scope、Artifact UUID、source digest、provider URI、provider task ID、status。Scopeとsource digestを含むFKで正本へ対応させます。

Projectionの更新は通常tableへ記録します。Eventを追加・更新せず、本文・secret・元path・Providerの生エラーをmetadataへ保存しません。CASと正本ArtifactをProvider失敗時に削除・rollbackしません。

URIは `viking://resources/kaima/<scope>/g<generation>/<artifact-id>`。Serverが返したroot URIがこの値と違えば拒否します。URIはProvider referenceであり、Kaima認可の代替ではありません。同じbytesでも別ScopeのArtifact / Projection IDは別です。

generationは呼出元が明示する正の整数です。`(scope, provider, generation)` を一意にし、最初のArtifact集合とrecipeへ固定します。集合や設定を変える場合は新しい番号が必要です。active generationの昇格、削除、完全なrebuild workflowは実装しません。

recipeはprovider、Server / SDK version、`vectors_only`、`no_split`、text materialization / namespace方式、endpointのSHA-256、明示された非秘密のEmbedding model identityだけを持ちます。keyをsortしたcompact JSONのUTF-8 bytesからSHA-256を計算します。API key等のcredentialや全config snapshotは含めません。Server versionが作成時 `unknown` なら、その事実を後から推測で置換しません。

## 完了とretry

generation / sourceとも `submitted, processing, completed, failed` を区別します。3件中2件だけ完了した場合、generationは `failed` です。taskの完了結果、root URI、queue error、URI存在を確認し、polling deadlineを過ぎた応答もtimeoutとして扱います。

同一generationへのretryはKaima metadataを基準にします。

- 完了済みsourceはURI存在を確認して再利用し、再uploadしません。
- 保存済みtask IDが進行中・完了なら、そのtaskを再確認します。timeoutで新taskを無条件に作りません。
- taskが明示的にfailed / cancelledなら、同じ確定URIへ再送します。公式 `to` の既存target更新によりlogical mappingを増やしません。
- 送信応答とDB記録の間で停止するとtask IDが残らない場合があります。retryは同じURIへ送信します。Provider側のtask重複や孤児resourceの完全排除は保証しません。
- 既存taskが消失した場合、または完了済みURIが消失した場合はfail-closedです。自動修復 / cleanupはしません。

`ProjectionConflict` は同じgenerationの並行使用・入力変更等、`ProjectionFailed` はProvider失敗やtimeoutです。後者はKaima projection UUIDのみを持ちます。DB障害等は `StorageError`。中断で `submitted/processing` が残っても成功とは扱いません。通常のProvider失敗はmetadataを `failed` にし、正本は保持します。

## 最小利用例

Task 3と同じKaima専用DBへmigration 002を適用し、管理者が必要なprincipal / scopeへ `artifact.project` をgrantします。Task 3のingest Receiptから得たArtifact UUIDを使ってください。

SDKが既存user設定を暗黙に読むことを避けるため、`OPENVIKING_CLI_CONFIG_FILE` を今回のProvider専用configへ明示設定します。認証情報はそのconfig / environmentで管理し、Gitへ入れません。

```python
import os
from pathlib import Path
from kaima.openviking_adapter import OpenVikingProjectionAdapter
from kaima.projection import ProjectionApplication

adapter = OpenVikingProjectionAdapter(
    url=os.environ["KAIMA_OPENVIKING_URL"],
    api_key=os.environ.get("KAIMA_OPENVIKING_API_KEY"),
    embedding_identity="bge-small-zh-v1.5-f16@ab9b81d9cd329c712eee379cf0068eabe6a5e2a01d0def61535eba9384085e2c",
)
try:
    application = ProjectionApplication(
        dsn=os.environ["KAIMA_DSN"], data_root=Path.cwd() / ".kaima/data", adapter=adapter,
    )
    receipt = application.project(
        principal="fixture-writer", scope="correction-fixture", generation=1,
        artifact_ids=[past_receipt.artifact_id, correction_receipt.artifact_id, manifest_receipt.artifact_id],
    )
finally:
    adapter.close()
```

## 実DB / 実Server検証

Kaima側は既存venvにSDKだけを追加します。Serverのfull packageは別venvです。

```sh
.venv/bin/python -m pip install 'openviking-sdk==0.1.12'
.venv/bin/python scripts/prepare_projection_test.py
.venv/bin/python scripts/test_projection.py
```

準備スクリプトだけが依存とmodelをdownloadします。`openviking[local-embed]==0.4.22` と `llama-cpp-python==0.3.36` を `.kaima/openviking-venv` に置きます。C++ wheelのbuildが必要な環境では既存のcompiler / CMakeが必要です。modelは固定Hugging Face revision `5bf683e6a1bd454bbb60ba051088c50731d63fcb` のGGUF（47,886,240 bytes）で、上記SHA-256を準備時・実行時に検証します。Kaimaの通常ingest / projection APIはdownloadしません。

runnerは一時HOME・data root・SDK config、loopback限定の空きportでOpenVikingを起動します。VLM未設定、CPU local Embedding、Provider内蔵local storageを使い、有料cloud APIは使いません。Server内部dependencyはKaima環境に入れません。OpenViking process / dataとPostgreSQL test clusterは終了時に削除します。

標準のDB起動はTask 3のDocker runnerを使います。今回の検証ではDockerが利用できなかったため、Ubuntu配布PostgreSQL 16.15をrepo内へ展開する代替手順を使用しました。system installやglobal PostgreSQL設定変更は不要です。

```sh
mkdir -p .kaima/pg-debs .kaima/pg-runtime
cd .kaima/pg-debs
apt download postgresql-16=16.15-0ubuntu0.24.04.1 postgresql-client-16=16.15-0ubuntu0.24.04.1 libpq5=16.15-0ubuntu0.24.04.1
find . -maxdepth 1 -name '*.deb' -exec dpkg-deb -x {} ../pg-runtime \;
cd ../..
KAIMA_TEST_PG_RUNTIME="$PWD/.kaima/pg-runtime" .venv/bin/python scripts/test_projection.py
```

この代替はUbuntu 24.04 amd64で確認しています。共有system libraryは既存のものを使い、各実行で専用PostgreSQLクラスタ、乱数password、`kaima_task3_test` DBを作成します。他ProjectのDBやOpenViking dataへ接続しません。

実OpenViking受入試験は3つの凍結fixtureをTask 3でingestした後、Artifact UUIDから投影します。全taskのcompleted、vector context生成、semantic処理0件、read/listによる本文対応、同generation再試行時のtask ID維持、別Scopeの独立した投影を確認します。Provider障害・partial failure・timeout等は実PG + Provider test doubleで障害注入します。Adapter単体試験もあります。Task 1〜3の全42件を同時に実行します。

## 制約

同期・小規模用で、1 generationにつき最大32件、各ArtifactはTask 3の8 MiB上限です。長いProvider処理中はpermission / source metadataのshared lockを保持します。DB所有者・CAS所有者・Provider管理者を敵対者とする完全なsecurityを証明していません。SDK設定とEmbedding identityの整合は呼出元の責務です。`withdrawn` 変更やProviderへの外部改変に対する運用workflowはありません。

Task 5以降は未着手です。Retrieval品質、訂正選択、Context Bundle、Codex連携、Task Success改善、完全rebuild、backup / restore、Provider交換の成立は今回の検証対象外です。
