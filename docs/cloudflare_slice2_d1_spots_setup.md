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

#### 書き込み専用の一時停止フラグ `SPOTS_D1_WRITES_ENABLED`（2026-12-21追加）

**読み取り（`GET /api/spots`・`GET /all_spots_array.js`）とは独立に、D1への
書き込み（`/add`・`/delete`）だけを一時停止できるフラグ。** 下記「ブロッカー②」
節で説明する理由により、読み取りだけを先にD1へ移行し、書き込みは一時停止する、
という段階的な移行を可能にするために追加した（`functions/_shared/d1.js`の
`spotsD1WritesEnabled(env)`）。

> **2026-12-23修正: 「書き込みはRenderのCSVパイプラインに留める」という表現は
> 不正確だったため訂正。** `SPOTS_D1_ENABLED=true`かつ`SPOTS_D1_WRITES_ENABLED`が
> 未設定のとき、`functions/add.js`・`functions/delete.js`は**Renderへ無言で
> プロキシするのではなく、503（`restriction_type: "d1_writes_paused"`）を
> 直接返す**（両ファイルの該当コード参照）。つまりこのフラグが未設定の間は
> 「書き込みはRender側で処理される」のではなく「書き込みそのものが止まる」
> （エンドユーザー視点では/addも/deleteも使えなくなる）。本節時点でこの
> フラグを設定する予定がない（本PRはD1書き込みを一切有効化しない）ことに
> 変わりはないが、将来これを設定する判断をする際は、「Renderへのフォール
> バックだから安全」ではなく「書き込み機能そのものが停止する」という
> 前提で検討すること。

- Pagesプロジェクトの環境変数 `SPOTS_D1_WRITES_ENABLED`（文字列`"true"`/未設定）。
  既定は**未設定＝書き込み停止側**
- `spotsD1Enabled(env)`がfalse（＝読み取り自体がOFF）の場合は、この変数の値に
  関わらず常にfalse（`spotsD1WritesEnabled()`の定義上、読み取りが前提条件）
- `functions/add.js`・`functions/delete.js`はこのフラグだけを参照する。
  `functions/api/spots.js`・`functions/all_spots_array.js.js`（読み取り系）は
  従来どおり`spotsD1Enabled(env)`のみを参照し、このフラグの影響を一切受けない
- **現時点ではこのフラグを本番・プレビューいずれにも設定しない**（`SPOTS_D1_ENABLED`
  自体が本PR時点でまだ本番OFFのため、書き込み専用フラグを先に検討する段階ではない。
  将来`SPOTS_D1_ENABLED=true`を本番投入する際、書き込みも同時にD1へ移すか、
  下記「ブロッカー②」の整合性設計が完成するまで読み取りのみに留めるかは、
  Yuhei自身が判断する）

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
| 記録存在チェック | `_load_records()`→Redis優先（`start.py:3206-3208`） | Upstash REST直読み | Redisエラー時は**フェイルクローズ**（例外が外側catchに伝播し500）— Python側も同条件の try/except を持たないため同じ挙動。加えて2026-12-21修正（Astraレビュー・ブロッカー①）: gzip展開に失敗した値を無条件に「旧CSV」として信用していたフォールバックに構造検証（`validateLegacyRecordsCsv()`、`RECORD_COLUMNS`の9列ヘッダー＋各行の列数を確認）を追加し、破損データを「記録0件」と誤認しない設計に変更した |
| LINE登録チェック | `start.py:3213-3226`、bare except でスキップ（**フェイルオープン**、Pythonのコメント「安全側に倒してスキップ」） | 2026-12-21修正（修正2、ユーザー指示によりRenderの挙動から意図的に分岐）: Upstash取得・JSON解析に失敗した場合は例外を投げて外側catchに伝播させ500で削除をブロックする、**フェイルクローズ**に変更した | **意図的な差異** — Render側（`start.py`）は現状フェイルオープンのまま変更していない。この分岐はPython側へは移植しない（別途指示があるまでRender側は現状維持） |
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

### ブロッカー②: D1書き込みとRender CSVの整合性（設計メモ、未実装）

> **本節は設計メモであり、実装は行っていない**（2026-12-21のAstraレビュー対応で
> ユーザーから明示的に指示された範囲）。本節が述べる仕組みはすべて**次段階の
> タスク**であり、`SPOTS_D1_WRITES_ENABLED`（上記「書き込み専用の一時停止
> フラグ」節参照）が既定でOFFである限り、本PRはこの問題を一切引き起こさない。

#### 問題

D1（`spots`テーブル）とRenderの`hoshiba_spots.csv`（4ファイル同期・KML再生成・
Google Sheets連携の正規データ源、`start.py`全体がこのCSVを単一の真実源として
前提にしている）は**独立したストア**であり、自動的な双方向同期がない。現状唯一の
同期経路は上記6.の**手動エクスポート手順**（D1→CSV、一方向、Yuheiが手動実行）。

もし`SPOTS_D1_WRITES_ENABLED=true`かつ`SPOTS_D1_ENABLED=true`を本番投入すると、
D1モードの`/add`・`/delete`がCSV側と無言で乖離し始める:

- D1に追加された地点がCSVに反映されない → KML・Google Sheets・
  `jobs/compute_forecast.py`の`load_spots()`（CSVを読む、D1を直接読まない）の
  計算対象から漏れる
- D1から削除された地点がCSVに残り続ける → 同様に計算・KML・Sheetsに
  古い地点が残り続ける
- 手動エクスポート手順を実行するたびに、その時点のD1内容でCSVが**上書き**
  されるため、実行タイミング次第でCSV側の最新状態（Render側で直接編集された
  場合など、通常は起こらないはずだが）を失う可能性もゼロではない

この乖離は**読み取り専用のエンドポイント**（`GET /api/spots`・
`GET /all_spots_array.js`）には影響しない — D1の内容をそのまま正しく返すだけ
なので、読み取りをD1へ先行移行すること自体に問題はない。これが
`SPOTS_D1_WRITES_ENABLED`を独立したフラグとして切り出した理由。

#### `/record`（乾燥記録）側の整合性について

