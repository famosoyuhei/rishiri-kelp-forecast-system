# Cloudflare Slice 2: 地点ストアをD1へ移行 — 設計・手順書

関連: [docs/cloudflare_delivery_migration_design.md](cloudflare_delivery_migration_design.md) §4 Slice 2,
[docs/cloudflare_slice1_pages_setup.md](cloudflare_slice1_pages_setup.md)（Slice 1、Pages静的配信）。

本スライスはPRのドラフトとしてのみ提出され、**マージされていない**。マージしても
ユーザーへの提供は変わらない — 下記フラグは既定でOFFであり、実際にD1へ切り替える
かどうかはYuheiが別途判断する。

## 0. 前提の検証（着手時に実施済み）

- main HEAD: `4e7d29b4e16fd3fe3232c861c33ac20273689b52`（PR #35マージ後、タスクプロンプトの記述と一致）
- オープン中のPR: #20・#21のみ（無関係、触っていない）
- start.pyの行番号（§1参照）: 実際のコードと照合済み、ずれなし

## 1. 現行挙動の調査（確認済み、ファイル:行番号付き）

| 対象 | 場所 | 挙動 |
|---|---|---|
| `GET /api/spots` | `start.py:2347-2370` `get_spots()` | CSVを`csv.DictReader`で読み、`{name,lat,lon,town,district,buraku}`の配列をそのまま返す。失敗時は`{error,message,status}`+503 |
| `GET /spots` | `start.py:3070-3073` `get_spots_legacy()` | `get_spots()`をPython関数として直接呼び出すだけ（HTTPリダイレクトではない） |
| `GET /api/integration/spots/sheets` | `start.py:2373-2416+` | pandasでCSVを読み、Sheets同期用の行（`master_key`・`spot_type`等を付加）を生成して返す。`.github/workflows/rishiri-sheets-sync.yml`が1日2回（`40 7 * * *`・`35 18 * * *`、確認済み）pullする |
| `POST /add` | `start.py:3093-3158` `add_spot()` | 下記2.で詳述 |
| `POST /delete` | `start.py:3160-3274` `delete_spot()` | 下記5.で詳述 |
| `all_spots_array.js`生成 | `start.py:464-500` `sync_js_array_file()` | CSVから`const hoshibaSpots = [...]`形式のJSを生成しローカルディスクに書く。呼び出し元は`sync_all_files_from_csv()`(`start.py:503-529`)で、現状これを呼ぶのは`add_spot()`/`delete_spot()`のみ |
| フロントの実際の取得経路 | `kelp_drying_map.html:29` | `<script src="all_spots_array.js?v=20251010"></script>`が**主経路**。`fetch('/api/spots')`(`kelp_drying_map.html:3897-3902`)は`hoshibaSpots`未定義時の**フォールバックのみ** |
| `/add`呼び出し元 | `kelp_drying_map.html:4286` | 相対パス`fetch('/add', {...})` |
| `/delete`呼び出し元 | `kelp_drying_map.html:4326` | 相対パス`fetch('/delete', {...})` |
| CSV列定義 | `hoshiba_spots.csv` | ヘッダー`name,lat,lon,town,district,buraku`、**334行**（331 `H_`＋2 `A_`＋1 `R_`）、`name`重複ゼロ（確認済み） |
| Renderのディスク | `render.yaml` | `disk:`ブロックなし（確認済み）→ `/add`/`/delete`のCSV書き込みは次回デプロイで消える（本スライスが解決する根本問題） |

### 1.1 `/add`の入力・バリデーション・副作用（`start.py:3093-3158`）

1. JSON `{lat, lon, town, district, buraku}`を受け取る
2. `validate_terrain_for_spot(lat, lon)`（`start.py:349-354`）: `45.0<=lat<=45.3 and 141.1<=lon<=141.4`。範囲外は400
3. `generate_spot_name(lat, lon)`（`start.py:343-347`）で名前生成 — **重要な発見、下記参照**
4. `_sanitize_csv_field()`（`start.py:3085-3090`）: `\r`除去・`\n`→半角スペース・`\x00`除去・100文字切り詰め
5. CSVに同名が存在すれば `{"status":"error","message":"同じ座標の干場が既に存在します"}` を返すが、**jsonify()にステータスコードを渡していないため実際はHTTP 200**（`start.py:3131`、直接実行して確認済み）
6. 新規追加 → CSV書き込み → `sync_all_files_from_csv()`でKML/JS再生成 → 200または207

