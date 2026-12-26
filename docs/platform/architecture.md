# アーキテクチャ

行動・健康の分析履歴はMotherDuckの`personal_data_platform`へ保存する。分析用shareは`pdp_analytics`。
ChatGPTのプラグインからBigQueryを使えないため、実行環境はGCPでも保存先にはMotherDuckを使う。

```text
iPhone Collector -> 専用SQLite（圧縮Raw・送信状態） -> base.iphone_screen_time_event
Mac Collector    -> 専用SQLite（圧縮Raw・送信状態） -> base.mac_screen_time_event
OwnTracks -> receiver -> GCS Raw -> Pub/Sub -> worker -> base.location_point
Google Health Webhook -> receiver -> Pub/Sub -> worker -> API完全取得 -> base

base 18物理表 -> dbt marts 10ビュー -> read-only share / Remote MCP
Deploy -> ビュー定義が変わったときにdbt run/test
日次Job -> Fitbit直近2日補修 -> OwnTracks差分修復 -> relation検査 -> Healthchecks
実行結果 -> JSONログ
```

## データの配置

| 配置 | 所有者・内容 |
|---|---|
| `base` | Pythonのsource writerが保存する提供元の記録・日次値・手動設定。18物理表 |
| `marts` | dbtが定義する利用区間・日次集計。10ビューで、元データの変更をquery時に反映する |
| `ops.job_lock` | Fitbitの通知処理・日次補修・手動同期が共有する期限付きlease |
| `ops.schema_migration` | 適用済みSQLとchecksum |
| 各CollectorのSQLite | `file_state`に全送信待ちと各segmentの最新送信済みRaw、`event_reference`に採用済みイベントの参照 |
| GCS | OwnTracksの不変Raw。無期限保持 |

カラム・単位・NULL・日付の定義は[データモデル](data-model.md)と各table/columnのCOMMENTを参照する。
coreレイヤーやsource別の取り込み台帳は持たない。本人設定と場所は手動登録し、推測で埋めない。

## 保存と再試行

共通Warehouseは接続とtransactionだけを管理し、個々のsourceを知らない。
各sourceは自分のSQLを`src/personal_data_platform/sources/<source>/motherduck.py`に置き、`warehouse.transaction()`の中で実行する。commitとrollbackはWarehouseが行う。
iPhoneとMacは同じ形のeventを保存するため、SQLを`src/personal_data_platform/biome/motherduck.py`で共有する。

FitbitはAPI取得前から保存までleaseを保持する。Fitbitの書込みtransactionでは所有者と期限を条件に同じlease行へ実際に書き込み、
別所有者への引き継ぎと競合させる。既存DBのスキーマ更新は全writerを停止してから適用する。
COMMIT結果不明やROLLBACK失敗では接続を再利用せず、後続の保存・ACKを止める。

| source | 再試行・復旧 |
|---|---|
| OwnTracks | Rawの端末・内容から作る決定的IDで再送を判定。GCSとbase IDを照合し欠落を修復する |
| Fitbit | lease内でAPIを取得し直す。完全取得できた種別・範囲だけ更新し、古い保存済みレスポンスは再適用しない |
| iPhone / Mac | pendingの同じbytes・IDを順番に再送する。DB確定後、SQLiteで送信済み版と参照を同時に更新する |

OwnTracksのparser変更は`loader --reprocess`で対象範囲を明示する。通常のID照合はparser版を記録しない。
Screen Timeは元ファイルが消えても、SQLiteの最新送信済みRawとbaseのイベント履歴を保持する。
全履歴の移行ではbaseをコピーする。FitbitはAPIで再取得可能な範囲、OwnTracksは保存済みGCS Rawからも復元できる。

## Sourceの分離

`iphone_screen_time`と`mac_screen_time`は別の取得処理・設定・SQLite・base table・LaunchAgentを持つ。
コードは`biome/`で共有し、状態は共有しない。環境変数、Keychain、SQLite、LaunchAgentの名前はsource IDから決まる。
`biome/`はSEGB、envelope、疑似化、pending state、収集engineに加え、CLI、設定の読込、LaunchAgentの生成を持つ。
`sources/`の各フォルダに置くのは、端末とファイルの探し方、payloadの解読、設定名の違いだけである。
片方の取得・送信失敗は他方のローカル状態を変更しない。各Collectorは自分のSQLiteのローカルロックを取得し、収集・DBへの送信・送信済み記録を順に行う。

全sourceを`sources/registry.py`に登録する。CLI、`pdp dbt --source`、日次Jobはこの一覧を参照し、source名を個別に持たない。日次Jobは登録順に実行する。
新しいsourceは次の手順で追加する。

1. base表のSQLとdbtモデルを追加する。適用済みmigrationは変更せず、変更分のSQLを追記する
2. `sources/<source>/`に取得と保存の処理を置き、`sources/contracts.py`の`Source`を実装する
3. 実装したclassを`sources/registry.py`の一覧に加え、再試行テストを追加する
4. 受信サービスが必要なら、Terraformにも追加する

`Source`で決めるのは識別子、dbt selector、必須relation、CLIコマンド、日次処理だけで、取得と保存の方法は各sourceに任せる。
汎用object loaderでRawを読み直すsourceだけが`RawSource`も実装する。対象はOwnTracksだけで、`loader`と`rebuild`もOwnTracks専用とする。
FitbitはAPIから取得し直し、Screen TimeはMacのpendingから再送するため実装しない。

## 運用境界

日次・sourceの結果はログで確認する。日次成功は外部Healthchecksの応答成功後だけ記録し、競合延期では成功pingを送らない。
Macの稼働確認はCollectorログを使い、最後のアプリ利用時刻を稼働時刻と解釈しない。
Cloud Run失敗・Pub/Sub滞留・receiver/worker ERRORの監視は継続する。

[運用](operations.md)、[セキュリティ](security.md)を参照する。
保存先を追加する場合はWarehouse、source SQL、DDL、dbtに加え、その保存先での排他・確定・訂正反映を検証する。
