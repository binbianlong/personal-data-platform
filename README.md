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

## 技術選定

| 判断 | 理由 |
| --- | --- |
| BigQueryも検討し、MotherDuckを継続 | 当時のChatGPT環境で直接分析できることを優先。公式MCPで読み取り専用接続。 |
| AWSも検討し、Google Cloudを継続 | Cloud Runの最小インスタンス数を0に設定。Cloud Storageは米国対象リージョンの無料枠と操作数を考慮。 |
| Cloud TasksからPub/Subへ移行 | Fitbitの通知を30分ごとに集約。通常0〜30分の起動待ちを許容し、API取得とDB接続をまとめる。 |
| dbtの日次実行をデプロイへ移行 | ビューは参照時に最新データを集計。定義変更時に作成・検証。 |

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