#### `generate_spot_name()`の実装と既存データの不一致（確認済み、未修正の既存Render側事象）

`start.py:343-347`:
```python
def generate_spot_name(lat, lon):
    lat_str = f"{int(lat * 10000):04d}"
    lon_str = f"{int(lon * 10000):04d}"
    return f"H_{lat_str}_{lon_str}"
```

CLAUDE.mdの地点命名規則は「北緯/東経の**小数部分**4桁」だが、このコードは小数部分を
取り出さず `int(lat*10000)` をそのまま使っている。利尻島の有効範囲（lat 45.0〜45.3）
では `int(lat*10000)` は常に6桁になる。

**直接実行して確認**（本タスクで実施、推測ではない）:
- 実データ `lat=45.1021947` → このコードは `H_451021_1412473` を生成するが、CSV上の実際の名前は `H_1021_2473`
- ランダム2000件＋境界値（lat∈{45.0,45.3}, lon∈{141.1,141.4}）でも全て6桁形式になることを確認
- CSV全334行のうち6桁形式の名前は**ゼロ**（全て11文字=4桁形式）

つまり、現行の`generate_spot_name()`が実際に生成する名前が、コミット済みCSVに
一度も現れたことがない。最も整合的な説明は、「Renderの`/add`書き込みは次回デプロイ
で消える」という本スライスが解決しようとしている根本問題そのもの — 実際に
`/add`経由で追加された干場は一度もこのファイルに永続化されたことがなく、現在の
334行はすべて別経路（初期データ投入・手動キュレーション等、未確認）で作られている。

**本スライスでの扱い**: Render側（`start.py`）は一切変更しないため、このバグを
Render側で修正することはしない。Workers版`/add`（`functions/add.js`）は、
**現行コードが実際に行う挙動（6桁形式）をそのまま忠実に移植した**（Pythonの
`generate_spot_name()`を2005件のケースでJS版とバイト単位比較し完全一致を確認済み、
下記4.の検証参照）。Workers側だけ「正しい」4桁形式に修正することも検討したが、
それは推測に基づく独自の「修正」であり、RenderとWorkersで命名規則が分岐する
新たな不整合を生むため採用しなかった。

**影響の注意**: これまでこのバグはRenderのディスク消失により可視化されなかったが、
D1移行で書き込みが永続化されると、フラグON後に初めて誰かが`/add`を使った時点で
6桁形式の見慣れない地点名が実際にD1へ記録され、`all_spots_array.js`経由で全ユーザー
に見えるようになる。これはD1移行による新しい問題ではなく、既存のRender側の潜在バグが
初めて顕在化するものである。Yuheiの判断が必要なら、別スライスでの対応を推奨する
（`generate_spot_name()`の修正は必然的にRender側の変更を伴うため、本スライスの
制約「Render側の変更はしないこと」の範囲外）。

### 1.2 `/delete`の3条件制限（`start.py:3160-3274`）

詳細は下記5.で移植内容とともに記載。

## 2. D1スキーマとシード手順

### スキーマ

[`d1/migrations/0001_create_spots_table.sql`](../d1/migrations/0001_create_spots_table.sql):
CSVの6列（`name,lat,lon,town,district,buraku`）をそのまま列として持ち、
`name`をPRIMARY KEY（TEXT、CSV側で重複ゼロを確認済みなのでサロゲートキー不要）、
運用用に`created_at`/`updated_at`を追加。

### シード手順（Yuheiの手作業）

1. D1データベースを作成（Cloudflareダッシュボードまたは`wrangler d1 create <name>`。**本タスクでは実行していない**）
2. Pagesプロジェクトにバインド（下記7.参照）
3. マイグレーション適用:
   ```bash
   wrangler d1 execute <DATABASE_NAME> --remote --file=d1/migrations/0001_create_spots_table.sql
   ```
