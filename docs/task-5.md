# Task 5 — Scoped Retrieval → Context Validation → Context Bundle

正本はPostgreSQL Event + Artifact metadata + Project-scoped CAS。OpenVikingはURIとrankを返す候補探索に限定し、本文はKaima CASから再読込します。Bundle生成はread-onlyで、table・Event・CASへの追加書き込みはありません。

## Schemaとsource_ref

現在のcheckoutはmigration 003まで必要です。管理者がKaima専用DBに、未適用のmigrationだけを番号順に一度ずつtransaction内で適用します。Task 4済みDBには003だけを適用します。001/002とEvent schemaは無変更です。

```python
import os
from pathlib import Path
import psycopg

# Task 4まで適用済みのDB。新規DBは001、002、003をこの順で適用する。
with psycopg.connect(os.environ["KAIMA_DSN"]) as conn:
    conn.execute(Path("migrations/003_context.sql").read_text())
    conn.execute("INSERT INTO permissions VALUES (%s,%s,%s)",
                 ("fixture-writer", "correction-fixture", "context.retrieve"))
```

003は `context.retrieve` action、nullable `artifacts.source_ref`、非NULLの `(scope_id,source_ref)` unique indexだけを追加します。既存ArtifactはNULLのまま。ingest/projectのgrantからの自動継承はありません。

`Ingestor.ingest(..., source_ref=None)` は旧呼出しと互換です。Task 5のmanifest用にはcallerが `past.txt`、`correction.txt`、`history_manifest.json` を明示します。source_refはASCII英数字で始まる1〜255文字、以後は英数字・`.`・`_`・`-`。caseを保持し、path・basename自動抽出・idempotency key転用はありません。

既存request digest（digest、byte length、media type、classification）は変更しません。同一keyのretry時はsource_refも別途完全一致を要求し、NULLからの後付けを含む変更は `IdempotencyConflict`。同Scopeの既存source_refを別keyで登録すると `SourceRefConflict`。withdrawnのrefも再利用不可です。source_refはEvent payloadやReceiptには追加しません。

## 固定Provider契約

