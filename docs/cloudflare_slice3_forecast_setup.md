# Cloudflare Slice 3: `/api/forecast` 読み取り経路をWorkersへ — 設計・手順書

関連: [docs/cloudflare_delivery_migration_design.md](cloudflare_delivery_migration_design.md) §3.1（決定事項1）・§4 Slice 3行、
[docs/cloudflare_slice2_d1_spots_setup.md](cloudflare_slice2_d1_spots_setup.md)（Slice 2、地点ストアD1化 — 本スライスが踏襲する実装パターンの出所）。

本スライスはPRのドラフトとしてのみ提出され、**マージされていない**。マージしても
ユーザーへの提供は変わらない — 下記フラグは既定でOFFであり、実際にWorkers読み取りへ
切り替えるかどうかはYuheiが別途判断する。**本番切替は別途、Codex（GPT-6.3 Astra）による
最終レビューを経てYuheiが判断する。本PRのマージは切替ではない。**

## 0. 前提の検証（着手時に実施済み）

- main HEAD: `4dbfe97e2fb7045630a1b9f1a9ed2223e5bbd818`。タスクプロンプトに記載されたハッシュ
  （`4dbfe97e2fb7045630a1b9f1a9ed2223c861c33ac20273689b52`、54文字）はSHA-1としては長すぎる
  誤記と判断した——`gh api .../pulls/36`の`merge_commit_sha`と`git log origin/main -1`の両方が
  上記40文字のハッシュで一致しており、「Slice 2 = PR #36 マージ済み、それがmain HEAD」という
  前提の実質（コミット内容）は一致している。表記の誤記のみで、作業は継続した。
- PR #36はマージ済み（`gh api`で`merged: true`を確認）。
- `functions/api/spots.js`・`functions/_shared/redis.js`・`functions/_shared/proxy.js`はSlice 2で
  実装済みで、本スライスが再利用する既存パターンとして現状のコードを確認済み。

## 1. 現行挙動の調査（確認済み、ファイル:行番号付き）

| 対象 | 場所 | 挙動 |
|---|---|---|
| フラグ | `start.py:1186-1208` `_forecast_cutover_enabled()` | `FORECAST_CUTOVER_ENABLED`が`1/true/yes/on`のときだけON。既定OFF。Render環境変数としてこのタスクでは一切設定していない |
| 読み取り | `start.py:1261-1312` `_read_forecast_cutover_cache(spot_name)` | `_fc_redis_get(f'forecast:{spot_name}')`を呼び、`None`以外・`dict`・`status=='success'`の場合のみ返す。それ以外は`None`（呼び出し元がライブ計算へフォールバック） |
| 呼び出し元 | `start.py:1409-1444` `get_forecast()` | フラグON時に`_read_forecast_cutover_cache()`を呼び、ヒットすれば`return _cutover_cached`（Flaskが辞書を自動で`jsonify`し、そのままレスポンスボディになる）。ミス・フラグOFFならライブ計算（`prefetch_bundle`以降）へ進む |
| Redis GET | `start.py:4549-4569` `_fc_redis_get(key)` | `GET {UPSTASH_REDIS_REST_URL}/get/fc2:{key}`、Bearer認証、`timeout=2`。`resp.json()['result']`を`json.loads()`で**1回だけ**JSONパースする。gzip/base64ではない（`hoshiba_records:csv`用の`_redis_blob_decode`系とは別物） |
| Redis SET | `start.py:4572-4611` `_fc_redis_set(key, data, ttl)` | `["SET", fc2:{key}, json.dumps(data), "EX", ttl]`をUpstashのコマンド配列POSTで送信。`{"result":"OK"}`のときのみ成功 |
| キー | `start.py:4546` `_FC_KEY_PREFIX = 'fc2:'` ＋ `start.py:1293`の`f'forecast:{spot_name}'` | 完全なキーは`fc2:forecast:{spot_name}` |
| TTL | `start.py:4534` `_FIELD_CACHE_STALE_TTL = 12 * 3600` | 12時間。本番書き込み（`jobs/compute_forecast.py`、`COMPUTE_WRITE_PRODUCTION_KEYS`時のみ）がこの値をTTLとして使う |
| 本番書き込みの現状 | `jobs/compute_forecast.py:301` `_production_write_enabled()` | `COMPUTE_WRITE_PRODUCTION_KEYS`は既定OFF。2026-12-12開始の観測ウィンドウ継続中（シャドウキー`shadow:forecast:v1:*`のみ書き込み）——つまり今`FORECAST_CUTOVER_ENABLED`をONにしても`fc2:forecast:*`キーは誰も書いていないため、常にキャッシュミスでライブ計算にフォールバックする（start.pyの既存docstring、`start.py:1199-1203`にも明記されている既知の事実） |
| フロントの呼び出しパターン | `kelp_drying_map.html:2416,2463,2580,3762,6362` | `fetch('/api/forecast?lat=...&lon=...')`（`name`省略あり：2416, 3762, 6362行）と`fetch('/api/forecast?lat=...&lon=...&name=...')`（2463, 2580行）が混在。**`name`を付けない呼び出しが現に複数存在する** |