4. シード適用（[`d1/seed/0001_seed_spots_from_csv.sql`](../d1/seed/0001_seed_spots_from_csv.sql)、
   [`scripts/generate_d1_seed.py`](../scripts/generate_d1_seed.py)が`hoshiba_spots.csv`から
   決定的に生成した334件の`INSERT ... ON CONFLICT DO UPDATE`文。CSVが変わった場合は
   このスクリプトを再実行してシードを再生成できる):
   ```bash
   wrangler d1 execute <DATABASE_NAME> --remote --file=d1/seed/0001_seed_spots_from_csv.sql
   ```
5. 検証（下記6.参照）:
   ```bash
   wrangler d1 execute <DATABASE_NAME> --remote \
     --command "SELECT name, lat, lon, town, district, buraku FROM spots ORDER BY name" \
     --json > /tmp/d1_spots_dump.json
   python3 scripts/compare_d1_to_csv.py /tmp/d1_spots_dump.json
   ```

**未確認**: `wrangler d1 execute ... --json`の出力形式（result-setのリスト、各要素が
`results`配列を持つ）は、wrangler公式ドキュメントに基づく想定であり、本タスクでは
実際のCloudflareアクセスがないため実機で検証していない。[`scripts/compare_d1_to_csv.py`](../scripts/compare_d1_to_csv.py)
と[`scripts/export_d1_to_csv.py`](../scripts/export_d1_to_csv.py)はこの想定に基づく
パース処理を、CSV自身から作った模擬ダンプで単体検証済み（本物のwranglerダンプでは未検証）。
Yuheiが実際に実行して形式が異なる場合は、その差分を報告してほしい。

## 3. Workers移植と切替フラグ

### 切替フラグ

- Pagesプロジェクトの環境変数 `SPOTS_D1_ENABLED`（文字列`"true"`/未設定）。既定は**未設定＝OFF**
- さらにD1バインディング`SPOTS_DB`の有無もチェック（`functions/_shared/d1.js`の`spotsD1Enabled(env)`）
- どちらか一方でも満たされなければ、Slice 1と同じ`proxyToRender()`にフォールバック

### 実装ファイル

- `functions/_shared/d1.js` — D1アクセスヘルパー（`listSpots`/`getSpotByName`/`insertSpot`/`deleteSpotByName`/`renderSpotsArrayJs`）
- `functions/_shared/spots.js` — `generateSpotName`/`validateTerrainForSpot`/`sanitizeCsvField`（Pythonロジックの忠実な移植、下記4.で検証結果）
- `functions/_shared/redis.js` — Upstash REST経由でLINE登録・記録存在チェック（下記5.）
- `functions/api/spots.js` — `GET /api/spots`。特定パスのFunctionとして`functions/api/[[path]].js`（catch-all）より優先されることを期待した設計（**Cloudflareの文書化された挙動だが本タスクでは実機未検証**）
- `functions/all_spots_array.js.js` — `GET /all_spots_array.js`。フロントの主経路（`kelp_drying_map.html:29`）。ファイル名`<path>.js.js`はCloudflare Pages Functionsが`.js`で終わるURLパスを扱うための規約（公式ドキュメントに基づくが本タスクでは実機未検証）
- `functions/add.js` / `functions/delete.js` — 既存のRenderプロキシ実装にD1分岐を追加
- `cloudflare/_routes.json`（`scripts/build_pages_public.sh`が`public/_routes.json`へコピー）— `public/all_spots_array.js`という静的ファイルが存在する中で`/all_spots_array.js`をFunctionへ強制的に通すための設定。**この静的ファイル/Function間の優先順位の挙動も本タスクでは実機未検証**

### 未検証事項のまとめ（プレビューでの確認が必須）

1. `functions/api/spots.js`が`functions/api/[[path]].js`より本当に優先されるか
2. `cloudflare/_routes.json`の`include`設定で、`/all_spots_array.js`が静的ファイルではなく`functions/all_spots_array.js.js`を実際に通るか
3. `env.ASSETS.fetch(request)`が`functions/all_spots_array.js.js`からフラグOFF時に静的ファイルへ正しくフォールバックするか
4. `wrangler d1 execute --json`の実際の出力形式

