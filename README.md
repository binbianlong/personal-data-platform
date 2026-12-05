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

## 再送と復旧

**DBで保存が確定してから、配信や送信待ちを完了扱いにします。**

| 取得元 | 復旧方法 |
| --- | --- |
| iPhone／Mac Screen Time | Macから直接保存。送信状態はSQLiteに保持し、未確定のファイルを再送。 |
| OwnTracks | Cloud Storageの位置ログから再取り込み。端末と内容から作るIDで二重登録を防止。 |
| Fitbit | Google Health APIで対象期間を再取得。期限付きロック内で、完全に取得できた範囲を更新。 |

## 改善の検証結果

| 対象 | 結果 |
| --- | --- |
| Fitbitの通知集約 | **重複通知2件 → API呼び出し・DB接続各1回**（合成データの統合テスト） |
| Fitbitの日次補修 | **7日 → 直近2完了日**。古い欠落は期間指定で補修。 |
| Screen Timeの一括書き込み | **20,001行を0.656秒**（移行時のMotherDuck事前検証、単一INSERT） |

## 運用構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/operations-dark.png">
  <img src="docs/platform/operations.png" alt="クラウドとMacのリリース手順、異常の検知、ログの確認、再実行・再取得・再送による復旧。">
</picture>

## ローカルで確認

前提はPython 3.13以降、uv、just。macOSでは `brew install uv just`。

テストは合成データとローカルのDuckDBを使います。

```bash
just sync
just pdp --help
just test -q tests/integration/test_dbt_models.py \
  tests/integration/test_screen_time_warehouse.py
```

- **全体の検証** `just check`（Bash・jqも使用）
- **ビルド** `just build`、`just docker-build`