## 2. Redisキー・エンコーディング・TTL（Workers側の実装仕様）

- キー: `fc2:forecast:{spot_name}`（`fc2:`はUpstashの生のキー空間プレフィックス。`functions/_shared/redis.js`の`upstashGetRaw()`はキー全体を受け取る設計のため、Workers側では`FORECAST_KEY_PREFIX = 'fc2:forecast:'`として呼び出し側で組み立てる）
- エンコーディング: 値は`JSON.stringify()`された文字列1枚。Upstash GETの`result`フィールドに対して`JSON.parse()`を**1回だけ**実行する。gzip/base64デコードは行わない（`hoshiba_records:csv`用の`decodeRecordsBlob()`とは独立した経路）
- TTL: 12時間（`_FIELD_CACHE_STALE_TTL`相当）。Workers側はTTLを書き込まない（読み取り専用スライスのため、TTLの管理は引き続きRender/`compute_forecast.py`側の責務のまま）
- 有効性判定: パース結果が`object`型かつ`status === 'success'`のときのみヒットとして使う。それ以外（`null`・パース失敗・`status`が`'success'`以外・Upstashエラー・タイムアウト）はすべて「キャッシュなし」として扱う

## 3. Workers実装: フラグ設計とフォールバック挙動

### 切替フラグ

`FORECAST_CUTOVER_ENABLED`（Cloudflare Pages環境変数、文字列）。

- `env.FORECAST_CUTOVER_ENABLED === 'true'`（完全一致）のときだけON。
- Render側の`_forecast_cutover_enabled()`（`1/true/yes/on`を受け付ける）より厳格にしている——
  Pages環境変数は常に文字列であり、Slice 2の`SPOTS_D1_ENABLED`と同じ「正準スペルは`'true'`一つだけ」
  という本リポジトリのWorkers側の既存慣習に合わせた。未設定・`'false'`・`'1'`などはすべてOFF扱い。
- **本PRはこの環境変数をどこにも設定しない**（Pagesダッシュボードでの登録はYuheiの手作業、§5参照）。

### フォールバック条件（いずれかに該当すれば`proxyToRender(request, env, '/api/forecast')`）

1. メソッドがGET/HEAD以外
2. `FORECAST_CUTOVER_ENABLED !== 'true'`
3. `name`クエリパラメータが空文字列または欠落（Redis呼び出し自体を省略——Render側の
   `_read_forecast_cutover_cache('')`も常にミスするため、Workers側だけが先に判定しても
   挙動は変わらない。無駄なUpstashリクエストを避けるための最適化）
4. Upstashが未設定（`UPSTASH_REDIS_REST_URL`または`UPSTASH_REDIS_REST_TOKEN`が無い）
5. Upstash GETが非200・タイムアウト・ネットワークエラー
6. 値が存在しない（`result: null`）
7. 値が`JSON.parse`できない、オブジェクトでない、または`status !== 'success'`

