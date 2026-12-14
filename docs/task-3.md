# Task 3 — Minimal Explicit Ingest

対象はLinux / WSL、Python 3.12以降です。Python Application APIのみで、Network APIや常駐処理はありません。

## APIの利用

Repository rootからPythonを起動します。依存は `pyproject.toml` に固定した `psycopg[binary]==3.3.6` です。テストには既存のpytestを使います。

空のKaima専用PostgreSQL databaseを用意し、そのDSNを `KAIMA_DSN` に設定します。既存ProjectのDBを指定しないでください。migrationと権限の初期投入は管理者の明示操作です。APIはschemaや権限を自動作成しません。

```python
import os
from pathlib import Path
import psycopg

with psycopg.connect(os.environ["KAIMA_DSN"]) as conn:
    conn.execute(Path("migrations/001_initial.sql").read_text())
    conn.execute("INSERT INTO scopes (scope_id) VALUES ('correction-fixture')")
    conn.execute("INSERT INTO principals VALUES ('fixture-writer')")
    conn.execute("INSERT INTO permissions VALUES (%s, %s, %s)",
                 ('fixture-writer', 'correction-fixture', 'artifact.ingest'))
```

その後、必要なファイルを1件ずつ明示して登録します。

```python
import os
from pathlib import Path
from kaima import Ingestor

ingestor = Ingestor(dsn=os.environ["KAIMA_DSN"], data_root=Path.cwd() / ".kaima/data")
for name in ("past.txt", "correction.txt", "history_manifest.json"):
    receipt = ingestor.ingest(
        principal="fixture-writer",
        scope="correction-fixture",
        source_path=Path.cwd() / "fixtures/correction/history" / name,
        media_type="application/json" if name.endswith(".json") else "text/plain",
        classification="internal",
        idempotency_key="fixture-v1-" + name,
    )
    print(receipt)
```

Receiptは `artifact_id, event_id, scope_id, sequence, digest, byte_length, recorded_at` のimmutable dataclassです。`storage_locator`、本文、元pathは含みません。ReceiptはDB commit成功後にだけ返します。`history_manifest.json` 自体は意味情報を持った通常のArtifactであり、その `supersedes` をDB Eventへ変換する処理はありません。

## 入力と権限

- principalとscopeは `[a-z][a-z0-9_-]{0,62}`。存在しても、対象Scopeの `artifact.ingest` grantがなければdefault denyです。再試行時も権限を確認します。
- API呼出元は信頼されたローカルアプリケーションです。principalは呼出元が認証済みのIDを渡す契約です。ネットワーク認証やOSユーザーとのID連携は実装しません。DB所有者・CAS所有者を敵対者とする隔離もありません。
- sourceは絶対path、8 MiB以下のregular fileを1件だけ指定します。親ディレクトリを含むsymlinkと `..` を拒否し、descriptorを使って読みます。directory再帰取り込みはありません。
- classificationは `internal` のみ。media typeは小文字の `type/subtype`（parameterなし）、idempotency keyは1〜128文字の可視ASCIIです。
- 読み取ったbytesに `KAIMA_TEST_SECRET` + 空白任意 + `:` または `=` + 値、またはPEM private-key headerがあれば、永続化前に `SecretRejected` を返します。本文や検出値はエラーに含めません。このguardは限定したパターン検出で、すべての秘密情報を識別しません。
- このサイズ制限により1ファイルをメモリ上で検証できます。media typeは呼出元の宣言で、内容のMIME判定は行いません。

## 書き込みと整合性

1. principal、scope、media type、classification、idempotency keyの形式を検証します。
2. DB transactionを開始し、permission行を `FOR SHARE` でlockして認可を確認します。未認可ならsourceの状態・bytesに触れず `AccessDenied` を返します。このlockはcommitまで保持し、再試行にも適用します。
3. sourceを読み、secret scan、SHA-256とrequest digestの計算を行います。
4. Scopeのhead行を `FOR UPDATE` でlockし、同じScopeの書き込みをcommitまで直列化してidempotencyを確認します。
5. 再試行でなければ、CASディレクトリにmode `0600` のtemp fileを作成します。書き込み・fsync・hash / size検証後、同じディレクトリ内のhard linkでfinal pathへatomicに公開します。既存blobは上書きせずhash / sizeを検証します。tempを除去し、directoryをfsyncします。
6. Artifact metadata、Event、idempotency結果、Scope headを同じDB transactionで確定します。
7. commit成功後にReceiptを返します。`recorded_at` はDB挿入時刻であり、commit時刻ではありません。