本PRのスコープ（地点ストアの`/add`・`/delete`）とは別に、乾燥記録
（`hoshiba_records.csv`、Upstashの`hoshiba_records:csv`キー）側の整合性も
将来のD1移行時に同様の問題を抱える可能性がある。ただし記録は地点とは異なる
ライフサイクルを持つ（地点が存在する限り記録は追記され続ける、地点名が主キー）
ため、以下は**現時点での暫定的な論点整理**であり、本格的な設計はD1移行の
次段階で改めて行う:

- 記録もD1化する場合、地点テーブルとの外部キー整合性（D1側で削除された地点の
  記録をどう扱うか）を新たに設計する必要がある
- 現状の記録チェック（本PRのFix 1・Fix 2が扱う`functions/_shared/redis.js`の
  `recordsCsvTextOrThrow`・`isSpotLineSubscribed`）はUpstash Redisを直接読む
  設計のため、記録データ自体をD1化してもこのチェックロジックとは独立に
  移行できる可能性がある（要検証、未着手）

#### D1・CSVの同期方式・正本の決定と開放の前提条件（2026-12-23追加、Astra必須残条件対応）

> **本節も設計メモであり、実装は行っていない。** `SPOTS_D1_WRITES_ENABLED`が
> 既定でOFFである限り、ここで述べる問題は一切発生しない。以下は
> `SPOTS_D1_WRITES_ENABLED=true`を**将来**投入する判断のために、地点データの
> 全読み書き経路を洗い出し、「どちらが正本か」と「開放前に満たすべき前提」を
> 明記するもの。

##### 地点データの読み書き経路一覧（洗い出し）

**書き込み系:**

| # | 経路 | 書き込み先 | 備考 |
|---|------|-----------|------|
| W1 | Cloudflare Pages Functions `/add`・`/delete`（`functions/add.js`・`functions/delete.js`） | D1（`SPOTS_D1_WRITES_ENABLED=true`時） | 本スライスで新設。これが唯一のD1書き込み経路 |
| W2 | Renderの`/add`・`/delete`（`start.py:3093-3274`） | `hoshiba_spots.csv`（+ KML・JS再生成） | **Slice 1以前からの既存経路。本PRでは一切無効化していない** |
| W3 | 手動エクスポート`scripts/export_d1_to_csv.py` | `hoshiba_spots.csv`（D1の内容で上書き） | D1→CSV、一方向。上記6.参照 |

**読み取り系（参考・直接は本節の対象外）:**

| # | 経路 | 読み取り元 |
|---|------|-----------|
| R1 | Pages `GET /api/spots`・`GET /all_spots_array.js` | D1（`SPOTS_D1_ENABLED=true`時） |
| R2 | Renderの地点一覧・KML配信 | `hoshiba_spots.csv` |
| R3 | `/record`（Render、`start.py:4265-4274`、`add_record()`） | `hoshiba_spots.csv`（`pd.read_csv(CSV_FILE)`で地点存在チェック） |
| R4 | Google Sheets連携（`GET /api/integration/spots/sheets`・`.github/workflows/rishiri-sheets-sync.yml`） | `hoshiba_spots.csv` |

**W2が今も生きていることの確認（重要）**: `render.yaml`はRender自身が
`start.py`のFlaskアプリを引き続きホストし続ける設定のままであり、
`drying_map()`（`start.py:743`、`/`・`/mobile`で配信）がメインUIを配信し
続けている。フロントエンドの`/add`・`/delete`呼び出しは**相対パス**
（`kelp_drying_map.html:4286,4326`の`fetch('/add', ...)`・
`fetch('/delete', ...)`）であるため、**ユーザーがCloudflare Pagesの
ドメインではなくRenderの`https://rishiri-kelp-forecast-system.onrender.com`
を直接開いた場合、その`/add`・`/delete`はPages Functionsではなく
Render自身のFlaskルート（W2）に届き、D1を一切経由せず`hoshiba_spots.csv`へ
直接書き込まれる**。これはブックマーク・検索エンジンのキャッシュ・
旧リンク経由で容易に起こり得る。

##### 正本（Single Source of Truth）の決定

**`SPOTS_D1_WRITES_ENABLED=true`を投入した時点から、地点データの正本はD1と
する。** 理由: 上記「想定する恒久対応の方向性」のいずれの案（自動エクスポート
or ミラーリング）も未実装であり、D1とCSVの間に自動的な双方向同期が存在しない
以上、「最新の書き込みを常に正しく反映している方」以外を正本と呼ぶことはできず、
それはW1（D1直接書き込み）である。

この決定の帰結として明記する:

- **`hoshiba_spots.csv`は、D1書き込み開放後は正本ではなく、「手動エクスポート
  （W3）で作られる、ロールバック・KML/Sheets同期専用の派生成果物」という
  位置づけに変わる。** 手動エクスポートを実行するたびにD1の内容で上書き
  される（上記6.の手順2）ため、CSV側を正として編集・復元してはならない
  （万一CSVを直接編集しても、次のエクスポートで上書きされ消える）
- R2（Render配信のKML等）・R4（Google Sheets）は、手動エクスポートが実行
  されるまでの間、D1の最新状態より**陳腐化する**。これは本PRのスコープ外の
  話ではなく、上記「`GET /api/integration/spots/sheets`の扱い」節で既に
  「許容する陳腐化ウィンドウ」として文書化済みの内容と同じもの — ここでは
  それがD1書き込み開放後も変わらず続くことを再確認するのみ

##### 開放の前提条件（新規・必須）

**`SPOTS_D1_WRITES_ENABLED=true`を投入する前に、W2（Renderの`/add`・
`/delete`への直接書き込み経路）を停止しておくこと。** W2を止めないまま
D1書き込みを開放すると、Pagesドメイン経由の書き込み（D1へ）とRenderドメイン
経由の書き込み（CSVへ、D1を経由しない）が**互いに見えないまま両方発生し得る**
状態になり、上記「問題」節が前提とする「唯一の書き込み経路はD1」という
整理そのものが崩れる（この場合、手順3の集合差分すらD1↔CSVの乖離の全容を
説明できなくなる — W2経由の変更はD1に一切現れないため）。

停止の具体的な実現方法（**いずれも本タスクのスコープ外、未実装**）:

1. Renderの`/add`・`/delete`ルート自体を無効化する（例: 410固定レスポンスに
   差し替える）— `start.py`本体の改修が必要。本一連のタスクはCloudflare側
   （Pages Functions・docs）のみを変更範囲としてきており、Render本番コードの
   変更はこれまで一度も行っていない
2. Renderドメインへの直接アクセス自体を塞ぐ（Cloudflareへの一本化、Renderの
   非公開化等）— インフラ構成の変更であり、Yuhei自身のインフラ判断が必要

**本PRはこの前提条件を満たす実装を一切含まない。** `SPOTS_D1_WRITES_ENABLED`を
実際に本番投入する判断をする際は、上記1か2のいずれかを先に実施し、実施した
ことを確認（例: Renderの`/add`・`/delete`へ直接POSTして410等が返ることを
`curl`で確認）してから行うこと。上記「7. Yuheiの手作業手順まとめ」の該当
手順にもこの前提を追記する。

##### `/record`の地点検証の乖離（2026-12-25実装済み、Astra必須残条件対応P0-1）

R3（`/record`、`start.py:4265-4274`）は地点の存在チェックに
**`hoshiba_spots.csv`を直接読む**（`pd.read_csv(CSV_FILE)`、D1を一切見ない）。
Renderのこのコード自体は本PRでも無変更のままである（Renderは変更しない
という本プロジェクトの標準方針どおり）。D1書き込み開放後・次の手動
エクスポートが実行されるまでの間、Renderの古いCSVを基準にした以下2つの
乖離が起き得た:

- **新規追加地点への記録が拒否される**: D1にのみ追加され、まだCSVへ
  エクスポートされていない地点に対して`/record`を呼ぶと、`name not in
  spots_df['name'].values`により400「干場 'X' は存在しません」が返る
  （正本であるD1には存在するにもかかわらず）
- **削除済み地点への記録が受理されてしまう**: D1から削除され、まだ
  CSVへエクスポートされていない地点は`hoshiba_spots.csv`に残り続けるため、
  `/record`はその地点への記録を正常に受理してしまう（正本であるD1には
  もはや存在しないにもかかわらず、孤児レコードが`hoshiba_records.csv`に
  作られる）

**実装した解決方針**: Render側（`start.py`）は変更せず、`functions/record.js`
が`SPOTS_D1_ENABLED=true`のときだけ、両方の乖離をPages側で個別に閉じる:

1. **削除済み地点のケース**: Renderへプロキシする"前"に`getSpotByName(env,
   name)`でD1の存在を確認し、D1が「存在しない」と言えば、Renderの応答を
   一切見ずにその場で400「干場 'X' は存在しません」を返す（Renderの
   古いCSVが何と言おうと、D1の判定が常に優先される）
2. **新規追加地点のケース**: D1がその地点の存在を確認した場合はRenderへ
   通常通りプロキシする。Renderがそれでも「干場 'X' は存在しません」と
   いう、このメッセージそのものを返してきた場合（D1では存在が確認済み
   なので、これはRenderのCSVがまだ追いついていないという意味でしか
   あり得ない）、`functions/_shared/redis.js`の`upsertRecordAndPersist()`
   がRenderを経由せず、専用のRedis HASH
   `hoshiba_records:d1_fallback_overlay`（以下「フォールバック記録」）へ
   1記録1フィールドで書き込む。Renderが全件上書きする`hoshiba_records:csv`
   には書き込まない（`start.py`の`add_record()`のupdate-or-append・
   `correction_reason`は新規行では常に空になるという挙動を含め忠実に
   再現。検証（`result`/`stop_cause`/`correction_reason`の妥当性）も、
   Renderがこのリクエストに対してその検証まで到達していないため、この
   フォールバック内で自前で行う）

D1への問い合わせが失敗した場合（インフラ障害等）は、どちらのケースも
fail-closedで500を返し、Renderへはプロキシしない（判定不能な状態で
通してしまうと、この修正が閉じようとしている乖離を再び開けることになる
ため）。`SPOTS_D1_ENABLED`がOFF（既定）のときは、この判定ロジック全体が
スキップされ、Slice 1時点と同じ無条件プロキシのままである。

**予報精度フィードバック**: フォールバック書き込みの時点では`start.py`の
`_record_forecast_feedback()`は動かない。下記の統合時にRenderの`/record`を
通すため、そこで実行される。

###### 同じ地点への同時操作

`/record`と`/delete`は、同じ地点についてRedisのロック（`lock:spot:<name>`、
120秒で失効）を取って順番に処理する。同時訂正で訂正回数が欠けることを防ぐ。
5秒待っても取れなければ409（`spot_busy`）を返す。
Upstashに接続できないとき、`/delete`は中止し、`/record`はロックなしで続行する。
Renderへ直接送られたリクエストとLINEの記録は、このロックの対象外。

###### 地点のない記録を残さない仕組み（削除済みの印）

ロックは失効や取得失敗があり、RenderとLINEは使わないため、これだけでは防げない。
Redisのハッシュ`spots:d1_deleted`（地点名 → `<ミリ秒>:<ID>`）で防ぐ。

1. `/delete`は、先に印を付け、**そのあとで**記録の有無を確認し、D1から削除する
2. 記録の保存は、Pages・Render・LINEのどれも「印がなければ保存」を1回の不可分な
   操作（Lua）で行う。印があれば保存せず、存在しない干場として断る

印より前に保存された記録は`/delete`が見つけて削除をやめ、印より後の保存は断られる。
処理の遅れや接続切れがあっても、この順序は崩れない。

- 印は削除後も残す。同じ地点を`/add`で追加し直すと外れる
- D1の削除結果が不明なまま終わると、地点があるのに印が残ることがある。120秒以上
  たってからPages経由で記録すると、D1を確認し直して自動で外れる。それまでRenderと
  LINEからの記録は断られる
- **D1へSQLで直接`INSERT`して地点を復元したときは、印を手で外す**:
  Upstashコンソールで`HDEL spots:d1_deleted <地点名>`。残すと記録が断られ続ける
- Render側は、Redisへ保存できずローカルにだけ残っていた記録も、地点が削除済みなら
  取り除き、内容をログ（`dropped a record of a deleted spot`）に残す

検証: `scripts/test_records_overlay_lifecycle.mjs`、`tests/test_records_deleted_spot.py`

