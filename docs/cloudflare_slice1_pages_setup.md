# Cloudflare配信移行 Slice 1: Pagesセットアップ手順と検証チェックリスト

**対象**: `docs/cloudflare_delivery_migration_design.md` の Slice 1（静的配信をPagesへ、APIはRenderのまま）。
**本PRで行ったこと**: リポジトリへの設定ファイル追加のみ（`wrangler.toml`・`functions/`・`cloudflare/_redirects`・
`scripts/build_pages_public.sh`）。**Cloudflare Pagesプロジェクトの作成・シークレット登録・実デプロイは行っていない**
（本タスクの制約により、Yuheiの手作業）。このPRをマージしただけではユーザーへの提供は何も変わらない
（Renderは無変更、Cloudflare側には何も作成されていない）。Pagesへの実際の切替（ドメイン向け先の変更）は
別途Yuheiの判断で行う。

---

## 1. 設計: APIへの到達方法

### 調査結果（ファイル:行番号付き）

- フロントのAPI呼び出しはすべて**相対パス**。`BASE_URL`/`API_BASE`等の定義は`kelp_drying_map.html`には存在しない
  （grep確認、0件）。例: `kelp_drying_map.html:2416` `fetch(`/api/forecast?lat=${spot.lat}&lon=${spot.lon}`)`、
  `kelp_drying_map.html:4286` `fetch('/add', {...})`。
- `service-worker.js:13-14`は`const API_BASE = self.location.origin;`を定義しているが、ファイル内のどこからも
  参照されていない（dead code）。すべてのfetchは相対パスのRequestオブジェクトをそのまま`fetch()`に渡すのみ。
- 相対パスのfetchは、ページが読み込まれたオリジン（= 配信元）に対して解決される。したがって、HTML自体をPagesから
  配信すると、`fetch('/api/forecast')`はPagesのオリジンに向かい、Render上の`start.py`には届かない
  （Pagesは`/api/*`を静的ファイルとして持たないため404になる）。
- フロントが実際に呼ぶ、Render専用（`/api/`以外）のルートは`/add`（`kelp_drying_map.html:4286`）、
  `/delete`（`kelp_drying_map.html:4326`）、`/record`（POST, `kelp_drying_map.html:4534`）、
  `/record/<name>/<date>`（GET, `kelp_drying_map.html:4481`）の4系統のみ。
- `dashboard.html:794`の`/api/analysis/field`、`dashboard.html:424,759`の`/visualization/dashboard`・
  `/visualization/export`は、後者2つが**start.pyに実在しないルート**（Slice 0棚卸しで未確認→本PRで実在しないことを
  確認済み。`grep -n "visualization" start.py`はマッチ無し）。これはPages移行とは無関係の既存の死んだ参照であり、
  Render上でも元から404/失敗していたもの。本PRでは**修正しない**（移行による劣化ではなく、既存の挙動と同一のため）。
- 同様に`offline.html:237`の`/weather/forecast`、`service-worker.js:32-34`の`WEATHER_ENDPOINTS`配列
  （`/weather/forecast`・`/sea_fog/predict`・`/visualization/dashboard`）、`kelp_drying_map.html:4214`の
  `/api/feedback`も、start.pyに実在しないルートへの既存の死んだ参照（Render上でも404だった）。
  `service-worker.js:17-28`の`STATIC_RESOURCES`配列中の`hoshiba_map_complete.html`・`/static/css/main.css`・
  `/static/js/main.js`もリポジトリに存在しないファイル（`ls`で確認、該当なし）で、同様に既存の死んだ参照。
  **訂正（2026-12-29）**: 以前ここに「`.catch()`で握られており、動作に影響しない」と書いたが誤り。`cache.addAll()`は
  1件でも失敗すると何も保存しないため、**オフライン用の事前保存は0件だった**（ブラウザで実測。外部サイトの
  Leafletを`no-cors`で取得していたことも、単独で同じ失敗を起こす）。エラーは`.catch()`で隠れていた。
  現在は1件ずつ保存し、`WEATHER_ENDPOINTS`と存在しないファイルは一覧から除いた（`offline.html`の接続確認先も
  変更）。`dashboard.html`と`kelp_drying_map.html`の死んだ参照は残っている。