CAS pathは以下です。scopeはpath-safeなIDに限定され、CASディレクトリもsymlinkを辿りません。data rootはアプリケーション所有のローカルディレクトリを指定してください。

```text
<data-root>/projects/<scope-id>/artifacts/sha256/<先頭2桁>/<次の2桁>/<SHA-256 hex>
```

同一Project内で同じbytesは同じblobを使います。別Projectには独立したfileを作り、Project間でhard linkやdedupを行いません。新しいidempotency keyでの登録は、同じblobでも新しいArtifactとEventを作ります。

Idempotencyの主キーは `(principal, scope, artifact.ingest, idempotency key)`。request digestは、本文のSHA-256、byte length、media type、classificationをこの順のJSON配列で固定エンコードしたSHA-256です。元pathは含まないので、同じ内容を別pathから再送しても同じ結果です。同じ主キーで内容かmetadataが違えば `IdempotencyConflict`。同じrequestなら元のReceiptを返し、CASの存在と完全性も再確認します。

`InvalidInput`、`AccessDenied`、`SecretRejected`、`IdempotencyConflict`、`StorageError` はすべて `IngestError` の派生です。DB障害・CAS障害は成功扱いしません。commitの応答が失われた場合はDB側でcommit済みの可能性があるため、同じkeyと入力で再試行します。登録済みblobの欠損・破損は再試行もエラーにし、自動修復しません。

DB失敗時の孤児blob、およびプロセス強制終了時のtemp残存を許容します。GCやFS・DBを横断する分散transaction、バックアップ、restore、電源断試験は対象外です。CAS所有者による後日の改変も防ぐものではありません。

## Schema

`migrations/001_initial.sql` を一度だけtransaction内で適用します。将来migration frameworkは追加していません。

| Table | 内容 |
| --- | --- |
| scopes | Scope IDと確定したhead sequence |
| principals | 呼出元principal ID |
| permissions | principal × scope × `artifact.ingest` の許可 |
| events | 最小envelope、`artifact.registered` のみ。payloadはArtifact ID、SHA-256、byte length |
| artifacts | Scope、SHA-256、byte length、media type、classification、内部storage locator、作成Event ID |
| idempotency_receipts | 再試行主キー、request digest、Artifact / Eventの組への参照 |

Artifact本文はDBに保存しません。ArtifactとEvent、idempotency結果の関係はscopeを含むFKで拘束します。EventはUPDATE / DELETE / TRUNCATEをtriggerで拒否しますが、DB管理者によるDDLや権限回避まで防ぐ仕組みではありません。Scope内の順序にはtransactionでlockするheadを使い、PostgreSQL sequence objectは使いません。

## 検証

```sh
.venv/bin/python scripts/test_postgres.py
```

既存Dockerの `postgres:16` イメージから、乱数名・一時password・loopback限定のランダムportで専用コンテナを起動します。既存コンテナやDBには接続しません。テストごとに専用DB `kaima_task3_test` にランダムschemaを作り、migrationを適用します。終了時にそのschemaとコンテナ・volumeを削除します。イメージがなければ明示的に用意する必要があります。

既存8件のvalidator受入試験に加えて、3つの履歴Artifactの登録とEvent生成、Scopeの物理分離、default deny、再試行とconflict、並行書き込み、path・secret拒否、CAS障害、DB commit障害のrollbackと再試行を実DBで確認します。DBのない通常のpytestではintegration testをskipするため、Task 3の受入には必ず上記runnerを使います。

fixtureと既存validatorは無変更、配布 `formatter.py` は未実装のままです。Task 4、Memory、retrieval、訂正選択、OpenViking、Codex、A/B実行には進みません。