###### フォールバック記録の読み取り・訂正・削除・統合

Renderはフォールバック記録を参照できない。`SPOTS_D1_ENABLED=true`の間は
Pages側が次のように補う。

| 操作 | 挙動 |
|---|---|
| `GET /record/<name>/<date>` | Renderの応答と比べ、`recorded_at`が新しい方を返す。Renderに記録がなく、フォールバック記録の有無も確認できないときは503（「記録なし」とは答えない） |
| `GET /api/records/recent` | Renderが認証を通した場合だけ、フォールバック記録を加えて返す |
| `DELETE /record/<name>/<date>` | Renderが認証を通した場合だけ、フォールバック記録も削除する |
| `POST /record` | 同じ地点・日付のフォールバック記録があり、地点がRenderのCSVに反映済みなら、先に元の記録をRenderへ移してから訂正として処理する |
| `POST /delete` | フォールバック記録があれば拒否する（値が壊れていても拒否する） |

`SPOTS_D1_ENABLED=true`なのに`SPOTS_DB`バインディングがないときは、上のどの操作も
Renderへ問い合わせず500（`d1_binding_missing`）を返す。
PagesにUpstashの設定（`UPSTASH_REDIS_REST_URL`・`UPSTASH_REDIS_REST_TOKEN`）が
ないときも、「記録なし」とは答えずエラーを返す（Renderに記録があれば、それは返す）。

統合・削除された元の行は`hoshiba_records:d1_fallback_overlay:archive`
（期限なし）に残る。

**統合手順（Yuheiの手作業。CSVエクスポートをRenderへデプロイするたびに実施）**:

1. `UPSTASH_REDIS_REST_URL`・`UPSTASH_REDIS_REST_TOKEN`を設定した端末で
   `node scripts/merge_records_overlay.mjs`を実行する（何も書き込まない）
2. 内容を確認し、`--apply`を付けて実行する。Pages経由の同時訂正とは地点ごとの
   ロックで排他されるが、Renderへ直接送られた訂正は対象外なので、記録の入力が
   少ない時間帯に行う。`spot_busy`は処理中の地点で、再実行すればよい
3. 残件0で終了コード0になる。`pending_csv_export`はRenderのCSVに地点がまだ
   ない記録で、エクスポート後に再実行する。地点自体が削除済みなら、管理者の
   `DELETE /record/<name>/<date>`で消す

統合するとRender側の`recorded_at`は統合時刻になり、`correction_count`は
引き継がれない（Renderの`/record`が受け付けないため）。元の値は上記の
archiveで確認できる。フォールバック記録は最後の書き込みから365日で失効する
ので、それまでに必ず統合すること。

検証: `scripts/test_records_overlay_lifecycle.mjs`、および
検証: `scripts/test_pages_functions_record.mjs`（8件）— 削除済み地点の
即時拒否・Render未呼び出し確認、D1 OFF時の無変更プロキシ確認、D1問い合わせ
失敗時のfail-closed確認、新規地点の記録が実際にUpstashへ永続化される
ことの確認（gzip+base64を実際に復号してCSV行の内容まで検証）、同じ
(name, date)への2回目の書き込みが追記ではなく更新になることの確認、
`correction_reason`が新規行では無視されるというRenderの既存挙動の忠実な
再現確認、フォールバックでも`VALID_RESULTS`等の検証が効くことの確認、
ステイル-CSV以外の理由でのRenderの400はそのまま透過することの確認。

##### スナップショット2枚の集合差分の限界（操作履歴は復元できない）

上記「切り戻し手順」が行う集合差分（ベースラインスナップショット vs.
現在のD1）は、**2時点の状態を比較して最終的な差分（追加・削除・更新のいずれか）
を特定できるのみ**であり、以下は復元できない:

- 同じ地点が書き込み有効期間中に**複数回操作された場合の操作順序**
  （例: 追加→削除→再追加、更新→更新）。差分は最終状態と初期状態の比較結果
  しか示さないため、中間状態や操作回数は分からない
- **誰が・いつ・何の目的でその操作を行ったか**という操作履歴そのもの。
  D1の`updated_at`列は直近の更新時刻は示すが、それ以前の更新履歴は上書きされて
  消えている（物理削除された行の履歴も同様に残らない）
- 複数回更新された地点について、**途中の値**（最終更新前の値）

このため、切り戻し手順の集合差分は「最終的に何が違うか」を特定する手段であり、
「何が起きたか」を完全に再構成する監査ログの代わりにはならない。これは
限界として受け入れた上での設計であり、本格的な操作履歴の記録（例:
変更ログテーブル）は本PRのスコープ外として別タスクに委ねる。

#### 想定する恒久対応の方向性（未実装・未着手）

1. D1の`/add`・`/delete`をトリガーに、Cloudflare Pages Functions側から
   GitHub Actions（`repository_dispatch`等）を叩き、CSV自動エクスポート
   ワークフローを起動する案 — wranglerの`--json`出力形式が本タスクでは
   実機未検証（上記3.「未検証事項のまとめ」参照）なため、まず手動手順を
   安定運用した上で自動化を検討すべき
2. 逆にCSVを正規データ源のまま維持し、D1を「読み取り専用キャッシュ」と
   位置づけて、Renderの`/add`・`/delete`成功時にD1へも書き込むミラーリング
   方式に倒す案 — こちらの方が「CSVが正規」という既存の前提を壊さずに済む
   ため、設計上はこちらが有力候補だが、Render側（Python）にD1書き込みコードを
   追加する必要があり、これも別タスクでの実装が必要

#### 切り戻し手順（2026-12-25改訂、Astra必須残条件対応P0-2/P0-3: 進行中処理の競合対策・復元手順とE2Eの整合）

