# じゃらん全国クーポン監視（高還元型・初期版）

宿泊料金監視とはCompose、データベース、スケジュール、障害範囲を分離したクーポン専用プロジェクトです。料金監視から一方向に宿IDマスターを取り込み、各宿の公開クーポン一覧を直列で一巡します。全国新着一覧の先頭ページも補助監視し、そこに現れた宿を宿マスターへ補完します。

## 初期版の検知条件

次の条件を**すべて**満たす新しいCOU IDだけを通知します。

- 割引額が2,000円以上
- 割引額 ÷ 最低利用金額が50%以上
- 割引額と最低利用金額を一覧と詳細ページの両方で確認できる
- 詳細ページでも同じCOU IDを確認できる

最低利用金額は `amount`（金額確認済み）、`none`（制限なしと明記）、`unknown`（不明）に分けて保存します。`none` と `unknown` は初期版の通知対象外です。高額割引型、制限なし型、過去との異常値比較も初期版には含めません。

同じCOU IDが複数宿にあってもクーポンは1件、宿との関連は複数件として保存し、通知はCOU IDごとに1回です。別COU IDなら名称や金額が同じでも別件です。

宿別一覧にキャンペーンID（CAM）だけが載っている場合は、公開キャンペーンページで割引額と最低利用額を照合します。一致する個別ID（COU）が一意に決まれば、その宿に紐づけます。特定できないカードは `unresolved_campaigns` に理由とともに記録し、次の巡回で再確認します。未解決件数は `status` に表示されます。

個別IDを特定できない掲載には、CAM・宿ID・掲載名・割引額の組を代替キーとして使います。巡回中も `docker compose run --rm --no-deps coupon-watcher python -m app.cli campaigns` で一覧を確認できます。高還元通知には、引き続き詳細で確認済みのCOU IDが必要です。

## 保存する状態

専用SQLiteをDockerボリュームに永続化します。

- `hotels`: クーポン側の宿マスター
- `crawl_cycles`: 全国一巡の開始・完了・成功数・失敗数
- `cycle_hotels`: 各宿の未確認、実行中、再試行待ち、成功、失敗と試行回数
- `coupons`: 発見した全COU IDと金額、最低利用額、期間、詳細確認状態
- `coupon_hotels`: クーポンと対象宿の多対多関連
- `notifications`: 通知待ち、送信済み、送信失敗と再試行時刻

停止時に実行中だった宿は次回起動時に再試行待ちへ戻ります。成功後にだけ次の宿へ進むため、中断後も未完了地点から再開できます。HTTP 429、401、403、robots.txtで拒否されたパスでは取得を停止し、回避操作はしません。

## 初回セットアップ

```sh
cp .env.example .env
docker compose build
docker compose run --rm coupon-watcher python -m app.cli init-db
```

`.env` の `COUPON_NTFY_TOPIC` に既存のクーポン専用トピックを設定します。空欄のままならDB保存とログだけを行い、候補は通知待ちのまま保持します。

### 料金監視の宿マスターを取り込む

料金監視側のPostgreSQLは読み取りだけに使い、CSVストリームでクーポン側へ一方向に取り込みます。料金監視のComposeがあるフォルダを `PRICE_PROJECT` に指定してください。

```sh
PRICE_PROJECT="/path/to/jalan-price-watcher"
set -o pipefail
docker compose --project-directory "$PRICE_PROJECT" -f "$PRICE_PROJECT/docker-compose.yml" \
  exec -T db psql -X -v ON_ERROR_STOP=1 -U jalan -d jalan \
  -c "COPY (SELECT hotel_id, name, hotel_url, prefecture, area FROM hotels WHERE active) TO STDOUT WITH CSV HEADER" \
  | docker compose run --rm -T coupon-watcher python -m app.cli import-hotels -
```

手元のCSVを使う場合は、`hotel_id,name,hotel_url,prefecture,area` のヘッダーで保存し、次を実行します。

```sh
docker compose run --rm coupon-watcher python -m app.cli import-hotels /app/hotels.csv
```

## 確認して起動

```sh
docker compose run --rm coupon-watcher python -m unittest discover -s tests -v
docker compose run --rm coupon-watcher python -m app.cli status
docker compose run --rm coupon-watcher python -m app.cli scan hotels --limit 1
docker compose run --rm coupon-watcher python -m app.cli scan new
docker compose run --rm coupon-watcher python -m app.cli test-ntfy
docker compose up -d
docker compose logs --tail=100 -f coupon-watcher
```

`scan hotels --limit 1` は宿マスターの次の1宿だけ、`scan new` は全国新着一覧の先頭ページだけを確認します。手動巡回も同じ永続状態を使うので、同じCOU IDを重複通知しません。

## 進捗確認

```sh
docker compose run --rm coupon-watcher python -m app.cli status
```

出力の `cycle_counts` で `pending`、`retry_wait`、`succeeded`、`failed` を確認できます。`cycle.status` が `completed` なら、登録済み宿マスターの一巡が終了しています。全国一覧だけの確認は全国一巡とは数えません。

## アクセスと利用条件

2026年11月9日時点で、じゃらんの公開robots.txtは今回使う `/yad.../coupon/`、`/jalancponsum/`、`/uw/uwp7800/uww7830.do` を明示的には拒否していません。ただし、これは自動取得の包括的な許諾を意味しません。公開ページだけを対象にし、ログイン、クーポン獲得、アクセス制限の回避、並列取得は行いません。

既定値は1コンテナ・直列・3〜5秒間隔です。実運用前と運用中に最新の利用規約、robots.txt、応答状況を確認し、サイト運営者の案内が優先されます。クーポンは対象プラン、宿泊日、先着数などの条件もあるため、通知は利用保証ではなく「高還元候補」です。

- [全国クーポン一覧](https://www.jalan.net/jalancponsum/zenkoku/)
- [クーポン利用案内](https://www.jalan.net/jalan/doc/howto/coupon_help.html)
- [robots.txt](https://www.jalan.net/robots.txt)
