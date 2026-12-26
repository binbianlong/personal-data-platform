# Personal Data Platform

**Fitbitの健康データ、iPhone・Macのアプリ利用時間、位置情報を自動で集め、ChatGPTに日本語で質問するだけで横断分析できる個人データ基盤です。**

個人で長く使い続けるため、低コスト・低保守・データの整合性・障害からの復旧しやすさを優先して設計しました。

- **できること**: 4つのデータソースを自動で収集・統合し、日本時間の日付にそろえた分析用ビューをChatGPTやSQLから参照
- **構成の考え方**: 費用と保守の手間を抑えるため常駐サーバーを持たず（Cloud Runは最小0台）、受信と保存をPub/Subで分離し、集計ロジックはdbtのビューに集約
- **改善と検証**: 16分かかった取り込みを1行ずつのINSERTから一括INSERTに変更、DB内の運用テーブルを12個から2個に削減、障害時の再送・補修を合成データのテストで確認

## 分析例

> 「先週の睡眠時間・歩数・iPhoneの利用時間を、起床日ごとに表にして」

ChatGPTはMotherDuck公式のMCPで読み取り専用に接続し、dbtで用意した日次ビューを結合して答えます。

- 睡眠は終了時刻の日本時間の日付（起床日）に、0時をまたぐ歩数は時間で按分して各日に割り当てる
- 欠測は0で埋めずNULLのまま残し、「記録なし」と「0歩」を区別する

```sql
-- 期間の絞り込みは省略
SELECT s.sleep_date AS wake_date,
       s.sleep_minutes,
       st.steps,
       p.total_seconds / 60 AS iphone_minutes
FROM marts.daily_sleep AS s
LEFT JOIN marts.daily_steps AS st ON st.activity_date = s.sleep_date
LEFT JOIN marts.daily_iphone_screen_time_total AS p ON p.activity_date = s.sleep_date
ORDER BY wake_date;
```

## 全体構成

<picture>

  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/architecture-dark.png">

  <img src="docs/platform/architecture.png" alt="MacでのScreen Time収集と、Google CloudでのFitbit・OwnTracks取り込み。Cloud Schedulerが定期処理を起動し、MotherDuckに保存してSQLやChatGPTで分析する。">

</picture>


| データソース                 | 取り込み方                                 | 生データと復旧                         |
| ---------------------- | ------------------------------------- | ------------------------------- |
| Fitbit（睡眠・歩数・心拍など16種類） | 更新通知をPub/Subにため、30分ごとにまとめてAPIから取得     | 基盤では保存せず、APIから期間を指定して再取得        |
| OwnTracks（位置情報）        | 受信した記録をCloud Storageに保存し、保存完了の通知で取り込み | Cloud Storageに無期限で保存し、そこから再取り込み |
| iPhone・MacのScreen Time | Mac上の2つの収集プロセスが30分ごとにDBへ直接書き込み        | MacのSQLiteにファイルごとの最新送信済み版と全送信待ち分を圧縮保存     |


- **Cloud Run**: HTTPでの受信と取り込みはサービス、日次の照合・補修はジョブに分離。サービスは最小0台で、待機中のインスタンス費用がかからない
- **Cloud Scheduler**: Fitbitの取り込み（30分ごと）と日次ジョブ（毎日4:10 JST）を起動
- **MotherDuck**: 基礎テーブル18個の上に、dbtで分析用ビュー10個を定義。分析用アカウントには読み取り専用で共有

## 技術スタック


| 領域         | 技術                                                                   |
| ---------- | -------------------------------------------------------------------- |
| 言語・API     | Python 3.13、FastAPI                                                  |
| 収集・実行      | Cloud Run、Cloud Scheduler、Pub/Sub、Cloud Storage、macOSのlaunchd・SQLite |
| 保存・変換      | MotherDuck（DuckDB）、dbt                                               |
| 分析         | ChatGPT、MotherDuck公式MCP                                              |
| インフラ・CI/CD | Terraform、GitHub Actions、Workload Identity Federation、Docker         |
| 監視         | Cloud Monitoring、Cloud Logging、Healthchecks.io                       |
| 開発         | uv、just、pytest、ruff、mypy、Renovate                                    |


