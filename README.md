# Personal Data Platform

**分散した生活データを集め、ChatGPTで横断分析する個人データ基盤。**

- **収集** Fitbitの睡眠・歩数・心拍、iPhone／Macのアプリ利用、OwnTracksの位置情報
- **分析例** 「先週の睡眠時間・歩数・iPhoneの利用時間を、起床日ごとに表にして。」
- **主な技術** Python 3.13、FastAPI、DuckDB、MotherDuck、dbt、Google Cloud、Terraform、GitHub Actions

## 全体構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/architecture-dark.png">
  <img src="docs/platform/architecture.png" alt="MacでのScreen Time収集と、Google CloudでのFitbit・OwnTracks取り込み。Cloud Schedulerが定期処理を起動し、MotherDuckに保存してSQLやChatGPTで分析する。">
</picture>

## 設計判断

比較した選択肢と、採用の決め手・受け入れたトレードオフです。いずれも現在の構成です。

| 判断 | 比較対象 | 決め手 | 受け入れたこと |
| --- | --- | --- | --- |
| 分析DBに**MotherDuck** | BigQuery | 普段使うChatGPTから公式連携で直接分析できる。設計時点ではBigQueryを同じ環境から使えなかった | Google Cloudとの統合（権限・請求の一元化）は得られない |
| 実行基盤に**Cloud Run** | AWS、Cloudflare Workers | 常駐サーバーなしでPythonのコンテナを動かせる。Cloud Storageは米国の対象リージョンなら5GBまで常時無料。WorkersはCPU時間とメモリの上限が小さく、データ処理に向かない | MotherDuckとはクラウドが分かれるため、同じ米国西部に置いても通信費を無料とみなさず計測する |
| 言語に**Python** | Go | DuckDB・dbt・データ変換のライブラリとの親和性 | 実行速度はGoに劣るが、処理の大半は外部API・DBの応答待ちで影響が小さい |
| **Pub/Sub**で受信と保存を分離 | Cloud Tasks（初期設計） | 通知を最大7日間保持でき、DBや処理側が止まっても受信を続けられる。Fitbitはまとめて処理でき、OwnTracksはCloud Storageを繰り返し一覧せずに取り込める | 同じ通知が複数回届きうるため、保存処理を冪等にする |
| Fitbitの通知を**30分ごとに集約** | 通知ごとに即時処理 | 重なる取得範囲とDB接続をまとめ、API・DBへの往復を減らす | 反映まで通常0〜30分待つ |
| 生データの保存を**ソースごとに決める** | Cloud Storage・Cloudflare R2・Macでの一律保存 | 容量だけでなく取得料金・操作回数・データの発生場所で比較し、APIで再取得できるデータは保存しない | 復旧手順がソースごとに異なり、Screen Timeは送信済みの分を再生できない |
| dbtの定義を**デプロイ時だけ適用** | 日次ジョブで毎日実行 | ビューは参照時に最新データを読むため、定義が変わったときだけ作り直せばよい | 切り戻し時はビュー定義の再適用を手動で行う |

## 改善の経緯

運用しながら、遅い処理を直し、不要になった構成や処理を削ってきました。

| 対象 | 変更前 | 変更後 |
| --- | --- | --- |
| Screen Timeの書き込み | 1行ずつINSERTし、移行後最初の取り込み（iPhone分）に**16分15秒** | 列ごとの配列を1文で送信。本番とは別のMotherDuck環境で**20,001行を0.656秒**（INSERT単体の計測） |
| Fitbitの通知処理 | 通知ごとにCloud Storageへ受領記録を書き、Cloud Tasksで個別に処理 | Pub/Subにためてまとめて取得。本番の1回で**通知34件をAPI取得5範囲**に集約（移行直後、当時は1時間ごと） |
| 生データの保存 | 全ソースの生データを1か所に保存（Backblaze B2、のちにCloud Storage） | Cloud StorageはOwnTracksだけ。FitbitはAPIで再取得し、Screen TimeはMacで送信待ちを保持 |
| DB内の運用テーブル | **12個**（取り込み台帳・ジョブ履歴など） | **2個**（Fitbitのロックとマイグレーション履歴）。実行履歴はJSONログ、送信状態はMacのSQLiteへ |
| 監視 | 警報13件・ログ指標5件 | **警報3件**（ジョブ失敗・通知の滞留・受信エラー）と日次成功の外部監視 |
| Fitbitの日次補修 | 直近7日を毎日再取得 | 直近2日だけを再取得し、古い欠落は期間指定で補修 |

Screen Timeの2つの数値は計測条件が異なるため、倍率では比較していません。

## データの整合性と復旧

| 想定した障害 | 対策 |
| --- | --- |
| Webhookの取りこぼし | 日次ジョブがキューとは独立に照合。Fitbitは直近2日を再取得し、OwnTracksはCloud StorageとDBを突き合わせる |
| 通知の重複・再配信 | 端末と内容から決まるIDでのUPSERTや、取得範囲ごとの置き換えで、何度保存しても結果が変わらないようにする（冪等） |
| DBの確定応答の消失 | 接続を捨てて後続を止め、同じ内容を再送する。冪等なので二重に登録されない |
| 並行処理による上書き | Fitbitは期限付きロックの所有者と期限を条件に書き込み、古い取得結果を反映しない |
| APIの途中失敗 | 完全に取得できた範囲だけを置き換え、失敗時は既存のデータを消さない |

- DBへの保存が**確定してから**、Pub/SubのACKやMacの送信済み記録を更新する
- 監視（気づく）と補修（直す）を分ける。警報やHealthchecksで異常に気づき、ログで原因を確かめてから再実行・再取得・再送する

## 運用

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/operations-dark.png">
  <img src="docs/platform/operations.png" alt="クラウドとMacのリリース手順、異常の検知、ログの確認、再実行・再取得・再送による復旧。">
</picture>

- **デプロイ**: GitHub ActionsがWorkload Identity Federationで鍵ファイルなしにGoogle Cloudへ接続し、Terraformでイメージのdigestを指定して反映
- **構成管理**: Google Cloud・MotherDuckの共有設定・GitHubのマージ条件をTerraformで管理
- **権限の分離**: 外部に公開する受信サービスにはDBの認証情報を渡さない
- **共通CLI**: Mac・Cloud Run・開発環境で同じ`pdp`コマンドを使う（例: `pdp fitbit sync --from … --to …`で期間を指定して再取得）
- **依存関係**: `uv.lock`で固定してRenovateで更新し、開発コマンドは`just`に集約

## 検証

PRごとにCIでlint・型検査・テスト・コンテナの起動確認・Terraformの検証を実行します。テストは合成データとローカルのDuckDBで動き、本番の個人データや認証情報を使いません。

| 確かめていること | テストでの結果 |
| --- | --- |
| Fitbitの重複通知2件 | API取得・DB接続を各1回にまとめ、DBの確定後に2件ともACK |
| Screen Timeの2,001行 | INSERT 1回で保存（1行ずつの書き込みはテストで禁止） |
| DBの確定応答が途切れた後の再送 | 送信待ちファイルを残し、再送しても1件のまま |
| 日本時間0時をまたぐ歩数 | 時間の比率で按分し、前後の日に割り当て |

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