いずれも「Cloudflareの一般に文書化された仕様に基づく設計」であり、本タスクでは
Cloudflareアクセスがないため実機検証していない。プレビューで確認し、想定と異なれば
別途報告・修正が必要。

## 4. 検証: JS移植の正確性

`generateSpotName()`・`validateTerrainForSpot()`・`sanitizeCsvField()`・gzip+base64
デコード・CSV列パースの5つについて、対応するPythonコードと**1行ずつ突き合わせて確認**した
（本タスクのセッション内で実行、ファイルはリポジトリに残していない一時検証スクリプト）:

- `generateSpotName()`: Pythonの`generate_spot_name()`をランダム2000件＋境界値4件、
  実データ1件の計2005件で実行し、JS版の出力とバイト単位で完全一致を確認
- gzip+base64デコード: Pythonの`gzip.compress()`+`base64.b64encode()`で作った
  フィクスチャを、Node.js（Cloudflare Workersと同じWeb Streams API `DecompressionStream`
  を実装している）でJS版のデコード関数にかけ、元のテキストと完全一致することを確認。
  後方互換フォールバック（圧縮されていない生CSV文字列をそのまま返す）も確認
- 記録CSVの列パース: `RECORD_COLUMNS`（`start.py:3276-3277`）で`name`が**列インデックス1**
  （`date`が0番目）であることを直接読んで確認し、列1を正しく参照することをテストで確認
  （当初の設計では列0と誤って想定していたが、直接読んで修正した）。引用符付きフィールド
  （カンマを含む値）でも列境界がずれないことも確認

## 5. `/delete`の再現（3条件制限）

`start.py:3160-3274`を直接読んで移植。`functions/delete.js`のコメントに詳細を記載:

| 条件 | Render実装 | Workers実装 | 差異 |
|---|---|---|---|
| 特別地点保護 | `start.py:3178-3189` | 同じ文言・同じ403 | なし |
| 記録存在チェック | `_load_records()`→Redis優先（`start.py:3206-3208`） | Upstash REST直読み | Redisエラー時は**フェイルクローズ**（例外が外側catchに伝播し500）— Python側も同条件の try/except を持たないため同じ挙動 |
| LINE登録チェック | `start.py:3213-3226`、bare except でスキップ | 同じくエラーを飲み込みfalseを返す（**フェイルオープン**、Pythonのコメント「安全側に倒してスキップ」をそのまま踏襲） | なし（意図的に同じ） |
| 編集ロック（edit_locks、5分間） | `start.py:3237-3256`、ローカルディスクのロックファイル | **未実装** | 下記参照 |

### edit_locksを実装しなかった理由

Cloudflare Pages Functionsはエッジの複数ロケーションで動作し、リクエスト間で共有される
ローカルディスクを持たない。Renderのように単一プロセスのファイルシステムにロックファイルを
書く方式は再現できない。D1を使ったロックテーブルで代替することも考えられるが、
これは本スライスのタスク範囲外の新しい設計要素であり、D1スキーマの一部として実装すると
決定事項として重くなりすぎると判断し、見送った。

リスク: D1モードでの同時`/delete`リクエストが単純に両方進行する可能性がある
（ただし元のedit_locksはこの`/delete`自体の同時実行制御ではなく、別の「編集」フローが
書くロックを`/delete`側がチェックするものであり、その「編集」フロー自体は本タスクの
調査対象外＝未確認。したがって、そもそも`/delete`同士の競合に対してRenderが現状
どこまで保護しているかも未確認）。

### KML再生成について

`sync_kml_file()`（`start.py`、`sync_all_files_from_csv()`経由）はD1モードでは
**呼び出さない**。D1モードの`/add`・`/delete`のレスポンスは`sync_status.kml: false`
を返し、Render版のレスポンス形状と区別できるようにしている。
**`hoshiba_spots_named.kml`はD1モードでの地点追加・削除では更新されなくなる。**
別スライスでの対応を前提とする。

## 6. CSV/バッチ同期設計

