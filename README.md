# Personal Data Platform

**分散した生活データを継続して集め、ChatGPTから自然言語で横断分析する個人データ基盤です。**

Fitbitの睡眠・歩数・心拍、iPhone／Macのアプリ利用、OwnTracksの位置情報を統合します。個人で継続運用するため、Fitbitの通知はまとめて処理し、障害時は取得元ごとに再取得・再送・再取り込みできる構成にしました。

**分析例** 「先週の睡眠時間・歩数・iPhoneの利用時間を、起床日ごとに表にして。」

日本時間の起床日で記録をそろえ、MotherDuckの読み取り専用共有を通じて分析します。[SQL例](docs/analytics/queries.md)・[ChatGPT接続](docs/analytics/chatgpt-mcp.md)

| 収集・実行 | 保存・分析 | 開発・運用 |
| --- | --- | --- |
| Python 3.13、FastAPI、Cloud Run、Pub/Sub | SQLite、Cloud Storage、DuckDB／MotherDuck、dbt | Docker、Terraform、GitHub Actions、uv、just |

[全体構成](#全体構成) · [設計判断](#設計判断) · [改善の検証結果](#改善の検証結果) · [運用構成](#運用構成) · [ローカルで確認](#ローカルで確認)

## 全体構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/architecture-dark.png">
  <img src="docs/platform/architecture.png" alt="全体構成。Mac上の独立した2つの収集経路と、Google Cloud上のOwnTracks・Fitbitの取り込みから、MotherDuckでの保存・分析まで。Cloud SchedulerはFitbitの取り込みを30分ごと、日次照合を毎日04:10 JSTに起動する">
</picture>

Macに同期されたiPhoneの利用記録とMac自身の利用記録は、macOSのBiomeから個別に収集します。Cloud SchedulerはFitbitの取り込みと日次照合を起動します。日次照合はFitbitの再取得、OwnTracksの欠落補修、Screen Timeのテーブル・ビュー検査を行います。[全体の仕様](docs/platform/architecture.md)・[日次照合の実装](src/personal_data_platform/daily/job.py)

## 設計判断

**保存先は、日常の分析方法から選ぶ。** Google Cloudとの統合性からBigQueryも検討しました。設計当時に使っていたChatGPT環境で直接分析できることを優先し、公式MCPがあるMotherDuckを継続しました。分析アカウントに読み取り専用共有を付与し、dbtの集計SQLはローカルのDuckDBでも検証します。[構成の選定理由](docs/platform/architecture.md)・[分析モデル](dbt/models/)

**個人利用の容量と実行頻度に合わせる。** Cloud RunのHTTPサービスで受信・取り込みを分け、日次照合は独立したJobで実行します。サービスの最小インスタンス数は0です。AWSも候補に入れ、Cloud Storage Standardの無料枠（米国の対象リージョン合算で5 GB-month）と読み書きの操作数を判断材料にしました。現在は `us-west1` を使い、Cloud Runからの外向き通信量も計測できるようにしています。[Cloud Storageの無料枠](https://cloud.google.com/storage/pricing)・[通信量の計測方法](docs/platform/operations.md#処理別ネットワーク計測)

**Fitbitの鮮度と取り込み負荷を釣り合わせる。** 当初は通知の受領記録をCloud Storageに書き、Cloud Tasksへ登録していました。Pub/Subに通知を保持する構成へ移行し、取り込みは30分ごとの一括取得に統一しました。通常0〜30分の起動待ちを受け入れ、重複する取得範囲とDB接続をまとめます。OwnTracksはオブジェクトの保存完了通知で取り込み、日次照合でも未取り込みを補修します。[Fitbit取得仕様](docs/sources/fitbit/acquisition.md)・[OwnTracks取得仕様](docs/sources/owntracks/acquisition.md)

### 取得元ごとの復旧

| 取得元 | 現在の保存と復旧 |
| --- | --- |
| iPhone／Mac Screen Time | Cloud Storage経由の取り込みを、MacからMotherDuckへ直接送る構成に変更しました。SQLiteに送信状態を記録し、DB確定まで送信待ちファイルを保持します。通信が途切れた場合は同じファイルを再送します。 |
| OwnTracks | Cloud Storageに保存した位置ログから再取り込みします。端末と内容から同じIDを作り、再配信や並行した取り込みでも二重登録を防ぎます。 |
| Fitbit | 対象期間をGoogle Health APIから取り直し、完全に取得できた範囲を更新します。取得から保存までの期限付きロックで、古い取得結果による上書きを防ぎます。 |

Pub/Subの配信完了やMacの送信済み記録は、DB確定を確認してから行います。以前の共通DBロックはFitbitの取得・保存に限定し、ほかの取得元は個別の重複防止で並行して進められるようにしました。接続とトランザクションの処理を共通化し、型付きデータへの変換と書き込みSQLは取得元ごとに持ちます。[保存と再試行の設計](docs/platform/architecture.md#保存と再試行)・[並行取り込みのテスト](tests/integration/owntracks/test_owntracks_service.py#L171)

## 改善の検証結果

| 変更 | 検証結果・比較の条件 |
| --- | --- |
| Fitbitの通知を集約 | 合成データの統合テストで、重複通知2件をAPI呼び出し・DB接続各1回で処理し、DB確定後に両方を完了扱いにしました。[集約テスト](tests/integration/fitbit/test_fitbit_batch_pipeline.py#L65) |
| 日次の再取得範囲を絞る | Fitbitの自動補修を7日から直近2完了日に短縮しました（`b41f94c`）。より古い欠落は期間指定で補修できます。[復旧手順](docs/sources/fitbit/operations.md#停止と復旧) |
| Screen Timeを一括INSERT | 行単位の送信を列配列の一括送信に変更し、現行の回帰テストで合成2,001行のINSERT発行1回を確認しました。移行時の実MotherDuck事前検証では、20,001行の単一INSERTに **0.656秒** かかりました（検証記録 `a9bf4f4b`）。[一括書き込みのテスト](tests/integration/iphone_screen_time/test_screen_time_event_ingestion.py#L121) |

## 運用構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/operations-dark.png">
  <img src="docs/platform/operations.png" alt="運用構成。クラウドのリリースとMacの手動更新、およびそれぞれで異常に気づいてからログを調べ、再実行・再取得・再送で復旧する流れ">
</picture>

- **リリースと切り戻し。** GitHub Actionsは短期認証（Workload Identity Federation）でGoogle Cloudに接続し、Terraformでイメージのダイジェストを指定して反映します。切り戻し時は現行のDBスキーマ・通知形式と互換性のある版を選びます。MacとCloud Runは共通の `pdp` CLIを使います。[デプロイ](.github/workflows/terraform-deploy.yml)・[マージ条件](infra/github/README.md)
- **集計の定義が変わったときに反映。** dbtで分析用ビューを基礎テーブルから分け、定義の反映を日次ジョブからデプロイに移しました。参照時に最新データを読み、欠測と記録されたゼロ、アプリ利用時間の観測分と推定分を区別します。[データモデル](docs/platform/data-model.md)・[運用手順](docs/platform/operations.md#deploy)
- **監視とデータ補修を分ける。** Cloud Monitoringの滞留通知、Healthchecksの日次成功通知の途絶、Macのローカルログが調査の手掛かりです。原因を確認したあと、処理に応じて再実行・再取得・再取り込みを行います。[停止と復旧の手順](docs/platform/operations.md#停止と復旧)

## ローカルで確認

Python 3.13以降、[uv](https://docs.astral.sh/uv/)、[just](https://just.systems/)が必要です。macOSでは`brew install uv just`でuvとjustを導入できます。

```bash
just sync
just pdp --help
just test -q tests/integration/test_dbt_models.py tests/integration/test_screen_time_warehouse.py
```

合成データとローカルのDuckDBで、日付をまたぐ歩数の按分と、DBの確定応答が途切れた後の再送を検証できます。依存関係は `uv.lock` に固定し、開発コマンドは `just` にまとめています。[日次集計のテスト](tests/integration/test_dbt_models.py)・[再送のテスト](tests/integration/test_screen_time_warehouse.py)

### 検証・ビルド

全体の検証は`just check`です。ワークフローのテストにはBashとjqも必要です。ドキュメントの`pdp`を直接実行する場合は、先に`source .venv/bin/activate`を実行します。

```bash
just build
just docker-build
docker run --rm personal-data-platform:dev --help
```

## ソースコードとドキュメント

| 内容 | 参照先 |
| --- | --- |
| 収集・保存 | [ソース別の取得・変換](src/personal_data_platform/sources/)・[共通のDB処理](src/personal_data_platform/storage/) |
| 分析・検証 | [dbtモデル](dbt/models/)・[テスト](tests/) |
| インフラ・運用 | [Terraform](infra/)・[GitHub Actions](.github/workflows/)・[ドキュメント一覧](docs/README.md) |