## 設計判断

比較した選択肢と、採用の決め手・受け入れたトレードオフです。いずれも現在の構成です。


| 判断                     | 比較対象                                  | 決め手                                                                                               | 受け入れたこと                                            |
| ---------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| 分析DBに**MotherDuck**    | BigQuery                              | 普段使うChatGPTから公式連携で直接分析できる。設計時点ではBigQueryを同じ環境から使えなかった                                             | Google Cloudとの統合（権限・請求の一元化）は得られない                  |
| 実行基盤に**Cloud Run**     | AWS、Cloudflare Workers                | 常駐サーバーなしでPythonのコンテナを動かせる。Cloud Storageは米国の対象リージョンなら5GBまで常時無料。WorkersはCPU時間とメモリの上限が小さく、データ処理に向かない | MotherDuckとはクラウドが分かれるため、同じ米国西部に置いても通信費を無料とみなさず計測する |
| 言語に**Python**          | Go                                    | DuckDB・dbt・データ変換のライブラリとの親和性                                                                       | 実行速度はGoに劣るが、処理の大半は外部API・DBの応答待ちで影響が小さい             |
| **Pub/Sub**で受信と保存を分離   | Cloud Tasks（初期設計）                     | 通知を最大7日間保持でき、DBや処理側が止まっても受信を続けられる。Fitbitはまとめて処理でき、OwnTracksはCloud Storageを繰り返し一覧せずに取り込める          | 同じ通知が複数回届きうるため、保存処理を冪等にする                          |
| Fitbitの通知を**30分ごとに集約** | 通知ごとに即時処理                             | 重なる取得範囲とDB接続をまとめ、API・DBへの往復を減らす                                                                   | 反映まで通常0〜30分待つ                                      |
| 生データの保存を**ソースごとに決める**  | Cloud Storage・Cloudflare R2・Macでの一律保存 | 容量だけでなく取得料金・操作回数・データの発生場所で比較し、APIで再取得できるデータは保存しない                                                 | 復旧手順がソースごとに異なり、Screen Timeは更新前の版まで復元できない           |
| dbtの定義を**デプロイ時だけ適用**   | 日次ジョブで毎日実行                            | ビューは参照時に最新データを読むため、定義が変わったときだけ作り直せばよい                                                             | 切り戻し時はビュー定義の再適用を手動で行う                              |


## 改善の経緯

運用しながら、遅い処理を直し、不要になった構成や処理を削ってきました。


| 対象               | 変更前                                          | 変更後                                                               |
| ---------------- | -------------------------------------------- | ----------------------------------------------------------------- |
| Screen Timeの書き込み | 1行ずつINSERTし、移行後最初の取り込み（iPhone分）に**16分15秒**   | 列ごとの配列を1文で送信。本番とは別のMotherDuck環境で**20,001行を0.656秒**（INSERT単体の計測）   |
| Fitbitの通知処理      | 通知ごとにCloud Storageへ受領記録を書き、Cloud Tasksで個別に処理 | Pub/Subにためてまとめて取得。本番の1回で**通知34件をAPI取得5範囲**に集約（移行直後、当時は1時間ごと）      |
| 生データの保存          | 全ソースの生データを1か所に保存                             | Cloud StorageはOwnTracksだけ。FitbitはAPIで再取得し、Screen TimeはMacのSQLiteに生データを保存 |
| DB内の運用テーブル       | **12個**（取り込み台帳・ジョブ履歴など）                      | **2個**（Fitbitのロックとマイグレーション履歴）。実行履歴はJSONログ、送信状態はMacのSQLiteへ        |
| 監視               | 警報13件・ログ指標5件                                 | **警報3件**（ジョブ失敗・通知の滞留・受信エラー）と日次成功の外部監視                             |
| Fitbitの日次補修      | 直近7日を毎日再取得                                   | 直近2日だけを再取得し、古い欠落は期間指定で補修                                          |