> **なぜ書き換えたか（2026-12-21再々レビュー修正3時点の経緯）**: 旧版
> （修正3以前の6手順）の手順2は、D1の`created_at`/`updated_at`列を
> `updated_at >= '<有効化日時>'`で検索して書き込み有効期間中の乖離を
> 特定しようとしていたが、**これは追加された地点しか拾えず、削除された
> 地点を原理的に検出できない**。`functions/_shared/d1.js`の
> `deleteSpotByName()`は`DELETE FROM spots WHERE name = ?`という**物理
> 削除（物理的な行の除去）**を実行するため、削除された行はテーブルから
> 完全に消え、どんな`updated_at`条件のSELECTを投げても二度とヒットしない。
> この問題に対応するため、**書き込みを有効化する前にベースライン
> スナップショットを保存しておき**、切り戻し時はそのスナップショットと
> 現在のD1内容との**集合差分**（スナップショットにあって現在ないもの＝
> 削除、現在あってスナップショットにないもの＝追加）を取る方式に変更した。
>
> **なぜ再度改訂したか（2026-12-25、本節）**: 上記の集合差分方式そのものは
> 正しいが、2026-12-23版の手順には2つの欠陥が残っていた。
> 1. **手順2「環境変数の変更のみで即時反映される設計」という説明は
>    不正確**。Cloudflare Pages Functionsの環境変数はデプロイ単位で
>    固定されるバインディングであり、既に実行中（ディスパッチ済み）の
>    リクエストの実行中にその値が変わることはない。つまり、新規リクエスト
>    に対して503が返るようになったことを確認できても、**それより前に
>    ディスパッチされ、まだ実行中だったリクエストはそのまま走り続け、
>    503確認後に書き込みを完了させてしまう**ことがある。これに気づかず
>    直後の1回のスナップショットを「確定値」として扱うと、スナップショット
>    自体が破損する（詳細は新設の手順2b「進行中処理の収束確認」参照）
> 2. **手順4「乖離をCSV側へ反映する」が、手順3の「復元すべき誤操作」の
>    判断結果を一度もD1へ適用しないまま、いきなりエクスポートに進んで
>    いた**。これでは「正当な変更はそのまま・誤操作は復元」という判断の
>    結果がCSVに反映されず、誤って削除された地点はCSVにも欠落したまま
>    になる — 復元が実質的に機能しない（新設の手順3b・手順4がこれを
>    修正する）
> また、手順1の「D1は常にCSVをミラーしているはずなので直前のCSV自体を
> ベースラインとして使ってもよい」という代替手段、および手順3・6の
> 「いつ」乖離したかを報告するという記述も、いずれも実態と一致しない
> 誤った前提だったため、本改訂で撤回・訂正した（各該当箇所に理由を記載）。
> `scripts/test_d1_rollback_e2e.mjs`のe2e_01〜e2e_21が、本節の記述と
> 実際に一致する手順（baseline→write→収束確認→diff→**人による分類**→
> **D1への復元適用**→再スナップショット→CSVエクスポート→最終切替）を
> ローカルSQLiteで再現・検証している。

将来`SPOTS_D1_WRITES_ENABLED=true`を本番投入した後に問題が発覚した場合の
切り戻し手順（`scripts/test_d1_rollback_e2e.mjs`でローカルSQLiteにより
再現検証済み。実際のCloudflare D1・Pages上での実行そのものは未検証 —
Yuhei自身が初回実行時に本節の各手順を1つずつ確認しながら進めること）:

1. **（事前準備・書き込み有効化の"前"に実施）** `SPOTS_D1_WRITES_ENABLED=true`
   を本番投入する**前**に、D1の`spots`テーブルの全件スナップショットを
   必ず実際にD1から直接取得して保存しておく（`wrangler d1 execute <DB名>
   --remote --command "SELECT * FROM spots" --json >
   baseline_snapshot_<日時>.json`）。**2026-12-23版にあった「D1は常に
   CSVをミラーしているはずなので直前のhoshiba_spots.csv自体をベースライン
   として使ってもよい」という代替手段は、誤った前提として撤回する**:
   D1読み取りONの間であっても、Renderの`/add`・`/delete`への直接アクセス
   （上記「D1・CSVの同期方式・正本の決定と開放の前提条件」節のW2）が
   遮断されていなければ、RenderのCSVはD1を一切経由せず単独で変化し得る
   ため、「D1＝CSVの最新ミラー」という前提は保証されない。W2遮断の確認
   手順（下記「7. Yuheiの手作業手順まとめ」手順11）はあくまで**手順10
   （書き込み有効化）の直前**という一時点の話であり、それより前の任意の
   時点でCSVとD1が一致していたことの証明にはならない。ベースラインは
   必ずこの手順でD1から直接取得すること。このスナップショットが手順3の
   集合差分の基準になる。**このスナップショットを取らずに書き込みを
   有効化してしまった場合、手順3の集合差分はそもそも実行できない**
   （基準が存在しないため）ので、下記「7. Yuheiの手作業手順まとめ」で
   `SPOTS_D1_WRITES_ENABLED`をONにする前に必ずこのスナップショットを
   取得すること
2. 問題発覚後、Pagesプロジェクトの環境変数`SPOTS_D1_WRITES_ENABLED`を
   削除 or `false`相当（未設定）に戻す。`spotsD1Enabled(env)`は引き続き
   trueのままなので、本PRの修正3により`/add`・`/delete`はRenderへの
   無言プロキシではなく503を返すようになる設計である（旧版の「即座に
   Renderへのプロキシに戻る」という記述はこの修正3以前の挙動であり、
   現在は不正確）。実際に`curl -X POST .../add`等で503かつ
   `restriction_type: "d1_writes_paused"`が返ることを**実機で確認する**
   （Node側のテストが通ることだけでは実際のCloudflareルーティング上の
   反映を保証しないため。本節末尾「実ルーティング確認」参照）。
   **2026-12-25修正・重要**: この環境変数の変更が「新規リクエストに
   反映される」ことと、「変更前から実行中だったリクエストが即座に
   中断される」ことは別の話であり、後者は保証されない。詳細・対策は
   次の手順2b参照
