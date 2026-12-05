# Personal Data Platform

**端末やサービスに分かれた行動・健康データを集め、日々の生活を振り返るための個人データ基盤です。**

iPhone・Macのアプリ利用時間、OwnTracksの位置情報、Fitbitの歩数・睡眠・心拍などを自動収集します。
たとえば、起床日ごとに睡眠時間・その日の歩数・アプリ利用時間を並べて比較できます。

## システム構成

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/platform/architecture-dark.png">
  <img src="docs/platform/architecture.png" alt="Screen TimeはMacで収集し、OwnTracksとFitbitはGoogle Cloudで取り込む。MotherDuckに保存し、SQLやChatGPTで分析する構成図">
</picture>

## 技術選定

| 用途 | 技術 | 選定理由 |
| --- | --- | --- |
| 収集・取り込み | Python 3.13 / FastAPI / SQLite | Mac上の収集処理とクラウド上の受信APIをPythonで実装し、Macの送信状態はSQLiteに保持します。 |
| クラウド実行 | Cloud Run / Pub/Sub / Cloud Storage | Cloud Runは0台まで縮小できる設定です。Fitbitの通知はPub/Subにため、30分ごとにまとめて実行回数を抑えます。 |
| 保存・分析 | DuckDB / MotherDuck / dbt | 分析用のSQLはDuckDBでローカル検証できます。MotherDuck公式の接続機能（MCP）を使い、ChatGPTからも読み取り専用で分析できます。 |
| デプロイ・検証 | Docker / Terraform / GitHub Actions | 受信・取り込み・日次ジョブで共通のコンテナを使い、インフラの設定をコードで管理します。PRではPython・コンテナ・Terraformを検証します。 |

## 設計の工夫

- **中断や再送に備える**。DBへの保存が確定してから取り込みを完了扱いにします。OwnTracksは端末と受信内容から決まるIDで重複を防ぎ、保存した受信データから再取り込みできます。Fitbitは対象範囲をAPIで完全に取得できた場合にだけ履歴を更新します。
- **記録の意味を保つ**。提供元の記録を基礎テーブルに保存し、日本時間の日別集計をdbtのビューで定義します。アプリ利用時間の観測分と推定分を区別し、欠測は`NULL`で扱います。
- **取得元を追加しやすくする**。取得・変換・保存する項目はソースごとに分け、DB接続とトランザクション管理は共通化しています。

## ローカルで確認

Python 3.13以降と[uv](https://docs.astral.sh/uv/)、[just](https://just.systems/)が必要です。macOSでは`brew install uv just`でuvとjustを導入できます。

```bash
just sync
just pdp --help
just test -q tests/integration/test_dbt_models.py
```

このテストは実データやクラウド認証を使わず、サンプルデータで日付をまたぐ集計や端末間の重複を検証します。
ドキュメントの`pdp`コマンドを直接実行する場合は、先に`source .venv/bin/activate`を実行します。

### 検証・ビルド

全体の検証は`just check`です。workflowのテストにはBashとjqも必要です。

```bash
just build
just docker-build
docker run --rm personal-data-platform:dev --help
```

## ソースコードとドキュメント

| 内容 | 参照先 |
| --- | --- |
| ソース別の収集・取り込み | [sources/](src/personal_data_platform/sources/) |
| 分析用のSQLとテスト | [dbt/](dbt/)・[tests/](tests/)・[分析クエリ例](docs/analytics/queries.md) |
| インフラと運用 | [infra/](infra/)・[ドキュメント一覧](docs/README.md)・[マージ条件](infra/github/README.md) |