### 採用した設計

Pages Functions（`functions/`ディレクトリ、Cloudflareのエッジで動くプロキシ関数）を使い、以下をRenderへ
そのまま中継する:

| Pagesでの経路 | 実装ファイル | Render側の到達先 |
|---|---|---|
| `/api/*`（全サブパス） | `functions/api/[[path]].js` | `${RENDER_ORIGIN}/api/*` |
| `/add` | `functions/add.js` | `${RENDER_ORIGIN}/add` |
| `/delete` | `functions/delete.js` | `${RENDER_ORIGIN}/delete` |
| `/record`（POST） | `functions/record.js` | `${RENDER_ORIGIN}/record` |
| `/record/<name>/<date>`（GET/DELETE） | `functions/record/[[path]].js` | `${RENDER_ORIGIN}/record/<name>/<date>` |

共通ロジックは`functions/_shared/proxy.js`の`proxyToRender()`（メソッド・ヘッダー・ボディ・クエリ文字列を
保持して中継し、hop-by-hopヘッダーのみ除去）。`RENDER_ORIGIN`はPages側の環境変数（**シークレットではない**、
公開URLなのでCloudflareダッシュボードにそのまま平文で設定してよい）。未設定時は
`https://rishiri-kelp-forecast-system.onrender.com`にフォールバックするため、環境変数を設定し忘れても動作する。

このプロキシはCloudflareのエッジ上でサーバー間通信として動くため、ブラウザから見ると常にPagesの同一オリジンへの
呼び出しになり、**CORS設定は一切不要**（Render側の`CORS(app, origins=[...])`設定、`start.py:49`は無変更のまま
問題なく機能する）。

`/line/webhook`はフロントから呼ばれるルートではなく、LINE Platform側がWebhook URLとして直接Renderを叩く
（LINE Developersコンソールの設定次第）。本スライスではWebhook URLはRenderのまま変更しないため、プロキシ対象に
含めていない（design doc の決定事項4、Slice 4で対応）。

### `wrangler.toml`のビルド設定について（確定済み・2026-12-12修正）

Cloudflareダッシュボードの「Git連携」でPagesプロジェクト`rishiri-kelp-forecast-system`を作成し、`main`への
初回デプロイ（デプロイID `a3b5aa27-27cf-4a30-9fca-aa0b0c1d9fb0`）を実行した結果、`wrangler.toml`に
トップレベルの`[build]`テーブル（`command = "..."`）を含めると、Cloudflare側の設定ファイル検証が
**デプロイ失敗で拒否する**ことが確定した。エラーメッセージ（原文）:

```
Found wrangler.toml file. Reading build configuration...
✘ [ERROR] Running configuration file validation for Pages:
Configuration file for Pages projects does not support "build"
Failed: unable to read the Wrangler configuration file with code: 1
```

これを受けて`wrangler.toml`から`[build]`セクションを除去した（本ドキュメントを含むPR `claude/fix-wrangler-build-*`
参照）。**ビルドコマンド・ビルド出力ディレクトリはCloudflareダッシュボードの「Settings > Builds and
deployments」でのみ設定可能**であり、`wrangler.toml`経由では設定できない（§4の手順2参照）。
`pages_build_output_dir`フィールド自体は`wrangler.toml`に残しているが、これがダッシュボードの「Build output
directory」設定を自動的に補うかどうかは今回の修正では再検証していないため、依然として**未確認**。

---

## 2. `all_spots_array.js`の扱いとSlice 2までの制限

- `all_spots_array.js`はリポジトリのルートに通常の静的ファイルとしてコミットされている（`sync_js_array_file()`、
  `start.py:464-500`がCSVから生成し、`add_spot()`呼び出し時にディスクへ書き込む。Slice 0の棚卸し参照）。
- Pagesの配信物（`public/`）には、ビルド時にリポジトリルートの`all_spots_array.js`をそのままコピーする
  （`scripts/build_pages_public.sh`）。**リポジトリにコミットされた最新のファイルを配信するだけ**であり、
  Pagesのビルド時にCSVから再生成する処理は追加していない（必要ないと判断した理由は次項）。