2b. **（新設・進行中処理の収束確認、P0-2対応）** 手順2で503を確認
   しても、**その直後の1回のスナップショットをそのまま信用しない**。
   D1の`spots`テーブルに対して、一定の待ち時間を空けて**連続で2回以上**
   スナップショットを取得し、**内容が完全一致するまで**繰り返す。
   **待ち時間: 503を確認してから120秒以上待ち、その後に1回目を取得する。**
   根拠は次の2つの上限の合計（50秒）に余裕を加えたもの:
   - `/add`・`/delete`は、受付から20秒（`functions/_shared/d1.js`の
     `D1_WRITE_DEADLINE_MS`）を過ぎると、D1へ書き込まず503
     （`d1_write_deadline_exceeded`）を返す。`/delete`は停止フラグの判定から
     D1の`DELETE`までにロック待ち（最長5秒程度）とUpstashの読み取り3回
     （記録CSV・フォールバック記録・LINE登録）を行うため、この上限がないと遅延がそのまま書き込みの遅れになる。
     各読み取りにも5秒のタイムアウトがある
   - 発行済みのD1クエリは最長30秒（Cloudflare公式ドキュメント「D1 Limits」の
     Maximum SQL query duration）
   待たずに2回一致しただけでは収束の証明にならない。処理がUpstash待ちの間は
   D1の内容が変わらず、2回とも一致してしまうため。
   一致しなければ、その間に進行中だったリクエストが書き込みを完了
   させたということなので、両方のスナップショットを破棄して取り直す
   （「どちらかが正しいはず」と推測で片方を採用しない）。
   この手順をコードとして実装・テストしたものが
   `scripts/test_d1_rollback_e2e.mjs`の`confirmConvergedSnapshot()`
   （同ファイル内のe2e_17〜e2e_19で、素朴な1回限りのスナップショットが
   この競合で壊れること[e2e_17]、`confirmConvergedSnapshot()`がそれを
   検知して待ち合わせ、収束後の正しい状態を返すこと[e2e_18]、際限なく
   収束しない場合は「収束した」と偽らず失敗を報告すること[e2e_19]を
   それぞれ検証済み）。実際のCloudflare D1に対しても`listSpots(env)`
   経由でそのまま使える実装であり、テスト専用の再実装ではない。
   **なぜ`functions/add.js`・`functions/delete.js`自体へのコード変更
   ではなく、この外部からの収束確認という形にしたか**: 同一リクエスト内で
   書き込み直前に`spotsD1WritesEnabled(env)`を再チェックする案も検討したが、
   この関数は`env.SPOTS_D1_WRITES_ENABLED`という、デプロイ単位で固定される
   文字列バインディングを読むだけであり（`functions/_shared/d1.js:47-49`）、
   1つのリクエストが一度ディスパッチされた後にその値が変わることは
   原理的にない。つまり同一リクエスト内での再チェックは常に最初の
   チェックと同じ結果を返すだけの、何も防がないコードになるため、
   実装していない（`functions/add.js`・`functions/delete.js`の該当
   箇所にも同じ説明をコメントで残してある）。**この収束確認にも限界が
   ある**: フラグ変更前の旧デプロイが一部の拠点でまだ新規リクエストを
   受け付けている場合や、D1内部の待ち行列など上記の上限に含まれない遅延が
   ある場合（いずれも実環境では未検証）は、収束確認後にさらに書き込みが
   着地する可能性は理論上残る。この残存リスクへの対策は、待ち時間を
   実処理の想定より十分大きく取ることと、下記手順4の「D1への復元適用後」
   にもう一度収束確認を行い、復元直後に新たな乖離が発生していないかを
   再確認することで軽減する（完全な排除ではない、という境界をここに
   明記する）
3. 手順1のベースラインスナップショットと、手順2bで収束を確認した現在の
   D1の`spots`テーブル全件との**集合差分**を取る:
   - ベースラインに存在し、現在のD1に存在しない`name` → 書き込み有効期間中に
     **削除された**地点（`updated_at`検索では検出不可能だった事例。上記
     「なぜ書き換えたか」参照）
   - 現在のD1に存在し、ベースラインに存在しない`name` → 書き込み有効期間中に
     **追加された**地点
   - 両方に存在するが内容が異なる`name` → 書き込み有効期間中に**更新された**
     地点（この場合のみ従来の`updated_at`比較も補助的に使える。ただし
     `updated_at`が示すのは「直近の更新時刻」のみであり、書き込み有効
     期間中に複数回更新された場合の途中経過や、正確に「いつ」操作が
     行われたかの完全な時系列は、この集合差分からも`updated_at`からも
     再構成できない — 下記「スナップショット2枚の集合差分の限界」参照）
   **2026-12-25修正**: この手順で分かるのは「何が・どの種類（追加/削除/
   更新）で乖離したか」までであり、「いつ」操作が行われたかはこの手順
   からは分からない（旧版はこの点を曖昧にしており、手順6の報告内容にも
   誤って「いつ」を含めていた — 下記手順9で訂正）。これにより、何が・
   追加/削除/更新のどれとして乖離したのかの記録を残す。これを行わずに
   いきなり手順5のエクスポートへ進むと、後から原因調査ができなくなる
3b. **（新設）** 手順3で検出した追加・削除・更新それぞれについて、
   **正当な変更（そのまま残す）か、誤操作（復元する）かをYuhei自身が
   1件ずつ判断する**（`scripts/test_d1_rollback_e2e.mjs`の
   `classification`オブジェクト — `keepAdded`/`restoreAdded`/
   `keepRemoved`/`restoreRemoved`/`keepUpdated`/`restoreUpdated` —
   が、この判断結果をコード上どう表現し次の手順4で使うかの参考実装）
4. **（新設・2026-12-25修正の核心）手順3bで「復元する」と判断した項目を、
   エクスポートの"前"に必ずD1へ直接適用する**:
   - `restoreAdded`（誤って追加された地点）→ D1から`DELETE FROM spots
     WHERE name = ?`で削除し直す
     （先に`node scripts/merge_records_overlay.mjs`を実行し、その地点の
     フォールバック記録がないことを確認する。あれば記録の扱いを決めてから
     削除する。SQLでの直接削除には`/delete`の記録チェックが働かないため）
   - `restoreRemoved`（誤って削除された地点）→ 手順1のベースライン
     スナップショットの値で`INSERT INTO spots (...) VALUES (...)`し直す。
     続けてUpstashで`HDEL spots:d1_deleted <地点名>`を実行する（上記「地点のない
     記録を残さない仕組み」。外さないと、復元した地点の記録が断られ続ける）
   - `restoreUpdated`（誤って更新された地点）→ 手順1のベースライン
     スナップショットの値へ`UPDATE spots SET ... WHERE name = ?`で戻す
   適用後、D1を再スナップショットし、「ベースライン ∪ `keep*`の変更」と
   完全一致することを確認する（`scripts/test_d1_rollback_e2e.mjs`の
   `correctedSnapshot`・e2e_07〜e2e_13がこの一致を検証している）。
   **一致しない場合は中断し、手順3からやり直す**（不一致のままエクスポート
   に進んではならない）。2026-12-23版の手順にはこの手順が存在せず、
   手順3の判断結果が一度もD1へ反映されないまま次のエクスポートへ進んで
   いた — これが「手順書どおりに進めると誤って削除された地点がCSVにも
   欠落したままになる」という不整合の原因であり、本改訂の主目的
