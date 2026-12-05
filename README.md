# Personal Data Platform

**睡眠・歩数・アプリ利用など、端末やサービスに分かれた生活の記録を、同じ日付で振り返るための個人データ基盤です。**

Fitbitの睡眠・歩数・心拍、iPhone／Macのアプリ利用、OwnTracksの位置情報を継続して集めます。たとえば、睡眠を終えた日を基準に、睡眠時間とその日の歩数・アプリ利用時間を比較できます。[分析クエリ例](docs/analytics/queries.md)

個人で継続運用するため、費用と保守の手間を抑えながら、通信障害のあとも保存を再開できる構成にしています。

[全体構成](#全体構成) · [設計判断](#設計判断) · [運用構成](#運用構成) · [ローカルで確認](#ローカルで確認)

## 全体構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/architecture-dark.png">
  <img src="docs/platform/architecture.png" alt="全体構成。Mac上の独立した2つの収集経路と、Google Cloud上のOwnTracks・Fitbitの取り込みから、MotherDuckでの保存・分析まで。Cloud SchedulerはFitbitの取り込みを30分ごと、日次照合を毎日04:10 JSTに起動する">
</picture>

Macに同期されたiPhoneの利用記録とMac自身の利用記録は、macOSのBiomeから読み取ります。読み取りにはフルディスクアクセスを使い、端末IDの疑似化鍵とDBの認証情報はKeychainで管理します。[iPhoneの取得仕様](docs/sources/iphone-screen-time/acquisition.md)・[Macの取得仕様](docs/sources/mac-screen-time/acquisition.md)

| 取得元 | 保存と再試行 |
| --- | --- |
| iPhone／Mac Screen Time | ソース別のSQLiteに送信状態を、ファイルに送信待ちデータを保持します。再接続後は同じ内容を再送し、MotherDuckへの書き込み確定後に送信状態の更新とファイル削除を行います。全履歴の正本はMotherDuckです。 |
| OwnTracks | Cloud Run上のFastAPIが位置情報を受け、必要な項目をCloud Storageに保存します。保存完了通知で取り込みを起動し、保存済みデータとDBの記録を照合して欠落を補修できます。 |
| Fitbit | Google HealthのWebhookは更新通知を届けます。通知をPub/Subにため、対象範囲をAPIで完全に取得できたときに更新します。再試行時はAPIから取り直します。 |

OwnTracksとFitbitの取り込み処理は、DBへの保存が確定してからPub/Subの配信を完了扱いにします。[保存と再試行の設計](docs/platform/architecture.md#保存と再試行)

日次照合ではFitbitの直近2完了日を再取得し、OwnTracksの未取り込みを補修します。Screen Timeは必要なテーブルとビューの参照可否を検査します。[日次照合の実装](src/personal_data_platform/daily/job.py)

## 設計判断

**鮮度と費用のバランスを取る。** Fitbitは30分ごとの処理に切り替え、通知で指定された重複区間をまとめます。処理時間に加えて通常0〜30分の待ち時間を許容し、API取得とDB接続をまとめています。Cloud Runは最小インスタンス数を0に設定しています。統合テストでは、重複通知2件をAPI呼び出し・DB接続各1回で処理し、保存確定後に両方の通知を完了扱いにすることを確認できます。[Fitbit取得仕様](docs/sources/fitbit/acquisition.md)・[バッチのテスト](tests/integration/fitbit/test_fitbit_batch_pipeline.py#L65)

**排他の範囲を絞る。** 同じ期間を置き換えるFitbitには、API取得から保存確定まで期限付きロックを設け、古い取得結果による上書きを防ぎます。OwnTracksは同じ端末・内容から同じIDを作り、Screen TimeはMac側でソースごとに排他するため、Fitbitのロック中もそれぞれの取り込みを進められます。型付きデータへの変換と書き込みSQLは取得元ごとに持ち、新しい取得元も共通のDB接続・トランザクション処理を使えます。[並行取り込みのテスト](tests/integration/owntracks/test_owntracks_service.py#L171)

**分析結果の意味を保つ。** MotherDuckは、ChatGPTから公式の接続機能（MCP）で読み取り専用のSQL分析ができ、ローカルのDuckDBで同じ集計SQLを検証できるため採用しました。提供元の記録は基礎テーブルに保持し、日別集計はdbtのビューで定義します。日本時間の日付で比較できるようにし、アプリ利用時間の観測分と推定分、欠測（`NULL`）と記録されたゼロを区別します。[データモデル](docs/platform/data-model.md)・[ChatGPTとの接続](docs/analytics/chatgpt-mcp.md)

## 運用構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/operations-dark.png">
  <img src="docs/platform/operations.png" alt="運用構成。クラウドのリリースとMacの手動更新、およびそれぞれで異常に気づいてからログを調べ、再実行・再取得・再送で復旧する流れ">
</picture>

- **リリースと切り戻し。** PRではPython・コンテナ・Terraformを検証し、Cloud Runにはダイジェストで固定したDockerイメージを反映します。切り戻し時は現行のDBスキーマとFitbitの通知形式に対応する版を選びます。[デプロイ](.github/workflows/terraform-deploy.yml)・[マージ条件](infra/github/README.md)
- **分析ビューの更新。** 集計ビューは参照時に最新の基礎データを読むため、dbtの定義適用を日次ジョブからデプロイに移しました。定義が変わったときにビューを作成・検証し、成功した版を記録します。[運用手順](docs/platform/operations.md#deploy)
- **異常の確認と復旧。** クラウドではキューの滞留や日次成功通知の途絶を手掛かりに、ログで失敗箇所を確認して復旧します。MacではコレクターのログとSQLiteで送信状態を確認し、再開時に同じ待機ファイルを再送します。[停止と復旧の手順](docs/platform/operations.md#停止と復旧)

## ローカルで確認

Python 3.13以降、[uv](https://docs.astral.sh/uv/)、[just](https://just.systems/)が必要です。macOSでは`brew install uv just`でuvとjustを導入できます。

```bash
just sync
just pdp --help
just test -q tests/integration/test_dbt_models.py tests/integration/test_screen_time_warehouse.py
```

テストはローカルのDuckDBとサンプルデータを使います。たとえば、日本時間の23:59から2分間の100歩を日ごとに50歩ずつ按分する例や、DBの確定応答が途切れた後に同じ利用記録を再送しても1件に保たれる例を確認できます。[日次集計のテスト](tests/integration/test_dbt_models.py)・[再送のテスト](tests/integration/test_screen_time_warehouse.py)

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
