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
節で説明する理由により、読み取りだけを先にD1へ移行し、書き込みはRenderの
CSVパイプライン（4ファイル同期・KML・Google Sheets連携つき）に留める、という
段階的な移行を可能にするために追加した（`functions/_shared/d1.js`の
`spotsD1WritesEnabled(env)`）。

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

#### 切り戻し手順（未実装・設計メモ、2026-12-21再々レビュー修正3でAstra提案の6段階に全面書き換え）

> **なぜ書き換えたか（重要）**: 旧版（修正3時点の6手順）の手順2は、D1の
> `created_at`/`updated_at`列を`updated_at >= '<有効化日時>'`で検索して
> 書き込み有効期間中の乖離を特定しようとしていたが、**これは追加された
> 地点しか拾えず、削除された地点を原理的に検出できない**。
> `functions/_shared/d1.js`の`deleteSpotByName()`は`DELETE FROM spots
> WHERE name = ?`という**物理削除（物理的な行の除去）**を実行するため、
> 削除された行はテーブルから完全に消え、どんな`updated_at`条件のSELECTを
> 投げても二度とヒットしない。「追加は拾えるが削除は原理的に拾えない」
> 設計のまま運用すると、書き込み有効期間中に削除された地点がCSV側に
> 残り続けていることに誰も気づけないまま切り戻しが「完了」したと
> 誤認される。この問題に対応するため、**書き込みを有効化する前に
> ベースラインスナップショットを保存しておき**、切り戻し時はそのスナップ
> ショットと現在のD1内容との**集合差分**（スナップショットにあって現在
> ないもの＝削除、現在あってスナップショットにないもの＝追加）を取る
> 方式に変更した。集合差分なら削除・追加の両方を正しく検出できる。

将来`SPOTS_D1_WRITES_ENABLED=true`を本番投入した後に問題が発覚した場合の
切り戻し手順（これも設計のみ、実装・検証はしていない）:

1. **（事前準備・書き込み有効化の"前"に実施）** `SPOTS_D1_WRITES_ENABLED=true`
   を本番投入する**前**に、D1の`spots`テーブルの全件スナップショットを
   保存しておく（例: `wrangler d1 execute <DB名> --remote --command
   "SELECT * FROM spots" --json > baseline_snapshot_<日時>.json`。書き込みが
   まだ無効な間はD1は常にCSVをミラーしているはずなので、直前の
   `hoshiba_spots.csv`自体をベースラインとして扱うことも可）。この
   スナップショットが手順3の集合差分の基準になる。**このスナップショットを
   取らずに書き込みを有効化してしまった場合、手順3の集合差分は
   そもそも実行できない**（基準が存在しないため）ので、上記「7. Yuheiの
   手作業手順まとめ」で`SPOTS_D1_WRITES_ENABLED`をONにする前に必ず
   このスナップショットを取得すること
2. 問題発覚後、Pagesプロジェクトの環境変数`SPOTS_D1_WRITES_ENABLED`を
   削除 or `false`相当（未設定）に戻す → `spotsD1WritesEnabled(env)`が
   再びfalseを返すため、コードの再デプロイ不要、環境変数変更のみで
   即時反映される設計（`spotsD1Enabled(env)`は引き続きtrueのままなので、
   本PRの修正3により`/add`・`/delete`はRenderへの無言プロキシではなく
   503を返すようになる — 旧版の「即座にRenderへのプロキシに戻る」という
   記述はこの修正3以前の挙動であり、現在は不正確。変更後、実際に
   `curl -X POST .../add`等で503かつ`restriction_type:
   "d1_writes_paused"`が返ることを**実機で確認する**（Node側のテストが
   通ることだけでは実際のCloudflareルーティング上の反映を保証しないため。
   本節末尾「実ルーティング確認」参照）
3. 手順1のベースラインスナップショットと、現在のD1の`spots`テーブル全件
   （`wrangler d1 execute <DB名> --remote --command "SELECT * FROM spots"
   --json`で再取得）との**集合差分**を取る:
   - ベースラインに存在し、現在のD1に存在しない`name` → 書き込み有効期間中に
     **削除された**地点（`updated_at`検索では検出不可能だった事例。上記
     「なぜ書き換えたか」参照）
   - 現在のD1に存在し、ベースラインに存在しない`name` → 書き込み有効期間中に
     **追加された**地点
   - 両方に存在するが内容が異なる`name` → 書き込み有効期間中に**更新された**
     地点（この場合のみ従来の`updated_at`比較も補助的に使える）
   これにより、何がいつ・追加/削除/更新のどれとして乖離したのかの記録を
   残す。これを行わずにいきなり手順4のエクスポートへ進むと、後から
   原因調査ができなくなる
4. 手順3で確定した乖離を、上記6.の手動エクスポート手順
   （`wrangler d1 execute` → `scripts/export_d1_to_csv.py`）でCSV側へ反映する
5. 手動エクスポート実行後、`git diff hoshiba_spots.csv`で差分を必ず目視確認し、
   手順3で確定した一覧（追加・削除・更新それぞれ）と一致すること
   （意図しない地点の追加・削除が含まれていないこと）を確認してから
   コミットする
6. KML・Google Sheets連携は次回の定期ジョブ実行時に自動的に追いつく
   （KML: Renderの`sync_all_files_from_csv()`、Sheets:
   `.github/workflows/rishiri-sheets-sync.yml`の次回実行）。定期ジョブの
   実行間隔より早く反映させたい場合は手動トリガー（`gh workflow run`）も可。
   その上で`scripts/compare_d1_to_csv.py`（上記2.手順4.で使用したものと
   同一）を再実行してD1とCSVの件数・内容が完全一致することを確認し、
   Yuheiへ「いつ・どの地点が・追加/削除/更新のどれとして乖離し・どう
   解消したか」を手順3の確定一覧とともに報告する（口頭・Slack等、形式は
   問わない）。次に同じ問題が起きた際の原因調査・再発防止のため、この
   報告内容は何らかの形で残すことが望ましい（本リポジトリでは現時点で
   専用の記録先は未整備 — 将来の課題）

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
   引き続き設定しない**（既定で書き込みはRenderのCSVパイプラインに留まる）。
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