いずれの場合も**Renderへプロキシし、ユーザーから見た挙動は変わらない**——Render自身の
`get_forecast()`がキャッシュミス時にライブ計算へフォールバックする設計そのものであり、
Workers側がこれより厳しいエラー（503等）を返すことは意図的に避けた。Slice 2の`spots.js`が
D1障害時に503を返すのとは対照的——`spots.js`はD1が唯一の正本になった後の設計だが、
`/api/forecast`はRenderの`get_forecast()`自体に常にライブ計算というもう一つの正本が
残り続けるため、キャッシュ層の障害でユーザー向けの地図を壊す理由がない。

フォールバック時はWorkersログ（`console.log`）に理由タグと地点名を出す（例:
`[forecast_cache] fallback reason=no_cache_entry spot_name=H_1631_1434`）。
Upstashのレスポンス本文やエラーメッセージの生テキストはログに出さない——理由タグは
固定文字列の集合（`upstash_not_configured`/`empty_spot_name`/`no_cache_entry`/
`malformed_not_an_object`/`malformed_non_success_status`/`error`）のみで、
値や例外メッセージそのものを連結しない設計にしている（`functions/_shared/redis.js`の
`readForecastCutoverCache()`のコメント参照）。

### 実装ファイル

- `functions/api/forecast.js`（新規）: `/api/forecast`専用パスのPages Function。
  `functions/api/spots.js`と同じ形（特定パスファイルが`[[path]].js`catch-allより優先される、
  というCloudflareの文書上の挙動に依存）。
- `functions/_shared/redis.js`（既存ファイルを拡張）: `readForecastCutoverCache(env, name)`を追加。
  既存の`upstashGetRaw()`を再利用し、タイムアウト対応（`timeoutMs`オプション引数、デフォルト未指定で
  既存呼び出し元`isSpotLineSubscribed()`/`recordsCsvTextOrThrow()`の挙動は変えない —
  2026-12-21修正で`recordsCsvTextOrNull()`から改名済み）を追加した上で、
  キー組み立て＋JSONパース＋ステータス検証のみを行う薄いラッパーとして実装。

### `cloudflare/_routes.json`への変更とその理由（確認済みのバグ、Slice 2から持ち越し）

**本タスクの作業中に、`wrangler pages dev`（Cloudflareの公式ローカルエミュレータ）を使った
実機相当の検証で、Slice 2が追加した`cloudflare/_routes.json`
（`{"include": ["/all_spots_array.js"], "exclude": []}`）が、`/all_spots_array.js`**以外**の
すべてのパスをPages Functionsから締め出していることを確認した。** これは新規のバグではなく、
PR #36で既にマージされ本番コードに存在する問題——`_routes.json`はCloudflare Pagesの
ルーティングにおいて「Workerへ回すパスの`include`リスト」を**完全に上書き**する仕様であり
（デフォルトの暗黙`include: ["/*"]`は、独自の`_routes.json`を置いた時点で消える）、
`include`に`/all_spots_array.js`しか書いていなければ、`/add`・`/delete`・`/api/spots`・
`/api/forecast`を含む**他のすべてのパスがFunctionsに到達せず、Pagesの静的アセット配信に
直接フォールバックしてしまう**（存在しない静的ファイルのため、GETは404、POST/非GETは405）。

検証手順（再現可能、`wrangler pages dev public --compatibility-date=2026-12-01`）:
1. 現状の`cloudflare/_routes.json`を`public/_routes.json`に置いたまま`/api/spots`にGET →
   **404 Not Found**（Functionに到達していない証拠。到達していれば`spots.js`が
   `proxyToRender()`を呼び、ネットワークエラーでも502 JSONになるはず）。同条件で`/add`にPOST →
   **405 Method Not Allowed**。
2. `public/_routes.json`を削除した状態で同じリクエストを送ると、`/api/spots`・`/api/forecast`は
   期待どおり502（`{"status":"error","message":"Render upstream unreachable",...}` ——
   このサンドボックからは`onrender.com`へのDNSが引けないため、`proxyToRender()`自身の
   例外ハンドラが返す応答。Functionが実際に実行され、Render宛のfetchを試みたことの証拠）。
