# Task 7 — Workspace Artifact Collection + Hash Evidence

`kaima.workspace_artifacts` は実filesystemのBEFORE/AFTER比較とexact bytesの回収だけを行います。Git、Codex、OpenViking、DB、CAS、validatorを呼びません。`collected` は「証拠を回収した」という状態で、Task Successや実装の正しさを意味しません。

## APIとcaptureの境界

```python
from kaima.workspace_artifacts import WorkspaceArtifactCollector

collector = WorkspaceArtifactCollector()
before = collector.snapshot(workspace)

# 外側でruntimeを実行し、その終了を待つ。
# run = codex_adapter.run(...)

collection = collector.collect(
    workspace=workspace,
    baseline=before,
    allowed_paths=("formatter.py",),
)
```

workspaceはabsolute pathのexisting directoryを指定します。root自身だけでなく祖先directoryのsymlink、`..`、不正UTF-8も拒否します。Git working treeやGit cleanは前提にせず、既存のdirty/untracked状態をbaselineに含めます。workspace作成・copy・runtime起動はcallerの責務です。

CollectorはCodexRunResultを受け取りません。completed/runtime_failed/timeout/cancelledのいずれでも、runtime終了後に同じAPIで収集できます。残存writerがあればcapture errorになり得るため、callerが書き込みを止めてから呼びます。

## Snapshotとdigest

モデルはすべてfrozen dataclass、集合はtupleです。

| Model | Fields |
| --- | --- |
| WorkspaceRootIdentity | resolved_root, st_dev, st_ino |
| WorkspaceEntry | relative_path, kind, sha256, byte_length, mode, link_target |
| WorkspaceSnapshot | snapshot_version=1, root_identity, entries, snapshot_digest |
| WorkspaceChange | relative_path, change_type, before, after, allowed |
| CollectedArtifact | relative_path, sha256, byte_length, mode, content: bytes |
| WorkspaceCollectionResult | state, before_snapshot_digest, after_snapshot_digest, changes, collected_artifacts, violation_paths |

rootはidentityとして保持し、配下のobjectをentriesに記録します。regular fileはkind=`file`とSHA-256/byte length/mode、directoryはkind=`directory`とmode、symlinkはkind=`symlink`とliteral link_targetを持ちます。該当しないfieldはNoneです。modeは `stat.S_IMODE` のpermission/special bitsです。directory自体もentryなので、空directoryの追加・削除を検出できます。

entriesをrelative pathの昇順に並べ、次の構造を `ensure_ascii=False, sort_keys=True, separators=(",", ":")` のJSONとしてUTF-8 encodeし、SHA-256を計算します。

```text
{"snapshot_version": 1, "entries": [entry metadata, ...]}
```

rootの絶対path・device/inode、mtime/ctime/atimeはdigestへ含めません。同じlogical treeなら、一時root名やinodeが違っても同じdigestになります。symlinkのtargetはentryの意味そのものなので、absolute targetを含め指定された文字列をdigestへ含めます。Unicode normalizationやlossy変換はしません。

Snapshotにはfile本文を保持しません。fileのinode・mtime_ns・ctime_ns等はcapture中のrace検査に使うだけで、論理的なdiffはcontent/size/mode/kind/link targetによります。mtime-onlyのtouchや、同一bytes/modeでのfile再作成はArtifact changeとしません。

## `.git`とpath

**workspace root直下の `.git` だけ**を、stat/openより前に除外します。directory、worktree用file、symlink等の形式によらず内部・targetへ入りません。`.git`内部の完全性、Git refs/index/config/stateはTask 7の証明対象外です。

`.gitignore`を解釈しません。`.gitignore`自身、`.env`、hidden/untracked/ignored files、`__pycache__`、`.pytest_cache`も通常entryです。`sub/.git/...` はroot直下ではないため観測します。

evidenceとallowed_pathsはworkspace-relative POSIX pathです。absolute path、空component、`.`/`..` component、NUL、backslash、root `.git`配下、不正UTF-8を拒否します。正常な日本語名、space、binary file contentは扱えます。

## Diffとpolicy

同じroot identityのBEFORE/AFTERをpathで比較します。

- BEFOREなし → added。
- AFTERなし → deleted。
- kindが変化 → type_changed。
- 同kindでmetadataが変化 → modified。fileのmode-only changeも含みます。

rename推論は行わずdeleted＋addedです。changes、collected_artifacts、violation_pathsもpath昇順で固定します。

allowed_pathsは**完全一致するfile output pathの集合**です。glob/regex、prefix一致、子孫や親directoryへの暗黙許可はありません。`formatter.py`を許可しても `formatter.py.bak` や `sub/formatter.py` は許可されません。`*`等を含む値もpatternとして展開しません。