5. 手順4で復元適用・確認済みのD1の内容を、上記6.の手動エクスポート手順
   （`wrangler d1 execute` → `scripts/export_d1_to_csv.py`）でCSV側へ
   反映する。**エクスポート対象は必ず手順4適用後のD1（復元済み）であり、
   手順2bで収束確認した直後の「生の」D1ではない**。
   **2026-12-26修正・実装との表現統一**: 新しい行数が既存CSVの行数の
   **半分を下回る場合**（`新件数 < 旧件数 / 2`。ちょうど半分になる場合は
   拒否されない — 境界値の挙動を実装に合わせて正確に記載する。旧版の
   「半分以上減る場合」という表現は、ちょうど半分に減ったケースも拒否
   されるかのように読めてしまい、実装と一致していなかった）、同
   スクリプトは`--force`なしでは書き込みを拒否する
   （`scripts/export_d1_to_csv.py:109-115`、`scripts/test_d1_rollback_e2e.mjs`
   のe2e_20で拒否されること、e2e_21で通常の小規模な変更では`--force`
   なしでも成功することをそれぞれ確認済み）。この拒否が出た場合は
   `--force`で機械的に回避するのではなく、まず手順1〜4の手順自体に
   誤りがなかったかを再確認すること
6. 手動エクスポート実行後、`git diff hoshiba_spots.csv`で差分を必ず目視確認し、
   手順3・3bで確定した一覧（追加・削除・更新それぞれ、復元後の最終状態）と
   一致すること（意図しない地点の追加・削除が含まれていないこと）を
   確認してからコミットする
7. KML・Google Sheets連携は次回の定期ジョブ実行時に自動的に追いつく
   （KML: Renderの`sync_all_files_from_csv()`、Sheets:
   `.github/workflows/rishiri-sheets-sync.yml`の次回実行）。定期ジョブの
   実行間隔より早く反映させたい場合は手動トリガー（`gh workflow run`）も可。
   その上で`scripts/compare_d1_to_csv.py`（上記2.手順4.で使用したものと
   同一）を再実行してD1とCSVの件数・内容が完全一致することを確認する
7b. **残った削除済みの印を外す**（上記「地点のない記録を残さない仕組み」）。
   途中で失敗した`/delete`の印が、存在する地点に残っていることがある。残すと
   RenderとLINEからの記録が断られ続け、D1読み取りをOFFにすると自動でも外れない。
   必ず手順2の書き込み停止と待機のあと、手順8より前に行う:
   1. Upstashコンソールで`HKEYS spots:d1_deleted`を実行する
   2. 出た地点名のうち、手順7で一致を確認した`hoshiba_spots.csv`に**ある**ものだけ
      `HDEL spots:d1_deleted <地点名>`で外す
   3. CSVに**ない**地点（本当に削除された地点）の印は残す。外すと、遅れて届いた
      記録が地点のないまま保存される
8. **（新設）本スライス自体（Cloudflare D1経由の運用）を最終的に取りやめる
   場合は、先に「フォールバック記録の統合手順」を実施し、
   残件0（終了コード0）を確認してから、Pagesプロジェクトの環境変数`SPOTS_D1_ENABLED`を削除 or
   falseに戻す。その後、`GET /api/spots`へ実際にリクエストを送り、
   レスポンスがD1由来ではなくRender由来のデータになっていることを
   実機で確認する**（`functions/api/spots.js`は`spotsD1Enabled(env)`が
   falseになった時点で`proxyToRender()`へ無条件に委譲する実装であることは
   `scripts/test_d1_rollback_e2e.mjs`のe2e_16で検証済みだが、これも
   Node側のテストが通ることだけでは実際のCloudflareルーティング上の
   反映を保証しないため、実機確認が必要 — 手順2と同じ注意）
9. Yuheiへ「どの地点が・追加/削除/更新のどれとして乖離し・どう解消した
   （復元した／正当な変更として残した）か」を手順3・3bの確定一覧と
   ともに報告する（口頭・Slack等、形式は問わない）。**2026-12-25修正**:
   「いつ」操作が行われたかは上記手順3の通りこの手順では特定できない
   ため、報告内容からも除外する（旧版は誤って含めていた）。次に同じ
   問題が起きた際の原因調査・再発防止のため、この報告内容は何らかの
   形で残すことが望ましい（本リポジトリでは現時点で専用の記録先は
   未整備 — 将来の課題）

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
9. **`SPOTS_D1_WRITES_ENABLED`は上記7.で本番`SPOTS_D1_ENABLED=true`を投入した後も
   引き続き設定しない**（2026-12-23修正: 旧版は「既定で書き込みはRenderのCSV
   パイプラインに留まる」としていたが、これは不正確。実コードでは
   `SPOTS_D1_ENABLED=true`かつ`SPOTS_D1_WRITES_ENABLED`未設定のとき、
   `functions/add.js`・`functions/delete.js`は**Renderへのプロキシではなく
   503（`restriction_type: "d1_writes_paused"`）を直接返す** — つまり書き込み
   機能そのものが止まる、というのが正しい説明。上記「書き込み専用の一時停止
   フラグ」節の2026-12-23修正も参照）。
   上記「ブロッカー②: D1書き込みとRender CSVの整合性（設計メモ、未実装）」節の
   恒久対応（自動エクスポート or ミラーリング方式のいずれか）が実装・検証される
   までは、このフラグをONにしないこと。ONにする場合は、D1とCSVの乖離を
   許容できる運用（手動エクスポート手順を高頻度で回す等）を別途Yuhei自身が
   決定した上で行う