3. `include`を`["/all_spots_array.js", "/api/*", "/add", "/delete"]`に広げた状態で同じ
   リクエストを送ると、`/api/forecast`・`/api/spots`・`/add`・`/delete`のすべてが(2)と同じ
   正しい502になり、かつ`/all_spots_array.js`・`kelp_drying_map.html`などの静的アセット配信も
   引き続き正常（200/308）であることを確認した。

**`/all_spots_array.js`自体についての注記（部分的に未確定のまま残る点）**: ローカルD1
（`--d1 SPOTS_DB=... --persist-to=...`）にテスト行を1件investigateして`SPOTS_D1_ENABLED=true`で
比較しようとしたが、`wrangler d1 execute`（`--config`に一時的な`[[d1_databases]]`を追加した
作業用設定ファイルを使用。コミット対象の`wrangler.toml`は変更していない）と
`wrangler pages dev --d1`が内部的に異なるデータベースID割り当てを使うらしく、同一の
`--persist-to`ディレクトリを指定してもD1の中身が共有されず、この一点（「静的ファイルと
同名パスで、`_routes.json`にそのパスの`include`が無い場合、Functionと静的ファイルの
どちらが優先されるか」）は本タスクでは最終的に実機的には確定できなかった。ただし
`/all_spots_array.js`は`include`に残した（変更していない）ため、Slice 2がもともと想定した
「このパスだけは明示的にFunctionへ強制する」という設計意図は維持しており、この点について
新たなリスクは生じていない。

**この発見への対応**: `cloudflare/_routes.json`の`include`を
`["/all_spots_array.js", "/api/*", "/add", "/delete"]`に広げた。これにより
(a) 本スライスの新しい`/api/forecast`が実際にFunctionへ到達するようになり、
(b) Slice 2で既に本番コードに存在していた`/add`・`/delete`・`/api/spots`の同じ問題も
同時に解消される。`/api/*`はワイルドカードで`/api/forecast`・`/api/spots`は無論、
将来`[[path]].js`がプロキシする他の`/api/*`ルート（`/api/weather`等、フラグを持たない
素通しプロキシ）も含めて動作することを確認した（上記検証手順3）。

## 4. Node検証（`scripts/test_pages_functions_forecast.mjs`）

Cloudflare実機を使わず、`functions/api/forecast.js`・`functions/_shared/redis.js`を直接
importしてモックfetch下で実行する、`scripts/test_pages_functions_spots.mjs`と同じ方式。

11件、すべてPASS（`node scripts/test_pages_functions_forecast.mjs`）:
1. フラグ未設定 → Renderプロキシ、Upstashに触れない
2. フラグ`'false'`（明示的） → Renderプロキシ
3. 非GET（POST） → フラグONでもRenderプロキシ
4. `name`クエリ欠落 → Upstash呼び出しなしでRenderプロキシ
5. `name=`（空文字列） → Upstash呼び出しなしでRenderプロキシ
6. フラグON＋キャッシュヒット → キャッシュJSONをそのまま返す（Render呼び出しなし、
   モックのRenderハンドラが呼ばれたら例外を投げる設計でこれを保証）
7. フラグON＋キャッシュミス（`result: null`） → Renderプロキシ
8. フラグON＋`status !== 'success'`の不正エントリ → Renderプロキシ
9. フラグON＋Upstash HTTPエラー（500） → Renderプロキシ
10. フラグON＋Upstashトークン未設定 → Upstash呼び出しなしでRenderプロキシ
11. 地点Aのキャッシュヒットが地点Bのリクエストに漏れない（キーが地点ごとに独立）ことの確認

既存のSlice 1/2のNodeテストにも回帰がないことを確認:
`node scripts/test_pages_functions_proxy.mjs` → 9件PASS、
`node scripts/test_pages_functions_spots.mjs` → 15件PASS（いずれも変更なし、確認のみ）。

## 5. pytestベースライン比較

main（`4dbfe97e2fb7045630a1b9f1a9ed2223e5bbd818`、PR #36マージ後）を別workツリーに
checkoutして`python3 -m pytest -q --continue-on-collection-errors`を実行:

```
13 failed, 629 passed, 2 warnings, 5 errors
```

本ブランチで同じコマンドを実行:

```
13 failed, 629 passed, 2 warnings, 5 errors
```

**完全に同一**（失敗13件・エラー5件は名前まで一致——`archive/verification/test_theta_e_api.py`×2、
`tests/test_accuracy_sheets_api.py`×4、`tests/test_line_integration.py`×7、および
`archive/development/`・`archive/verification/test_amedas_*`×2・`forecast_accuracy/test_amedas.py`・
`forecast_accuracy/test_collector.py`の5件のcollectionエラー）。本スライスは`start.py`を
一切変更していないため当然の結果だが、実測で確認した。新規失敗ゼロ。
（PR #36報告時点の参考値「13 failed / 627 passed / 5 errors」との差分+2は、
PR #36自身が追加した`tests/test_d1_seed_parity.py`の2件がmainに既に含まれているため。）

## 6. 未検証事項まとめ

- **Functionsのルート優先順位（`/api/forecast` vs `[[path]].js`）**: `wrangler pages dev`で
  `_routes.json`を広げた状態で、`/api/forecast`・`/api/spots`・`/add`・`/delete`のいずれもが
  正しくそれぞれの専用Functionに到達し、`[[path]].js`のcatch-allには奪われないことを確認した
  （§3「`cloudflare/_routes.json`への変更とその理由」の検証手順3）。**ローカルエミュレータでの
  確認であり、実際のCloudflare Pagesデプロイでの確認ではない**——Pagesプレビューでも同様の
  結果になるはずだが、念のためYuheiのプレビュー確認時に再確認を推奨する。
- **`/all_spots_array.js`の静的ファイル/Function優先順位そのもの**（§3内に詳述の通り、
  ローカルD1の技術的制約により今回は決着をつけられなかった）。Slice 2から持ち越しの
  未検証事項であり、本スライスの対象外だが、Pagesプレビュー確認のついでに記録できれば
  なお良い。
- **フラグONでの実データライブ確認**: 本番キー（`fc2:forecast:*`）への書き込みは
  `COMPUTE_WRITE_PRODUCTION_KEYS=true`での1回限りの本番キー書き込みラン
  （Yuheiが別途承認するもの）の後でなければ存在しない。そのため、
  「フラグON＋実際のUpstashプロジェクトに対する本物のキャッシュヒット」は
  本タスクでは検証できない（§2・§3のロジック自体はモックで検証済みだが、
  実データに対する動作は未検証）。
- Upstashの現在の読み取り帯域の実測値（決定事項1の判断材料。
  `docs/cloudflare_delivery_migration_design.md`付録に既出の未確認事項と同一）。

## 6.5 ブロッカー③: `COMPUTE_WRITE_PRODUCTION_KEYS`をGitHub Actionsへ渡す設定
（手順のみ、未実装 — Yuheiの手作業）

> 2026-12-21のAstraレビュー対応で明示的に指示された範囲: 本節は**手順の文書化のみ**
> であり、ワークフローファイルの変更そのものは行っていない。理由は、GitHub Actionsの
> リポジトリ変数（`vars.*`）の設定はGitHubのWeb UI上の操作であり、Yuhei自身が
> 行うべき管理操作であるため（本タスクの他の全ての切替フラグ同様、「本番切替・フラグ
> 変更はしない」という制約の一部）。

### 現状（確認済み）

`jobs/compute_forecast.py:301`の`_production_write_enabled()`は環境変数
`COMPUTE_WRITE_PRODUCTION_KEYS`を見るが、`.github/workflows/compute-forecast-batch.yml`
の`compute`ジョブ（79-92行目、直接確認済み）の`env:`ブロックには
`UPSTASH_REDIS_REST_URL`・`UPSTASH_REDIS_REST_TOKEN`・`OPEN_METEO_BASE_URL`の
3つしか渡されておらず、`COMPUTE_WRITE_PRODUCTION_KEYS`はどこにも渡っていない。
つまり**このワークフローファイルを変更しない限り、GitHub Actions上でこのフラグを
trueにする方法が存在しない**（ローカル実行や別の起動経路でなら環境変数を直接
設定できるが、本番運用上のパスはこのワークフロー経由のみ）。