許可外のpathに差分があれば `state=policy_violation` とし、そのpathを列挙します。allowed pathでも最終objectがsymlink/directoryならunsafe outputとしてpolicy_violationにします。`WorkspaceChange.allowed` はpath指定との一致を表し、最終objectの安全性まで意味しません。既存の変更されていないsymlinkは許容します。

allowed pathの削除はdeleted evidenceを残し、bytesはありません。削除をTask failureとは判定しません。allowed pathの最終objectがregular fileなら、added/modified/type_changedのいずれでも収集します。directory/symlinkからregular fileへの置換もこの規則に従います。

policy_violationでも安全に得られた全change metadataとallowed Artifactを返します。unexpected fileを削除・restoreせず、Git reset/checkout/cleanも実行しません。たとえばformatter.pyとspecification.mdが変わった場合、後者をviolationにしながら前者のexact bytesを残します。

## Exact bytesと8 MiB

AFTER captureの同じfile descriptor/readで、SHA-256と必要な本文を同時に作ります。diff後にpathから本文を再読込しません。`CollectedArtifact.content` はその時点のimmutable bytesで、返却後にworkspaceを変更しても変わりません。Artifact hash/sizeはAFTER metadataと一致します。

1 Artifactの上限は **8 × 1024 × 1024 bytes**。変更されたallowed regular fileが超過すると `WorkspaceArtifactTooLarge` です。snapshotは固定サイズchunkでstreaming hashを行い、大きな許可外fileは本文全体を保持しません。変更されていないallowed fileはArtifact収集対象ではないため、8 MiB超でもsnapshot比較だけなら可能です。

raw contentはreprから除外し、ログ・例外へ出しません。secretに見えるbytesも勝手にdrop/redactせず、memory evidenceとして保持します。DB/CAS/Eventへの保存や永続化前policyはTask 9以降の責務です。

## No-follow traversalとrace検査

rootへ至る各directoryを `O_DIRECTORY | O_NOFOLLOW` で開き、配下はdirectory fdを基準にscandir/stat/openします。entry種別はno-follow statで確認します。regular fileも `O_NOFOLLOW | O_NONBLOCK` で開き、fstatで種別とidentityを再確認してから読みます。file→FIFOへの差し替えで待機しないためにNONBLOCKを使います。

symlinkにはreadlinkだけを使い、targetをopenしません。FIFO/socket/device等はunsupportedとして、本文読込前に `WorkspaceCaptureError`。無効なpathや安全に取得できないsnapshotも同エラーです。allowed_paths等のcaller入力不備はValueErrorになります。

fileごとにopen前stat、read前後fstat、read後のdirectory entry statを比較します。device/inode/mode/size/mtime_ns/ctime_nsの変化、観測sizeを超える読み込み、短い読み込みを拒否します。directoryも走査前後とparent entryを確認します。

全fileを読んだ後、tree全体のmetadataとentry集合を再検査するため、早い順でhashしたfileが後半の走査中に変わった場合も検出します。さらにrootを元のabsolute pathからno-followで開き直し、開始時と同じidentity/statであることを確認します。collectは最初にもbaselineのroot identityを確認し、別rootを読む前に失敗します。

これはatomicなfilesystem snapshotや独自sandboxではありません。検査後の変更、悪意ある並行writerのあらゆる操作、hard link/bind mountの由来までは証明しません。root内に現れたregular fileを観測し、symlinkによる外部file追跡を防ぐ同期collectorです。非常に深いtree等、安全にcaptureできない場合もfail-closedにします。

## 検証

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1 \
  .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_workspace_artifacts.py

KAIMA_TEST_PG_RUNTIME="$PWD/.kaima/pg-runtime" .venv/bin/python scripts/test_projection.py
```

collector試験では凍結fixtureのworkspaceを一時directoryへcopyし、既知bytesを書いて比較します。formatterのimport、evaluator、expected.json比較によるTask correctness判定は行いません。既存Task 1〜6の回帰試験は従来の隔離runnerで実行します。

fake Codex integrationはTask 6 Adapterをそのまま使用し、BEFORE→fake runtime→collectionを通します。正常完了時のexact bytes/hash/JSONL/stderr分離と、runtime_failed・timeout・cancelled後のpartial output回収を検証します。実Codex/model callは追加していません。

実行結果は **297 passed in 30.83s、skipなし**。Task 7の70件とTask 1〜6の既存227件を含み、既存runnerの隔離PostgreSQL/OpenVikingを使用しました。試験後の隔離process/dataのcleanupも完了しています。

fixture、migration 001〜003、Codex Adapterは無変更です。Task 8のtrusted external validator連携・Task Success判定は未実装で、Run ManifestやA/Bへも進んでいません。