[v0.4.22 Retrieval API](https://github.com/volcengine/OpenViking/blob/v0.4.22/docs/en/api/06-retrieval.md) と [SDK 0.1.12](https://pypi.org/project/openviking-sdk/0.1.12/) の公開signatureを確認し、既存Adapterに `find_scoped` だけを追加しました。

```python
client.find(
    query=query,
    target_uri=f"viking://resources/kaima/{scope}/g{generation}",
    limit=10,
    options={"context_type": "resource", "level": "2"},
)
```

`resources` はlist、各uriは非空string、levelは整数2、scoreは未指定/Noneまたは有限数値を要求します。boolやNaN/Infは拒否します。正規化後はURI・1始まりの返却順rank・score・levelだけを保持します。abstract/overview/contentは捨てます。search/session/read_content/threshold/rerankは指定しません。scoreはProvider内の信号であり、訂正判断やbudget優先度には使いません。

## Application

```python
from kaima.context import ContextApplication

# adapterはTask 4と同じ専用config/Serverを使用。manifest_idはingest Receiptから取得。
application = ContextApplication(dsn=dsn, data_root=data_root, adapter=adapter)
bundle = application.retrieve(
    principal="fixture-writer", scope="correction-fixture", generation=1,
    query="名前空間と名前の連結方法、大文字小文字をどう扱うか",
    manifest_artifact_id=manifest_id, max_context_bytes=16_384,
)
print(bundle.rendered_text)
print(bundle.bundle_digest)
```

呼出元が認証済みprincipalを渡す既存契約です。request形式検査の後、transactionで `context.retrieve` grantを `FOR SHARE`、対象completed projectionを `FOR SHARE` で確認してからProviderを呼びます。Provider呼出し後のREAD COMMITTED statementでArtifactとprojection_sourcesを再読込し、shared lockを保持してBundleを組み立てます。認可なしはProvider/CASアクセス前に `AccessDenied`、未完了generationは `ContextProjectionError` です。

返却URIはscope/generationの完全一致またはslash境界の配下を要求します。query/fragment、escape、dot segment等の非canonical URIも `ProviderScopeViolation` で全体を失敗させます。source mapping自体のURI、Artifact Scope、source digest、source completed状態も再検査します。

hitが `projection_sources.provider_uri` と一致するか、そのslash配下ならArtifactへ解決します。類似prefixは不一致です。未解決・複数mapping一致は `unmapped` としてprovenanceを残し、本文へ採用しません。通常Artifactのwithdrawnは `withdrawn`。採用候補のCASはSHA-256・byte length・UTF-8を再検証し、欠損や破損は `ContextIntegrityError` です。

## Manifestと訂正

manifestは明示UUIDで指定するcontrol Artifactです。同Scope・generation内のregistered sourceで、CASを検証できなければ `ContextRelationshipError`。名前から自動発見しません。hitに含まれても `relationship_control` として本文から除きます。

対応schemaは凍結fixtureの `records[{id,file}]` と `relationships[{type,from,to}]` だけです。重複JSON key・record ID・file、不明field、未知type、不明参照、自己参照、cycleを拒否します。typeはsupersedesのみ。fileはsource_refへ解決し、**全record**について同Scope・同generation・registered・CAS整合を検証します。一部recordが使われないqueryでも不正manifestを許容しません。

`new supersedes old` のoldはrankやscoreにかかわらず `superseded`。oldへのhitがあれば、逆向きに関係を辿って現在のterminal replacementをすべて候補へ追加します。chain A←B←CならCだけ、分岐があれば有効なterminalをすべて追加し、ID順をtie-breakにします。関係以外による優劣判断は行いません。replacementが欠損・withdrawn・別Scope・非投影・破損なら失敗し、oldへ戻りません。

closure候補はoldのrankを引き継ぎ、reasonは `supersedes_closure`、Provider score/hit URI/levelはNoneです。直接hitは `provider_retrieved`。各候補にはmanifestで確定した推移的supersedesのArtifact ID組を保持します。

## Dedup、budget、Bundle

訂正処理後、verified digestと完全一致する本文で重複排除します。同Artifactの複数hitも一つになります。必須closureが重複群に含まれる場合は実際の訂正Artifactを代表にし、それ以外は最上位rankを代表にします。他の候補はURI・rank・score・関係を維持して `duplicate` に残します。

byte budgetは**見出し・provenance・区切りを含むexact rendered_textのUTF-8 bytes**です。必須closure全体を先に予約し、それだけで超過すれば `ContextBudgetExceeded`。残容量に通常候補をrank順でwhole Artifact単位で入れ、入らない候補は `budget`。本文のtruncateやtoken換算はしません。最終出力もrank/Artifact ID順で固定します。

`ContextBundle` / `ContextCandidate` / `Supersedes` はfrozen dataclass、候補集合と関係はtupleです。

- Bundle: scope_id, projection_id, generation, query, manifest_artifact_id, manifest_digest, selected, rejected, budget_kind=`utf8_bytes`, budget_limit, budget_used, rendered_text, bundle_digest。
- Candidate: artifact_id, source_ref, digest, provider_uri, provider_hit_uri, provider_rank, provider_score, provider_level, selection_reason, relations, rejection_reason。unmappedでは未解決metadataはNoneです。
- Supersedes: current Artifact ID, previous Artifact ID。

renderはArtifactごとに `[KAIMA CONTEXT]`、artifact_id/source_ref/digest/reason、manifest ID/digest、supersedes組、content_bytes、空行、**exact CAS text**、終端行です。本文の改行を含め変更しません。content_bytesは本文の境界を明示します。時刻や乱数を生成せず、同じ正本状態・候補順・引数なら同じBundleになります。bundle_digestはrendered_textのUTF-8 bytesのSHA-256。Provider rankingが別の呼出しで変わればBundleが変わることはあります。

## 検証

Task 4で準備済みの隔離環境を再利用します。依存・modelのupgradeや追加downloadは不要です。

```sh
KAIMA_TEST_PG_RUNTIME="$PWD/.kaima/pg-runtime" .venv/bin/python scripts/test_projection.py
```

全Taskのテストを実行します。PostgreSQL 16.15とOpenViking 0.4.22、SDK 0.1.12、既存local GGUFを使用し、VLM/reranker/有料APIなしです。終了時は専用process・DB・dataを削除します。

中心試験はProviderがpastだけを返すケース。pastをsupersededで拒否し、correctionをclosureで選択し、スラッシュ連結・大文字小文字保持のCAS本文を出します。実Server試験では実ingest→projection→nonempty scoped find→Artifact再解決→verified CAS→nonempty Bundleを通し、特定のrank 1は要求しません。migration試験では002の既存Artifact/receiptを003へupgradeし、旧request digestでのretryも確認します。

2026-10-03のローカル隔離runner結果は **160 passed in 22.64s**（skipなし）。Task 1〜4の既存68件とTask 5追加92件を含みます。fixture treeはbase mainと同じ `98a9c21cf036c331b6a4014369d0df11e51eb083`。既存テストの変更はschema初期化を003へ進める箇所だけで、受入assertionは保持しています。これはローカル実行結果であり、GitHub CIの結果ではありません。

## 制約

同期・小規模のTask 4 generation（最大32 source、各8 MiB）を前提に、検索とCAS検証中はpermission/projection/source行のshared lockを保持します。manifestの全record検証は厳格なため、未使用recordの障害でも全体が失敗します。source_refはASCII論理filenameのみ。関係は明示manifestのsupersedesだけで、意味推論・独自rankingはありません。Bundle保存、Codex呼出し、Task Success評価、統計的retrieval品質はTask 5の対象外です。