- **重要な制限**: Render上で`/add`が呼ばれるたびに`hoshiba_spots.csv`→`all_spots_array.js`が再生成されるが、
  この再生成は**ローカルディスク上のファイルの書き換えであり、GitリポジトリへのコミットではないためPagesには
  一切反映されない**。つまり、新しい干場が`/add`で追加されても、Pages上の`all_spots_array.js`は次にリポジトリへ
  コミット＆Pagesが再ビルドされるまで古いまま。
- この制限はSlice 2（地点ストアをD1へ移行し、`/api/spots`・`/add`・`/delete`をWorkers化、`all_spots_array.js`
  相当のレスポンスをD1クエリから都度組み立てる）で解消される設計になっている（design doc §4）。
  **本スライスではこの制限を解消しない**（タスクの指示通り）。
- 実務上の影響: Slice 1がマージされても実際のユーザー向け配信はRenderのままなので、今は無関係。将来Pagesへ実際に
  切替た場合、Slice 2が完了するまでの間は「新規干場追加後、次のリポジトリ更新までは地図上に反映されない」という
  既知の制限が生じる。これは切替タイミングの判断材料としてYuheiに共有すること。

---

## 3. PWA・service workerの確認結果

- `manifest.json`の`start_url`・`scope`はともに`"/"`（相対・同一オリジン）。アイコン参照（`/static/icons/*`・
  `/favicon.svg`）もすべて相対パスで、いずれもPagesの配信対象に含めた。ショートカット（`shortcuts[].url`）の
  `/dashboard`は`cloudflare/_redirects`で`/dashboard.html`へ書き換えられるため動作する。**変更不要、確認のみ**。
- `service-worker.js`の登録は`kelp_drying_map.html:6176`の`navigator.serviceWorker.register('/service-worker.js')`
  （オプション無し＝スコープは暗黙的にルート`/`）。Pages上でも`/service-worker.js`は同じ絶対パスで配信されるため、
  スコープは変わらない。**変更不要、確認のみ**。
- `offline.html`はSWの`handlePageRequest()`（`service-worker.js`）がドキュメント取得に失敗した際の
  フォールバックとして`caches.match('/offline.html')`で参照する。Pagesの配信対象にも含めた。
  **訂正（2026-12-29）**: 「変更不要」としていたが、事前保存が0件だったため表示されていなかった（§1の訂正を参照）。
  現在は`REQUIRED_RESOURCES`で保存する。Pagesは`/`と`/offline.html`を転送するため、転送後の応答を写し直して保存する。
- SWの`fetch`イベントハンドラ（`service-worker.js:89-121`）は、`/api/*`・`/add`・`/delete`・`/record`系の
  リクエストを「デフォルト: network first, cache fallback」（`service-worker.js:116-120`）で処理する
  （実在しないパスだけを並べていた`WEATHER_ENDPOINTS`は2026-12-29に削除した）。
  この分岐は受け取ったRequestをそのまま`fetch()`に渡すだけで、エッジ上のPages Functionsプロキシが処理するため、
  オリジンがRenderかPagesかに関わらず同一に動作する。**変更不要**。
- 上記いずれも、既存の死んだ参照（§1で列挙）を含めて**Pages移行による新規の劣化は無い**と判断した
  （すべて移行前のRenderでも同一の挙動）。

---

## 4. Yuheiが行う手作業の手順

1. **Cloudflare Pagesプロジェクトの作成**（Cloudflareダッシュボード、Yuhei本人のアカウント
   `e8016822eaae3c10116082120e9a6256`）:
   - Workers & Pages > Pages > 「プロジェクトを作成」> 「Gitに接続」
   - リポジトリ: `famosoyuhei/rishiri-kelp-forecast-system`
   - ブランチ: 本PRがマージされた後の`main`（プレビュー目的なら、マージ前でもこのPRのブランチを選んで
     プレビューしても良い）
2. **ビルド設定**（Settings > Builds and deployments、または作成時のビルド設定画面）。**`wrangler.toml`は
   ビルドコマンドを運ばないため、この手順は必須**（§1「`wrangler.toml`のビルド設定について」参照。
   `[build]`セクションを`wrangler.toml`に書くとデプロイ自体が失敗することが確定済み）:
   - Build command: `bash scripts/build_pages_public.sh`
   - Build output directory: `public`
   - Root directory: `/`（リポジトリルート、デフォルト）