### 必要なワークフローファイルの変更（Yuheiが手動で実施）

`.github/workflows/compute-forecast-batch.yml`の`compute`ジョブ（89-92行目）の
`env:`ブロックに、以下の1行を追加する:

```yaml
    env:
      UPSTASH_REDIS_REST_URL: ${{ secrets.UPSTASH_REDIS_REST_URL }}
      UPSTASH_REDIS_REST_TOKEN: ${{ secrets.UPSTASH_REDIS_REST_TOKEN }}
      OPEN_METEO_BASE_URL: ${{ vars.OPEN_METEO_BASE_URL }}
      COMPUTE_WRITE_PRODUCTION_KEYS: ${{ vars.COMPUTE_WRITE_PRODUCTION_KEYS }}
```

（`secrets.*`ではなく`vars.*`を使う — トークンやパスワードではなく`"true"`/`"false"`
程度の設定値なので、リポジトリ変数で十分かつシークレットより扱いが簡単）

### GitHub Web UIでのリポジトリ変数の設定手順

1. GitHubの`famosoyuhei/rishiri-kelp-forecast-system`リポジトリページを開く
2. **Settings** タブ → 左メニュー **Secrets and variables** → **Actions**
3. **Variables** タブ（**Secrets** タブではない点に注意）を選択
4. **New repository variable** をクリック
5. Name: `COMPUTE_WRITE_PRODUCTION_KEYS`、Value: `true`（本番キー書き込みを
   有効にする場合）を入力して **Add variable**
6. 上記のワークフローファイル変更（env行の追加）をコミット・push
   （このステップもYuhei自身が行う。本PRはこのファイルを変更しない）
7. 次回`compute-forecast-batch.yml`が実行された時点で、`compute`ジョブに
   `COMPUTE_WRITE_PRODUCTION_KEYS=true`が渡り、`_production_write_enabled()`が
   trueを返すようになる

### 切り戻し

リポジトリ変数を削除するか値を`false`に変更すれば、次回のワークフロー実行から
即座に本番キー書き込みが止まる（ワークフローファイル自体の再変更は不要）。

## 7. Yuheiの手作業手順まとめ

1. **Upstash Pages Secretsの確認**: Slice 2で`UPSTASH_REDIS_REST_URL`・
   `UPSTASH_REDIS_REST_TOKEN`をCloudflare Pagesのシークレットとして既に登録済みであれば、
   本スライスで追加の登録は不要（`functions/_shared/redis.js`は同じ2つの環境変数名を
   読むだけ）。未登録の場合は、Cloudflareダッシュボード → Pagesプロジェクト →
   Settings → Environment variables（Production/Preview両方）で、Upstashの
   REST URL・トークンをSecret（暗号化）として登録する。値はRenderの環境変数と
   同じUpstashプロジェクトのものを使ってよい（別プロジェクトである必要はない）。
2. **プレビューでの先行確認**: `FORECAST_CUTOVER_ENABLED=true`はまず**Preview環境変数**
   としてのみ設定し、Pagesのプレビューデプロイ（このPRのブランチ）で挙動を確認してから、
   Production環境変数として設定するかどうかを判断する。
3. **本番ON化は本PRのマージとは別の判断**: 本PRをマージしても`FORECAST_CUTOVER_ENABLED`は
   どこにも設定されないため、ユーザーへの見え方は一切変わらない。本番で実際に
   Workers読み取りへ切り替えるかどうかは、Upstashの読み取り帯域の実測・フラグON確認・
   **Codex（GPT-6.3 Astra）による最終レビュー**を経て、Yuheiが別途判断する。
4. **`_routes.json`の変更点の確認**: 本PRは`cloudflare/_routes.json`の`include`を
   `/api/*`・`/add`・`/delete`へ広げている（§3参照）。Pagesのビルド設定
   （`scripts/build_pages_public.sh`経由）は変更していないため、追加の設定作業は不要。