10. **上記9.を経て`SPOTS_D1_WRITES_ENABLED=true`を実際にONにする場合は、
    ONにする直前に必ずD1の`spots`テーブルの全件スナップショットを保存する**
    （上記「ブロッカー②」内の「切り戻し手順」手順1を参照。このスナップ
    ショットがないと、万一切り戻しが必要になった際に追加・削除・更新の
    どれが起きたかを特定できない — 特に削除は物理削除のため、
    スナップショットなしでは後から検出する手段が原理的に存在しない）
11. **（2026-12-23追加・必須前提条件）上記10.よりも前に、Renderの`/add`・
    `/delete`への直接書き込み経路（上記「D1・CSVの同期方式・正本の決定と
    開放の前提条件」節のW2）を停止しておくこと。** W2を止めないまま
    `SPOTS_D1_WRITES_ENABLED=true`を投入すると、Pages経由の書き込み（D1へ）と
    Render直接アクセス経由の書き込み（CSVへ、D1を経由しない）が同時に発生し
    得る状態になり、手順3の集合差分がD1↔CSVの乖離の全容を説明できなくなる
    （W2経由の変更はD1に一切現れないため）。停止方法（Renderの`/add`・
    `/delete`ルート自体の無効化、またはRenderドメインへの直接アクセス遮断）は
    いずれも本PRのスコープ外・未実装 — 同節参照。この前提を満たしたことを
    確認する（例: `curl -X POST https://rishiri-kelp-forecast-system
    .onrender.com/add`等で書き込みが成立しないことを確認する）までは、
    上記10.のスナップショット取得・書き込み有効化へ進んではならない
12. **（2026-12-23追加・2026-12-25解消）`/record`の地点検証
    （`start.py:4265-4274`）はD1書き込み開放後も`hoshiba_spots.csv`を直接
    読む実装のままであり、本PRではRender側のこのコード自体は変更していない
    が、`functions/record.js`がD1読み取りON時にPages側で個別にこの乖離を
    閉じる実装を追加済み。** 詳細・フォールバック記録の統合手順は同節「`/record`の地点検証の乖離（2026-12-25実装済み、Astra
    必須残条件対応P0-1）」参照。これにより、新規D1地点への記録拒否・
    削除済みD1地点への記録受理のいずれも、Yuhei自身の運用判断を待たずに
    解消されている

## 8. 検証チェックリスト

> **重要（2026-12-21、再レビュー修正4・任意指摘「Preview書き込み禁止の明記」）:
> 以下のチェックリストのうち、実際に`/add`・`/delete`へPOSTしてPreview環境へ
> 書き込みを行う項目（往復テスト系の項目）は、本タスク一連の自動化セッション
> （Claude Codeによる作業）が自ら実行することを今後も禁止する。** この禁止は
> 今回限りの運用上の制約ではなく、本ドキュメントに記載する以上の継続的な方針
> として明記するもの: Cloudflare Previewは本番と同じUpstash
> Redis・（将来的には同じ/類似の）D1リソースに接続される可能性があり、
> 自動化セッションが実データへ書き込みを行うことは、たとえPreview環境であっても
> 意図しない本番データ汚染のリスクを伴う。これらの項目は**Yuhei自身が手動で**
> 実施・確認する（自動化セッションはローカルNode/pytestテストでの検証に留める）。

- [ ] プレビュー環境で地図が表示され、地点数が334のまま変わらないこと（Yuhei確認）
- [ ] `SPOTS_D1_ENABLED=true`のプレビューで`GET /api/spots`がD1から334件を返すこと
      （読み取りのみ、Yuhei確認）
- [ ] 同プレビューで`/add`→`/delete`の往復が正常に完了すること（追加→一覧に反映→削除→一覧から消える）
      — **書き込みを伴うため、自動化セッションは実行しない。Yuhei自身が手動で実施する**
- [ ] `SPOTS_D1_ENABLED`未設定の環境で`/add`・`/delete`・`/api/spots`がSlice 1と同じ
      Renderプロキシ挙動のままであること（本PRが何も壊していないことの確認）
- [ ] `GET /api/spots`のD1版とRender版で、同じ334地点の内容が一致すること
- [ ] `/all_spots_array.js`が実際にFunction経由で動的に生成されていること
      （静的ファイルではなく）を、D1に一時的にテスト地点を追加して確認
      — **書き込みを伴うため、自動化セッションは実行しない。Yuhei自身が手動で実施する**
- [ ] `SPOTS_D1_ENABLED=true`かつ`SPOTS_D1_WRITES_ENABLED`未設定のプレビューで、
      `/add`・`/delete`が503（`restriction_type: "d1_writes_paused"`）を返すこと
      （`scripts/test_pages_functions_spots.mjs`の"write-pause default"テストで
      ローカル検証済み、2026-12-21追加。**ただしNode側のローカルテストは
      実際のCloudflare Pagesルーティング上でこの分岐が反映されることまでは
      保証しない — フラグ変更後は必ずYuhei自身が実際のPreview/Production URLへ
      `curl -X POST .../add`等で1回リクエストし、ローカルテストと同じ503応答が
      実際に返ることを目視確認する。これは書き込みを伴わない確認（503で
      早期リターンするため実際のD1/Renderへのアクセスは発生しない）なので
      自動化セッションでも安全に実行できるが、本番/Preview URLへの実リクエストは
      Yuhei環境からの実行を基本とする**）
- [ ] 同プレビューで`SPOTS_D1_WRITES_ENABLED=true`も設定した場合に、`/add`→`/delete`の
      往復がD1に対して正常動作すること
      — **書き込みを伴うため、自動化セッションは実行しない。Yuhei自身が手動で実施する**
- [ ] node scripts/test_pages_functions_*.mjs: 新規失敗ゼロ（2026-12-21再レビュー時点で
      spots:19件・delete_records_fix:18件・proxy:9件・forecast:11件、全てPASS）
- [ ] pytest: 新規失敗ゼロ（下記9.参照）

## 9. pytestベースライン

mainブランチで全スイートを実行し、ベースラインを記録した上で、本ブランチでも
同じスイートを実行して新規失敗ゼロであることを確認する（結果はPR本文に記載）。