3. **環境変数の設定**（Settings > Environment variables。**シークレットではなく通常の変数**）:
   - 変数名: `RENDER_ORIGIN`
   - 値: `https://rishiri-kelp-forecast-system.onrender.com`
   - Production・Preview両方の環境に設定すること（未設定でもコード側のフォールバックで動作するが、将来Render側の
     URLが変わった場合に備えて明示的に設定することを推奨）。
   - **本タスクでは登録していない**。登録もYuhei本人の作業。
4. **初回デプロイとプレビュー確認**:
   - デプロイが完了すると、`https://<project-name>.pages.dev`のようなプレビューURLが発行される。
   - 下記「§5 検証チェックリスト」に従って動作確認すること。
   - `functions/`がPagesに正しく認識されない場合（ビルド出力ディレクトリを`public`に変更したことで、
     Cloudflareがルートの`functions/`を検出できないケースが考えられる。§1「`wrangler.toml`のビルド設定に
     ついて」末尾の未確認点参照）、Cloudflareのデプロイログに`Functions`の検出結果が出るので確認し、
     認識されていなければCloudflareサポート文書の「Functions directory」設定、または`functions/`配置に
     関する最新のPages仕様を確認すること。
5. **本番ドメインへの反映はしないこと**: 本スライスの目的はプレビュー確認のみ。実際のユーザー向けドメインを
   Pagesに向ける操作（DNS変更・カスタムドメイン追加）は、Slice 1の検証が完了し、Yuheiが明示的に判断した後に
   別途行うこと。

---

## 5. 検証チェックリストとその結果

### スクリプトで確認済み（本PR内、Cloudflare環境不要）

| 項目 | 方法 | 結果 |
|---|---|---|
| `scripts/build_pages_public.sh`が`public/`に期待通りの13ファイルを出力する | `bash scripts/build_pages_public.sh && find public -type f` | ✅ 実行済み。`_redirects`・9個の静的ファイル・アイコン3個、計13ファイルを確認 |
| 各Pages Functionsファイルの構文が正しいES Moduleである | `node --check --input-type=module < <file>` を全6ファイルに実行 | ✅ 全ファイルOK |
| プロキシロジック（URL構築・メソッド・ボディ・ヘッダー転送・エラー処理）が正しい | `node scripts/test_pages_functions_proxy.mjs`（Cloudflare不使用、Node標準のfetch/Request/Responseのみでモック検証） | ✅ 9件すべてPASS（`/api/*`のネスト・クエリ文字列保持、`env.RENDER_ORIGIN`上書き、POST本文転送、hop-by-hopヘッダー除去、upstream障害時の502返却を含む） |
| Render側ファイル（`render.yaml`・`start.py`・`Procfile`・`wsgi.py`・`line_integration.py`）が無変更であること | `git diff --stat -- render.yaml start.py Procfile wsgi.py line_integration.py` | ✅ 差分ゼロを確認 |
| pytest全スイートで新規失敗がないこと | 下記参照 | ✅ 新規失敗ゼロ（詳細は次項） |

### pytest全体検証

本Sliceでは`.py`ファイルを一切変更していない（新規追加したのは`wrangler.toml`・`cloudflare/_redirects`・
`functions/**/*.js`・`scripts/build_pages_public.sh`・`scripts/test_pages_functions_proxy.mjs`・`.gitignore`の
1行追記・本ドキュメントのみ）。そのため本ブランチと`main`のpytest結果は構造的に一致するはずだが、念のため
両方で実測して比較した:

- 本ブランチ（`claude/cloudflare-slice1-pages-*`）: `python3 -m pytest -q --continue-on-collection-errors`
  → **13 failed, 627 passed, 2 warnings, 5 errors**
- `git stash -u`で本Sliceの全追加ファイルを一時的に退避した状態（実質`main`相当）で同コマンドを実行
  → **13 failed, 627 passed, 2 warnings, 5 errors**（完全に同一）