`jobs/compute_forecast.py`の`load_spots()`はCSVを読む（D1を直接読まない）。
D1へ追加/削除された地点をバッチの計算対象に含めるための同期は、**手動エクスポート
手順**とした（自動化されたワークフローではない — 理由: wranglerの`--json`出力形式が
本タスクでは実機未検証であり、検証されていない変換ロジックをCIで自動実行するより、
Yuheiが都度結果を確認できる手動手順の方が安全と判断した）:

1. `wrangler d1 execute <DATABASE_NAME> --remote --command "SELECT ... FROM spots ORDER BY name" --json > /tmp/d1_spots_dump.json`
2. `python3 scripts/export_d1_to_csv.py /tmp/d1_spots_dump.json`（`hoshiba_spots.csv`を
   D1の内容で上書き。行の並び順が名前のアルファベット順に変わる点に注意 — 内容は
   変わらないことをCSV自身のラウンドトリップで確認済み）
3. `git diff hoshiba_spots.csv`でレビュー → コミット・push（mainへ直接 or PR経由）
4. Renderの既存自動デプロイが新しいCSVを反映 → 次回`compute_forecast.py`実行で
   新規/削除地点が計算対象に反映される

### `GET /api/integration/spots/sheets`の扱い

本スライスでは**変更しない**。Render上でCSVを読む実装のまま残す
（`start.py:2373-2416+`）。D1でのみ追加された地点は、上記の手動エクスポート手順で
CSVへ反映するまでこのエンドポイント（および1日2回動く
`.github/workflows/rishiri-sheets-sync.yml`）には現れない。これは放置ではなく、
明示的に許容する陳腐化ウィンドウとして文書化する。

## 7. Yuheiの手作業手順まとめ

1. Cloudflareダッシュボードで D1データベースを作成
2. Pagesプロジェクト（`rishiri-kelp-forecast-system`）の設定でD1バインディングを追加
   （バインディング変数名: `SPOTS_DB`、作成したデータベースを選択）
3. 上記2.の手順でマイグレーション＋シードを適用
4. 上記2.の手順で`compare_d1_to_csv.py`により件数・内容の完全一致を確認
5. Pagesプロジェクトの環境変数に`SPOTS_D1_ENABLED`は**まだ設定しない**（既定OFFのまま）
6. プレビューデプロイで、`SPOTS_D1_ENABLED=true`をプレビュー環境のみに設定し、
   下記8.の検証チェックリストを実施
7. 問題なければ本番環境変数にも`SPOTS_D1_ENABLED=true`を設定（この判断はYuhei自身が行う。
   本PRのマージ自体はこのフラグを変更しない）
8. 必要であれば、Upstash Redisの認証情報をPagesプロジェクトのシークレットとして登録
   （`UPSTASH_REDIS_REST_URL`・`UPSTASH_REDIS_REST_TOKEN`。値はRenderの環境変数と
   同じUpstashプロジェクトのものを使うが、Cloudflare Pages側には別途登録が必要 —
   Renderの環境変数は自動的には共有されない）

## 8. 検証チェックリスト

- [ ] プレビュー環境で地図が表示され、地点数が334のまま変わらないこと
- [ ] `SPOTS_D1_ENABLED=true`のプレビューで`GET /api/spots`がD1から334件を返すこと
- [ ] 同プレビューで`/add`→`/delete`の往復が正常に完了すること（追加→一覧に反映→削除→一覧から消える）
- [ ] `SPOTS_D1_ENABLED`未設定の環境で`/add`・`/delete`・`/api/spots`がSlice 1と同じ
      Renderプロキシ挙動のままであること（本PRが何も壊していないことの確認）
- [ ] `GET /api/spots`のD1版とRender版で、同じ334地点の内容が一致すること
- [ ] `/all_spots_array.js`が実際にFunction経由で動的に生成されていること
      （静的ファイルではなく）を、D1に一時的にテスト地点を追加して確認
- [ ] pytest: 新規失敗ゼロ（下記9.参照）

## 9. pytestベースライン

mainブランチで全スイートを実行し、ベースラインを記録した上で、本ブランチでも
同じスイートを実行して新規失敗ゼロであることを確認する（結果はPR本文に記載）。