Screen Timeの2つの数値は計測条件が異なるため、倍率では比較していません。

## データの整合性と復旧


| 想定した障害        | 対策                                                                  |
| ------------- | ------------------------------------------------------------------- |
| Webhookの取りこぼし | 日次ジョブがキューとは独立に照合。Fitbitは直近2日を再取得し、OwnTracksはCloud StorageとDBを突き合わせる |
| 通知の重複・再配信     | 端末と内容から決まるIDでのUPSERTや、取得範囲ごとの置き換えで、何度保存しても結果が変わらないようにする（冪等）         |
| DBの確定応答の消失    | 接続を捨てて後続を止め、同じ内容を再送する。冪等なので二重に登録されない                                |
| 並行処理による上書き    | Fitbitは期限付きロックの所有者と期限を条件に書き込み、古い取得結果を反映しない                          |
| APIの途中失敗      | 完全に取得できた範囲だけを置き換え、失敗時は既存のデータを消さない                                   |


- DBへの保存が**確定してから**、Pub/SubのACKやMacの送信済み記録を更新する
- 監視（気づく）と補修（直す）を分ける。警報やHealthchecksで異常に気づき、ログで原因を確かめてから再実行・再取得・再送する

## 運用

<picture>

  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/operations-dark.png">

  <img src="docs/platform/operations.png" alt="GitHub ActionsからWIFとTerraformでCloud Runへデプロイし、定常処理をCloud Logging・Cloud Monitoring・Healthchecksで監視する。MacのCollectorとMotherDuckの設定は手動で更新する。">

</picture>

- **デプロイ**: GitHub ActionsがWorkload Identity Federationで鍵ファイルなしにGoogle Cloudへ接続し、Terraformでイメージのdigestを指定して反映
- **構成管理**: Google Cloud・MotherDuckの共有設定・GitHubのマージ条件をTerraformで管理
- **権限の分離**: 外部に公開する受信サービスにはDBの認証情報を渡さない
- **共通CLI**: Mac・Cloud Run・開発環境で同じ`pdp`コマンドを使う（例: `pdp fitbit sync --from … --to …`で期間を指定して再取得）
- **依存関係**: `uv.lock`で固定してRenovateで更新し、開発コマンドは`just`に集約

## 検証

PRごとにCIでlint・型検査・テスト・コンテナの起動確認・Terraformの検証を実行します。テストは合成データとローカルのDuckDBで動き、本番の個人データや認証情報を使いません。


| 確かめていること           | テストでの結果                           |
| ------------------ | --------------------------------- |
| Fitbitの重複通知2件      | API取得・DB接続を各1回にまとめ、DBの確定後に2件ともACK |
| Screen Timeの2,001行 | INSERT 1回で保存（1行ずつの書き込みはテストで禁止）    |
| DBの確定応答が途切れた後の再送   | SQLiteに生データを残し、再送しても1件のまま            |
| 日本時間0時をまたぐ歩数       | 時間の比率で按分し、前後の日に割り当て               |


## ローカルで動かす

Python 3.13以降、[uv](https://docs.astral.sh/uv/)、[just](https://just.systems/)を使います（macOSは`brew install uv just`）。

```bash
just sync        # 依存関係をインストール
just pdp --help  # CLIのコマンド一覧

# 「検証」の表に対応するテスト
just test -q tests/integration/fitbit/test_fitbit_batch_pipeline.py \
  tests/integration/iphone_screen_time/test_screen_time_event_ingestion.py \
  tests/integration/test_screen_time_warehouse.py \
  tests/integration/test_dbt_models.py

just check       # lint・整形・型検査・全テスト（Bash・jqも使用）
```

ビルドは`just build`（wheel）と`just docker-build`（コンテナ）で行います。