失敗13件・collectionエラー5件はいずれも本Slice以前から存在するもので、内容は以下（ファイル名のみ抜粋。
`archive/`・`forecast_accuracy/`配下の一部、`tests/test_accuracy_sheets_api.py`、`tests/test_line_integration.py`
の一部、および`archive/verification/`配下2件のcollectionエラーはこのサンドボックス環境が
`www.jma.go.jp`・`rishiri-kelp-forecast-system.onrender.com`への外部アクセスを許可していないことに起因する
ProxyError）。これらは本Sliceの変更と無関係であることを上記の一致比較で確認済み。

なお、タスク冒頭の指示文にある「既存の11件の失敗」という数字と、本サンドボックスで実測した13件（+5
collectionエラー）は一致していない。未確認だが、推測される理由はこのクラウドサンドボックス環境のネットワーク
許可リスト（`www.jma.go.jp`等への接続を拒否）が、過去にこの数字を確認した環境と異なる可能性があること。
重要なのは絶対数ではなく、**本Slice追加前後で完全に同一の結果になること**であり、これは上記の
`git stash`比較で実測・確認済み。

### Cloudflareへの実デプロイ後、Yuheiが手動で確認する項目（本タスクでは実行不可）

Pagesプレビュー環境（`https://<project-name>.pages.dev`）に対して:

- [ ] `/` → 利尻島昆布干場地図（`kelp_drying_map.html`）が表示される（`_redirects`経由）
- [ ] `/map`・`/drying-map`・`/mobile` → 同上が表示される
- [ ] `/dashboard` → ダッシュボードが表示される
- [ ] `/island`・`/rishiri-island` → LPが表示される
- [ ] `/offline.html` → オフラインページが直接表示される
- [ ] `/manifest.json`・`/service-worker.js`・`/favicon.svg`・`/app_icon.png`・`/all_spots_array.js` →
      いずれも200で取得できる
- [ ] 干場をクリックし、`/api/forecast`経由で7日間予報が表示される（Pages Functionsプロキシ経由でRenderへ到達）
- [ ] 「LINEで通知登録」ボタン → `https://line.me/...`へのリンクが機能する（このボタンはRenderのAPIを呼ばない、
      §1参照）
- [ ] チャットボット（💬ボタン）が動作し、`/api/spots`等のAPI呼び出しに応答する
- [ ] エマグラム（`/api/emagram`）が表示される
- [ ] 島内分布タブ（`/api/analysis/field`）が表示される
- [ ] 干場記録の登録・取得（`/record`系）が動作する
- [ ] Service Workerが正常にインストールされ（ブラウザのDevTools > Application > Service Workers）、
      オフライン時に`/offline.html`へフォールバックする
- [ ] PWAとしてインストール可能であること（`manifest.json`が正しく読み込まれる）

これらはCloudflareの実環境がなければ検証できないため、本タスクでは実行していない。Yuheiが上記手順でPagesプロジェクトを
作成した後、このチェックリストに沿って確認し、問題があれば本PRのフォローアップとして報告すること。

---

## 6. 本PRのマージだけではユーザーへの提供は変わらないことの明記

本PRが追加する`wrangler.toml`・`functions/`・`cloudflare/_redirects`・`scripts/build_pages_public.sh`は、
**Cloudflare側に何のリソースも作成しない、リポジトリ内の設定ファイルの追加のみ**である。これらをマージしても:

- Renderの配信・挙動は一切変わらない（`render.yaml`・`start.py`・環境変数・LINE Webhook URLは無変更）。
- Cloudflare Pagesプロジェクトが存在しない限り、これらの設定ファイルはどこでも実行されない。
- ユーザーが実際にアクセスするURL（`rishiri-kelp-forecast-system.onrender.com`）・挙動は本PRの前後で完全に同一。

Pagesへの実際の切替（本番ドメインをPagesへ向ける操作）は、本PRのマージ後、Yuheiが§4の手作業を行い、§5の
チェックリストで動作確認を終えた上で、別途Yuhei自身の判断で行うこと。切替の前に、旧ドメインの端末に残った乾燥記録の
送信待ちを解消する手順（`system_specification.md`「オフラインでの乾燥記録」）も必ず行うこと。
