# Cloudflare配信移行 設計確定版（Slice 0：棚卸し＋設計確定）

**作成日**: 2026-12-12
**対象コミット**: `main` @ `1bbdb76`（確認済み。下記「前提の修正」参照）
**スコープ**: ドキュメントのみ。コード変更・Cloudflareリソース作成・Renderの変更は一切行っていない。

---

## 0. 前提の修正（重要）

本タスクの依頼文は「`main` は PR #31 マージ後のコミット `1fc2869`、PR #32 は下書きのまま」と記載していたが、
この前提は依頼文が書かれた時点で既に陳腐化していた。本セッション内で PR #32（カバレッジ parity 検証）が
ユーザー本人の明示的な指示によりマージ済みであり、実際の `main` の先端は以下の通り:

```
1bbdb76 (PR #32: coverage-parity) → 1fc2869 (PR #31: monitor-compute-job) → 1050e70 (PR #30: cutover-prep)
→ d60a7c0 (PR #29) → a64d558 (PR #28)
```

`git fetch origin main && git log --oneline -5` で確認済み。本ドキュメントは `1bbdb76`（PR #31・#32 とも
マージ済み）を現状として記述する。

---

## 1. 棚卸し結果

### 1.1 `start.py` の規模

- **総行数**: 10,269行（`wc -l start.py`で実測。CLAUDE.md記載の「10,074行」から195行増加——主にPR #30のロギング追加分）
- **`@app.route`デコレータ行数**: 61（`grep -c "@app.route" start.py`で実測）
- **一意なビューハンドラ関数数**: 58（3つのパスが2つの関数へのスタックデコレータで統合されているため。
  例: `@app.route('/rishiri-island')` + `@app.route('/island')` → `rishiri_island_landing()`、
  `@app.route("/drying-map")` + `@app.route("/map")` + `@app.route("/")` → `drying_map()`）
- CLAUDE.mdの「68エンドポイント」という記載とは一致しない。61という数値はコード中の`@app.route`行の実数であり、
  68という数値がどの集計方法によるものかは**未確認**（CLAUDE.md自身が「旧『4,363行』は陳腐化していた」と
  認めている通り、この手の数値はドキュメントの中で陳腐化しやすい）。

### 1.2 全ルート一覧（61パス / 58ハンドラ）

凡例: **R**=読み取り専用（外部APIフェッチ含む）、**W**=ディスク書き込みあり、**Redis**=Upstash Redis経由、
**LINE**=line_integration.py経由、**OM**=Open-Meteo API、**JMA**=気象庁bosai API

| # | メソッド | パス | 関数 (start.py:行) | 目的 | 入出力 | 依存ストア/外部API | R/W |
|---|------|------|------|------|--------|------|-----|
| 1 | GET | `/dashboard` | `dashboard()` 533 | ダッシュボードHTML配信 | - / HTML | ローカルファイル(`dashboard.html`) | R |
| 2 | GET | `/mobile` | `mobile()` 538 | `drying_map()`を呼ぶだけ | - / HTML | 同上 | R |
| 3,4 | GET | `/rishiri-island`, `/island` | `rishiri_island_landing()` 548 | LP配信 | - / HTML | ローカルファイル(`rishiri_island_lp.html`) | R |
| 5 | GET | `/oauth/threads/callback` | `threads_oauth_callback()` 557 | Threads OAuthコード交換（管理者専用、UI未リンク） | code,error / HTML | Threads OAuth API（外部） | R（トークン交換のみ、永続化なし） |
| 6,7,8 | GET | `/drying-map`, `/map`, `/` | `drying_map()` 743 | メインUI配信 | - / HTML | ローカルファイル(`kelp_drying_map.html`) | R |
| 9 | GET | `/all_spots_array.js` | `serve_all_spots_js()` 754 | 地点配列JS配信 | - / JS | ローカルファイル(`all_spots_array.js`、`add_spot()`等が生成） | R（生成は別箇所） |
| 10 | GET | `/rishiri_wind_names.js` | `serve_wind_names_js()` 759 | v2.6.15で廃止。410 Goneを返すだけ | - / 410 | なし | R |
| 11 | GET | `/manifest.json` | `serve_manifest()` 766 | PWAマニフェスト配信 | - / JSON | ローカルファイル | R |
| 12 | GET | `/service-worker.js` | `serve_service_worker()` 773 | SW配信 | - / JS | ローカルファイル | R |
| 13 | GET | `/offline.html` | `serve_offline()` 778 | オフラインフォールバック | - / HTML | ローカルファイル | R |
| 14 | GET | `/static/icons/<path:filename>` | `serve_icon()` 783 | PWAアイコン配信 | filename / 画像 | ローカルファイル(`static/icons/`) | R |
| 15 | GET | `/favicon.svg` | `serve_favicon()` 788 | favicon配信 | - / SVG | ローカルファイル | R |
| 16 | GET | `/app_icon.png` | `serve_app_icon()` 793 | ロゴ配信 | - / PNG | ローカルファイル | R |
| 17 | GET | `/api/info` | `api_info()` 798 | API一覧（ハードコード） | - / JSON | なし | R |
| 18 | GET | `/health` | `health()` 844 | ヘルスチェック | - / JSON | なし | R |
| 19 | GET | `/api/weather` | `get_weather()` 848 | 現在天気 | lat,lon / JSON | OM | R |
| 20 | GET | `/api/jma_warnings` | `get_jma_warnings()` 888 | 気象警報 | - / JSON | JMA | R |
| 21 | GET | `/api/seasonal_outlook` | `get_seasonal_outlook()` 931 | シーズン長期予報取得 | - / JSON | **ローカルファイルのみ**(`seasonal_outlook.json`、Redis無し) | R |
| 22 | POST | `/api/seasonal_outlook` | `update_seasonal_outlook()` 952 | シーズン長期予報更新（管理者が月1回手動） | JSON / JSON | **ローカルファイルのみ・Redis無し** | **W（再デプロイで消失するリスクあり — 未確認の追加課題、本タスクのPR#32指摘と同種）** |
| 23 | GET | `/api/forecast` | `get_forecast()` 1411 | 7日間乾燥予報（本体） | lat,lon,name / JSON | OM（+summit, marine SST）、Redis（cutoverキャッシュ、デフォルトOFF）、prefetchバンドル | R |
| 24 | GET | `/api/spots` | `get_spots()` 2348 | 334地点一覧 | - / JSON | **CSVファイル** (`hoshiba_spots.csv`) | R |
| 25 | GET | `/api/integration/spots/sheets` | `get_spot_master_for_sheets()` 2374 | n8n/GAS→Sheets用地点マスタ | - / JSON | CSVファイル | R |
| 26 | GET | `/api/forecast/snapshots/sheets` | `get_forecast_snapshots_for_sheets()` 2546 | Sheets用予報スナップショット | date,spot / JSON | Redis + ローカル(forecast_history) | R |
| 27 | POST | `/api/forecast/snapshots/run` | `run_forecast_snapshot_batch()` 2567 | 予報スナップショット手動実行（管理者シークレット保護） | secret / JSON | 内部で`_save_daily_forecast_snapshot()`がRedis+ローカルに書込み | **W** |
| 28 | GET | `/api/observations/amedas/sheets` | `get_amedas_observations_for_sheets()` 2986 | Sheets用アメダス実測 | date / JSON | Redis(obs) | R |
| 29 | GET | `/api/observations/nowcast/sheets` | `get_nowcast_observations_for_sheets()` 3007 | Sheets用ナウキャスト観測 | date,spot / JSON | Redis(obs) | R |
| 30 | GET | `/api/observations/nowcast/daily-summary/sheets` | `get_nowcast_daily_summary_for_sheets()` 3026 | Sheets用ナウキャスト日次集計 | date,spot / JSON | Redis(obs) | R |
| 31 | GET | `/api/validation/forecast-precip/accuracy-by-horizon/sheets` | `get_forecast_precip_accuracy_by_horizon_for_sheets()` 3045 | Sheets用予報精度（降水・ホライズン別） | target_date,max_days_ahead,spot / JSON | Redis(obs)+ローカル(forecast_history) | R |
| 32 | GET | `/spots` | `get_spots_legacy()` 3071 | `/api/spots`への内部リダイレクト（互換） | - / JSON | CSVファイル | R |
| 33 | GET | `/favorites` | `get_favorites()` 3076 | 廃止機能のプレースホルダ（空配列を返すだけ） | - / JSON | なし | R |
| 34 | GET | `/forecast` | `get_forecast_legacy()` 3081 | `/api/forecast`への内部リダイレクト（互換） | - / JSON | 同`get_forecast()` | R |
| 35 | POST | `/add` | `add_spot()` 3094 | **新規干場追加** | lat,lon,town,district,buraku / JSON | **CSVファイルへ`df.to_csv()`（Redis無し）+ KML/JS再生成** | **W（ephemeral disk。PR #32で指摘済みの根本問題）** |
| 36 | POST | `/delete` | `delete_spot()` 3161 | 干場削除（3条件制限） | name / JSON | CSVファイルへ`df.to_csv()`（Redis無し）+ KML/JS再生成、判定にRedis(LINE登録)・records・edit_locks使用 | **W（同上のephemeral diskリスク）** |
| 37 | GET | `/api/validation/accuracy/sheets` | `get_accuracy_for_sheets()` 3734 | Sheets用精度フラットデータ | days,spot,has_record / JSON | Redis(feedback) | R |
| 38 | GET | `/api/validation/accuracy/reliability` | `get_accuracy_reliability()` 3972 | 予報信頼度・網羅性 | days,recent_days,spot,has_record / JSON | Redis(feedback) | R |
| 39 | GET | `/api/validation/accuracy/sheets/summary` | `get_accuracy_sheet_summaries()` 3998 | Sheets用精度サマリ（グラフ用） | days,spot,has_record / JSON | Redis(feedback) | R |
| 40 | POST | `/record` | `add_record()` 4175 | 乾燥記録の追加・更新 | name,date,result,... / JSON | **RECORD_FILE（ローカル`.to_csv()`、ただしRedis `_records_redis_save()`で主永続化あり）** | **W（Redisバックアップあり）** |
| 41 | GET | `/record/<name>/<date>` | `get_record()` 4280 | 記録取得 | name,date(path) / JSON | `_load_records()`（Redis優先） | R |
| 42 | DELETE | `/record/<name>/<date>` | `delete_record()` 4331 | 記録削除（管理者シークレット保護） | name,date(path) / JSON | RECORD_FILE + Redis | **W** |
| 43 | GET | `/api/records/recent` | `list_recent_records()` 4362 | 直近記録一覧（管理者専用） | hours / JSON | `_load_records()` | R |
| 44 | GET | `/api/terrain/<spot_name>` | `get_terrain_info()` 4382 | 地形補正値 | spot_name(path) / JSON | OM Elevation API | R |
| 45 | GET | `/api/analysis/field` | `get_analysis_field()` 6271 | 島内分布図（score/wind/humidity/temperature/solar/precipitation） | type,day,hour / JSON | Redis+メモリキャッシュ（`_field_cache_get/set`）、OM | R |
| 46 | GET | `/api/analysis/contours` | `get_contour_analysis()` 6400 | 旧等値線解析（温度/湿度/気圧/風等は**410 Gone**、海域波高のみ稼働） | type,time / JSON | Marine API（波高系のみ） | R |
| 47 | GET | `/api/emagram` | `get_emagram_data()` 7012 | エマグラム用気温・露点鉛直プロファイル | lat,lon,time,補正パラメータ / JSON | OM Pressure Level API | R |
| 48 | GET | `/api/forecast_calibration` | `get_forecast_calibration()` 7223 | 等値線解析の信頼度重み | - / JSON | ローカルファイル(`era5_contour_correlation_results.json`、静的・読取専用) | R |
| 49 | GET | `/api/validation/accuracy` | `get_forecast_accuracy()` 7268 | 予報精度検証（アメダスとの比較） | days,spot / JSON | ローカル(amedas_data, forecast_history)、`_feedback_log_redis_restore()`でRedis復元 | R（内部でRedis復元の副作用あり） |
| 50 | GET | `/api/fix-amedas-wind-units` | `fix_amedas_wind_units()` 7654 | 風速単位（km/h→m/s）補正の管理エンドポイント | apply / JSON | Redis(obs)主、ローカルファイル副 | **W（apply=1時。デフォルトdry-run）** |
| 51 | GET | `/api/collect_amedas` | `collect_amedas()` 7718 | アメダスデータ手動収集 | days,offset,spot,dates / JSON | OM経由で収集→Redis(obs)+ローカル保存 | **W** |
| 52 | GET | `/api/integrity_check` | `get_integrity_check()` 7769 | 精度データ整合性チェック | date,force / JSON | Redis(obs)キャッシュ | R（キャッシュ書込み副作用あり） |
| 53 | GET | `/api/amedas/realtime` | `get_amedas_realtime()` 8283 | アメダスリアルタイム値 | - / JSON | JMA bosai API | R |
| 54 | GET | `/api/nowcast/precip` | `get_nowcast_precip()` 8470 | 高解像度降水ナウキャスト | - / JSON | JMA 高解像度ナウキャストタイルAPI | R |
| 55 | GET | `/api/analysis/spot-differences` | `get_spot_weather_differences()` 8510 | 干場間気象差異分析 | ref_lat,ref_lon,spots / JSON | OM Elevation API | R |
| 56 | POST | `/line/webhook` | `line_webhook()` 10200 | LINE Platform Webhook受信 | LINEイベントJSON / 200 | `line_integration.handle_webhook()`→Redis(LINE subscriptions)、応答はLINE Messaging API | **W（署名検証つき）** |
| 57 | GET | `/api/line/status` | `line_status()` 10207 | LINE連携状態（管理者シークレット保護） | - / JSON | `line_integration.get_status()` | R |
| 58 | GET,POST | `/api/line/debug` | `line_debug()` 10217 | Upstash接続診断（シークレット保護） | - / JSON | Upstash Redis | R |
| 59 | GET | `/api/line/subscriptions_summary` | `line_subscriptions_summary()` 10224 | 登録件数サマリ（マスク済み、認証不要） | - / JSON | `line_integration.load_subscriptions()`(Redis) | R |
| 60 | POST | `/api/line/notify` | `line_notify()` 10252 | LINE配信トリガ（Render Cron/管理者用） | - / JSON | `line_integration.handle_notify()`→LINE Messaging API push | **W（外部API呼出・副作用あり）** |
| 61 | POST | `/api/line/setup-richmenu` | `line_setup_rich_menu()` 10259 | LINEリッチメニュー作成・差し替え（シークレット保護） | secret / JSON | `line_integration.handle_setup_rich_menu()`→LINE API | **W** |

**集計**: 61パス中、明確に書き込みを行うもの（CSV/Redis/外部API副作用）は **13**、読み取り専用（配信・計算・外部APIフェッチのみ）は **48**。
うち `/add` と `/delete` の2つが「ローカルディスクのみでRedisバックアップが無い」構造的リスクを持つ（PR #32で指摘済み）。
`/api/seasonal_outlook`（POST）も同種のリスクを持つことが本棚卸しで新たに判明した（**未確認扱いとしていたCLAUDE.mdの
通知システム節には記載なし。本タスクでは修正せず、Slice 2の対象候補として記録するのみ**）。

### 1.3 静的ファイルと配信方法

| ファイル | 配信ルート | 生成元 |
|---|---|---|
| `kelp_drying_map.html`（約386KB） | `/`, `/map`, `/drying-map`, `/mobile`(経由) | 手書き（Claude Codeによる編集）。生成スクリプトなし |
| `dashboard.html` | `/dashboard` | 同上 |
| `rishiri_island_lp.html` | `/rishiri-island`, `/island` | 同上 |
| `offline.html` | `/offline.html` | 同上 |
| `all_spots_array.js`（約42KB） | `/all_spots_array.js` | **`sync_js_array_file()`（start.py:464-500）が`hoshiba_spots.csv`から生成し、ローカルディスクへ`open(..., 'w')`で書込み。呼び出し元は`sync_all_files_from_csv()`（start.py:503-529）で、現在これを呼ぶのは`add_spot()`（start.py:714）のみ** |
| `hoshiba_spots_named.kml` | 配信ルートなし（Google Earth用、ダウンロード想定） | `sync_kml_file()`（start.py:430-462）、同じく`add_spot()`経由 |
| `manifest.json` | `/manifest.json` | 手書き。`add_spot()`等では更新されない静的ファイル |
| `service-worker.js` | `/service-worker.js` | 手書き。キャッシュバージョン文字列をCLAUDE.mdのルール2に従い手動更新 |
| `static/icons/*` | `/static/icons/<path:filename>` | 手書き（`icon-192x192.png`, `badge-72x72.png`, `icon.svg`） |
| `favicon.svg`, `app_icon.png` | `/favicon.svg`, `/app_icon.png` | 手書き |

**結論**: `all_spots_array.js`は唯一「リクエスト時ではなく書き込みイベント時（`/add`呼び出し時）に再生成される」動的生成物であり、
それ以外の静的ファイルはすべて手書きで配信されるだけの単純な静的配信。Pages移行時、`all_spots_array.js`の生成タイミング
（CSV書き込みと同時）をどう再現するかが論点になる（§3.2で後述）。

### 1.4 `start.py`内の全ディスク書き込み箇所（grep実測、38箇所）

`open(...'w'` / `with open(` / `.to_csv(` / `.to_json(` / `os.makedirs` を検索した結果の主要箇所（重複する定型コードは集約）:

| 行 | 対象 | Redisバックアップ有無 |
|---|---|---|
| 82 | `os.makedirs(LOCK_DIR)`（起動時、`edit_locks/`） | 無し（5分ロック、消失許容設計） |
| 455 | `sync_kml_file()`: `KML_FILE`へ書込み | **無し** |
| 494 | `sync_js_array_file()`: `JS_ARRAY_FILE`へ書込み | **無し** |
| 962 | `update_seasonal_outlook()`: `SEASONAL_OUTLOOK_FILE`へ書込み | **無し（新たに判明した課題）** |
| 973, 1002 | `_save_forecast_history()`: ローカルJSON（副）+ Redis（主、`forecast:hist:*`） | **有り**（ローカルは副） |
| 3135, 3260 | `add_spot()`/`delete_spot()`: `CSV_FILE`へ`df.to_csv()` | **無し（PR #32で指摘済みの根本問題）** |
| 3377, 4255, 4344 | `RECORD_FILE`へ`.to_csv()` | **有り**（`_records_redis_save()`で主永続化） |
| 3490, 3562, 4141, 8204 | `FEEDBACK_FILE`へ書込み | **有り**（`_feedback_log_redis_save()`） |
| 7290, 7530 | `AMEDAS_DATA_DIR`の`os.makedirs` | - |
| 7596, 7697 | アメダスJSON（ローカル、副） | **有り**（`_obs_redis_set()`が主） |

**結論**: 38箇所のうち、**Redisバックアップが無く再デプロイで消失するのは `hoshiba_spots.csv`／KML／JS（地点マスタ3ファイル、
`add_spot`/`delete_spot`が書く）と `seasonal_outlook.json`（月1回の管理者更新）の計4ファイル系統**。他はRedisが主、
ローカルは副（デプロイ跨ぎで消えても実害が無い設計）。これがCloudflare移行の動機（`add_spot()`問題）の正確な範囲。

### 1.5 外部サービス依存

| サービス | 用途 | アクセス方法 | 利用ルート数 |
|---|---|---|---|
| Open-Meteo API | 天気・予報・標高・海洋(SST)・気圧面データ | `requests.get()`、`om_host()`でホスト切替、APIキーはクエリ文字列 | 多数（`/api/weather`, `/api/forecast`, `/api/terrain/*`, `/api/emagram`, `/api/analysis/*`, `/api/collect_amedas`等） |
| JMA (気象庁) bosai API | 警報・アメダスリアルタイム・高解像度降水ナウキャスト | `requests.get()`、公開JSON/タイルAPI、認証不要 | `/api/jma_warnings`, `/api/amedas/realtime`, `/api/nowcast/precip` |
| Upstash Redis | 地点登録(LINE)・記録・精度フィードバック・観測データ・予報cutoverキャッシュ・島内分布キャッシュの永続化 | **REST API**（`UPSTASH_REDIS_REST_URL`+`UPSTASH_REDIS_REST_TOKEN`、`requests`経由。TCPクライアント不使用） | 非常に多数（LINE系、精度系、観測系、`/api/analysis/field`） |
| LINE Messaging API / Webhook | 通知配信・Webhook受信・リッチメニュー | `line_integration.py`経由 | `/line/webhook`, `/api/line/*` |
| Google Sheets API | 精度・予報データのダッシュボード化 | **start.py自体はSheetsにアクセスしない**。別スクリプト`rishiri_sheets_sync.py`が`google-auth[requests]`のサービスアカウントJWTで直接Sheets REST APIを叩き、`start.py`の`/api/*/sheets`エンドポイント群を**読みに来る**（n8nから移行済み、GitHub Actions `rishiri-sheets-sync.yml`が1日2回実行） | `/api/*/sheets`系8ルート（Sheets側からのpull対象） |
| Open-Meteo Marine API | 海面水温(SST)・波高 | `fetch_marine_data()` | `/api/analysis/contours`（波高系）、`get_forecast()`内のSST |
| Threads OAuth | （管理者専用、本番導線とは無関係） | 直接`requests` | `/oauth/threads/callback`のみ |

**重要な修正点**: 設計案の「⑤ 精度データ（Google Sheets）へのアクセス方法（サービスアカウント認証をWorkersから）」という
前提は**不正確**。サービスアカウント認証は現在もこれからも**Flaskアプリ（将来Workers）側では発生しない**——GitHub Actions
側が持つ認証情報で、Flask/Workersが提供する読み取り専用JSON APIを外側からpullする一方向の構造。Workers移行後も
`rishiri-sheets-sync.yml`が向き先のURLをRender→Workersに変えるだけで済む（詳細は§3.5）。

### 1.6 `render.yaml`の全内容

```yaml
services:
  - type: web
    name: rishiri-kelp-forecast-system
    env: python
    region: oregon
    plan: free
    buildCommand: apt-get install -y fonts-noto-cjk && pip install -r requirements.txt
    startCommand: gunicorn wsgi:app --bind 0.0.0.0:$PORT --workers 1 --timeout 300
    healthCheckPath: /health
    autoDeploy: true
    envVars:
      - key: FLASK_ENV
        value: production
      - key: PYTHON_VERSION
        value: 3.11.0
```

- **`disk:`（永続ディスク）ブロックは存在しない** — Render無料プランはディスクを永続化しない設計で、これが
  `add_spot()`問題の直接原因。
- `region: oregon`（米国西海岸）。日本からの距離を考えると、Cloudflare Workersの東京PoP移行はレイテンシ改善として実質的な効果がある。
- `autoDeploy: true` — `main`へのマージごとに自動的に再デプロイされ、その都度ディスクがリセットされる。
- `workers: 1`（単一Gunicornワーカー）。これが`/api/collect_amedas`の長時間実行がアプリ全体をブロックしていた
  既知のインシデント（CLAUDE.md 2026-08-09の注記）の原因。
- Upstash Redis・LINE・Google関連のシークレットは`render.yaml`に書かれておらず、Render側のEnvironment Variables画面で
  個別管理されている（本ドキュメントでは値を扱わない）。

### 1.7 既存のCloudflare関連設定

- `wrangler.toml`はリポジトリ内に**存在しない**（`find . -iname "wrangler.toml"`で確認、結果ゼロ件）。
- 既存のWorker/D1/R2設定への参照も、コード・ワークフロー・ドキュメントのいずれにも**見つからなかった**。
- つまり、Cloudflare移行はこのリポジトリにとって完全に新規の構成であり、移行済みの部分的な実装は存在しない。

---

## 2. 設計案からの変更点とその理由

依頼文の設計案（概要節の目標形テーブル・要決定事項・スライス計画）を棚卸し結果と照合した結果:

| 設計案の要素 | 検証結果 | 判定 |
|---|---|---|
| Flaskモノリス→Workers薄いAPI、ライブ計算なし | 61ルートのうち48が読み取り専用で、計算はOpen-Meteo等の外部APIフェッチ＋その場の算術（地形補正・方位角等）に限られる。**事前生成を読むだけ**にできるのは本質的に`/api/forecast`・`/api/analysis/field`のみ（他はそもそも軽量な配信・変換ルート）。ただしLINE/精度系・管理系ルートは「事前生成を読む」ものではなく、Workers上でもほぼ同じロジックを動かす必要がある | **概ね正しいが、「薄いAPI」が指す範囲は`/api/forecast`系に限定すべき。他ルートは移植（ポート）の方が正確** |
| PWA・静的ファイル→Pages | ほぼ正しい。ただし`all_spots_array.js`が書き込みイベント時に再生成される動的ファイルである点は要対応（§3.2） | **要修正（1ファイルだけ例外あり）** |
| `hoshiba_spots.csv`・terrain DB→D1 | `rishiri_terrain.db`は読み取り専用のSQLiteルックアップ（`spot_elevation.py`、書き込みなし）であり、D1互換性は高い。`hoshiba_spots.csv`は`add_spot()`/`delete_spot()`が書き込む可変データで、これがD1移行の主目的（ephemeral disk問題の解消）に合致 | **正しい。優先度が異なる2種（読取専用DB／可変地点マスタ）を区別して記述すべき** |
| 生成物・予報JSON→R2（またはRedis継続） | 現在のRedisアクセスは**REST API経由**（TCP Redisクライアント不使用）であり、これはWorkersの`fetch()`から直接呼べる形。R2化は「バッチの書込み先変更」を要する一方、Redis継続はコード変更ゼロで済む。決定材料は読み取り量とPAYG実コスト（§3の決定事項1で詳述） | **選択の構造は正しいが、「Redis継続」側の実装コストがほぼゼロである点を強調すべき** |
| LINE Webhook・通知→Workersエンドポイント | `line_integration.py`は3,590行の独立モジュールで、Redis REST・LINE Messaging APIともにHTTPベース。Workers移植の障壁は低い | **正しい** |
| 予報計算→GitHub Actionsバッチ（変更なし） | `jobs/compute_forecast.py`は既に本番書込みをフラグでオプトインできる状態（PR #30）。本移行では計算層に触れない | **正しい（本タスクでも一切変更していない）** |
| Google Sheetsへのアクセス（決定事項5） | start.py自身はSheetsにアクセスしていない。GitHub Actions側のサービスアカウント認証であり、Workers移行後も変更不要 | **誤り。詳細は§3.5で訂正** |

---

## 3. 要決定事項の整理

### 3.1 決定事項1: 予報の読み取り経路（Redis REST vs R2）

**現状**: `start.py`のRedisアクセスは全箇所が`UPSTASH_REDIS_REST_URL`+`UPSTASH_REDIS_REST_TOKEN`によるHTTPS REST API
呼び出し（`requests.get/post`）であり、TCPベースのRedisクライアントは使われていない。この事実はWorkers移行にとって
重要: WorkersはTCP接続を張れないため、**Redis TCPクライアントなら使えなかったが、REST API方式ならWorkersの`fetch()`
からそのまま使える**。

**(A) Workers→Redis REST（バッチ変更なし）**
- 実装コスト: 最小（既存のREST呼び出しパターンをWorkers側のJS/Pythonに移植するだけ）
- リスク: 読み取り帯域がUpstash PAYG課金対象。CLAUDE.md・依頼文に「10GB超過の前例あり」という記載があるが、
  本棚卸しでは実際の読み取り量（バイト数・リクエスト数の実測値）を**確認できなかった**。Upstashのダッシュボード
  またはRender環境変数経由の利用量ログにアクセスする必要があり、本タスクのスコープ（コードを読むだけ）では取得不能。

**(B) バッチ→R2書込み、Workers→R2読み取り**
- 実装コスト: `jobs/compute_forecast.py`の書込み先をRedisからR2へ変更する必要があり、計算層への変更が発生する
  （本来この移行は「計算層は変更しない」という原則に反する——書込み先の変更は計算ロジックの変更ではないが、
  PR作成・レビューの対象が増える）
- メリット: R2はCloudflareのエグレス無料。読み取り量に対するコスト上限がない。

**推奨**: **(A) Redis RESTを継続**。理由: (1) 実装コストがほぼゼロで、Slice 3のリスクを最小化できる、
(2) 計算層（`compute_forecast.py`）に触れずに済み、「計算ロジックは変更しない」という本移行全体の原則に最も合致する、
(3) 実際のPAYG読み取り量を確認した上で問題があれば、Slice 3実施**後**にR2への切替を別スライスとして追加すればよく、
先行してR2化する理由がない。

**未決定として残すべき情報**: Upstashの現在の読み取りバイト数/月（Upstashダッシュボードで確認可能、本タスクのスコープ外）。
Slice 3着手前にYuhei本人が確認することを前提条件とする。

**決定（2026-12-13、Yuhei）**: **(A) WorkersがUpstash RedisをRESTで読む**、に確定。
理由: 読み取りは地点タップごとの1回GETで月あたり数MB〜数十MB規模の見込みであり、PAYG課金上の懸念は小さいと判断。
バッチ側（`jobs/compute_forecast.py`）の変更も不要——上記(A)の実装コスト評価どおり、計算層に一切触れずに
Slice 3（`functions/api/forecast.js`、`docs/cloudflare_slice3_forecast_setup.md`）を実装できた。
(B) R2化は見送り、将来PAYG実測値に問題が出た場合のみ別スライスとして再検討する。

### 3.2 決定事項2: 地点ストア（D1 vs 現状維持）

**現状**: `hoshiba_spots.csv`が単一のソースであり、`all_spots_array.js`と`hoshiba_spots_named.kml`は
`sync_all_files_from_csv()`（start.py:503）経由でCSVから都度再生成される派生物。`/api/spots`・PR #32で確認した
バッチ側(`jobs/compute_forecast.py`の`load_spots()`)もすべて同じCSVを読む。

**推奨**: **D1を第一候補として確定**。理由: (1) `add_spot()`/`delete_spot()`のephemeral disk問題を解消できる唯一の
現実的な手段、(2) SQLite互換なので既存のCSV→行構造の移植が単純、(3) `all_spots_array.js`の生成はD1からの
クエリ結果をWorkers側で都度組み立てる（または短TTLキャッシュする）ことで、「書き込みイベント時にファイルを再生成する」
という現在の設計を「リクエスト時にD1から組み立てる」設計に置き換えられ、構造が単純化する。

**残る検討点（Slice 2着手時に詳細化）**: `hoshiba_records.csv`（記録データ）は既にRedisが主永続化先であり、
D1化の優先度はCSV地点マスタより低い。Slice 2はまず地点マスタ（`hoshiba_spots.csv`）のみを対象とすべき。

### 3.3 決定事項3: ドメイン

**未確認（情報不足）**: 現行は`rishiri-kelp-forecast-system.onrender.com`固定。カスタムドメインの有無・取得状況は
コードベースからは確認できない情報（DNS設定はリポジトリ外）。

**推奨**: 段階移行の原則（並行稼働→切替）に従えば、**Slice 1〜3の間は`onrender.com`のまま進め、Slice 4の切替直前に
カスタムドメインを用意する**のが最もリスクが低い。理由: 中間スライスで毎回ドメインを切り替えると、LINE Webhook URL・
フロントの絶対パス参照（もしあれば）等、ドメインに依存する箇所を複数回更新する手間が生じる。カスタムドメインの
要否・取得状況はYuhei本人への確認が必要（**未決定**）。

### 3.4 決定事項4: LINE Webhook URLの切替手順とタイミング

**依頼文の通り、これはYuhei本人がLINE Developersコンソールで行う手作業**であり、本タスクではコードもワークフローも
変更していない。棚卸しで確認した事実: `line_webhook()`（start.py:10200）は`line_integration.handle_webhook()`を
呼ぶだけの薄いルートで、署名検証（X-Line-Signature）はそのハンドラ内で行われる。Workers移行時にこのルートを
Workers側に実装した後、LINE Developersコンソールの「Webhook URL」設定をRenderのURLからWorkersのURLに変更する
一手作業で切替が完了する。

**推奨**: Slice 4で、Webhook受信ロジックをWorkersに実装し、**RenderとWorkersの両方で受信可能な状態を作った上で**
Yuhei本人がLINE Developersコンソールで切替える。切替後、Render側のルートは削除せず一定期間残し（ロールバック用）、
問題がなければSlice 4の最後にRender解約と同時に撤去する。

### 3.5 決定事項5: 精度データ（Google Sheets）へのアクセス方法 — 訂正

依頼文は「サービスアカウント認証をWorkersから」行う前提だったが、**棚卸しにより誤りと判明**。実際の構造:

```
GitHub Actions (rishiri-sheets-sync.yml, 1日2回)
  └─ rishiri_sheets_sync.py が GOOGLE_SERVICE_ACCOUNT_JSON シークレットでJWT取得
       └─ Google Sheets REST API へ書込み（push）
       └─ 同時に Render の /api/*/sheets 系エンドポイント群へ GET（pull元）
```

Flask（将来Workers）側はGoogle認証を一切持たず、ただの読み取り専用JSON APIを公開しているだけ。したがって
**Workers移行後も、`rishiri_sheets_sync.py`のベースURLをRenderのURLからWorkersのURLに変更するだけで良く、
新たな認証実装は不要**。これはSlice 1〜4のいずれかで`/api/*/sheets`系ルートがWorkersに移った時点で、
GitHub Actions側のワークフロー定義（1行のURL変更）を追従させるだけで完了する、低リスクな変更。

---

## 4. 確定したスライス計画

| スライス | 対象 | 前提条件 | 検証方法 | ロールバック方法 |
|---|---|---|---|---|
| **Slice 0**（本タスク） | 棚卸し＋設計確定（ドキュメントのみ） | なし | このPRのレビュー | PRをマージしない選択肢がロールバック |
| **Slice 1** | 静的配信をPagesへ（`kelp_drying_map.html`・`dashboard.html`・`rishiri_island_lp.html`・`offline.html`・`manifest.json`・`service-worker.js`・`static/icons/*`・`favicon.svg`・`app_icon.png`）。APIは全ルートRenderのまま、フロントのAPI呼び出し先はRenderの絶対/相対URLを維持 | Slice 0のドキュメントがマージ済み。Pagesプロジェクト作成（Cloudflareリソース作成はSlice 1実施時に行う、本タスクでは行わない） | PagesのプレビューURLで実アプリの全機能（地図・エマグラム・チャットボット・LINE登録導線）を手動確認してから本番ドメインを切替 | PagesからRenderへDNS/ドメインを戻すだけ（Render側は無変更のため即時復帰可能） |
| **Slice 2** | 地点ストアをD1へ移行（`hoshiba_spots.csv`→D1テーブル）。`/api/spots`・`/add`・`/delete`をWorkersへ移植し、`all_spots_array.js`相当のレスポンスをD1クエリから都度組み立てる | Slice 1完了（静的配信が安定稼働） | 既存CSVとD1の内容が一致することをSlice実施時に検証（件数・座標の完全一致）。`tests/test_coverage_parity.py`相当のテストをD1版に拡張 | D1書込みを停止し、`/add`・`/delete`をRenderのCSV版に戻す（D1とCSVを一定期間並行稼働させ、切替フラグで即時戻せる設計にする） |
| **Slice 3** | `/api/forecast`の読み取り経路をWorkersへ（フラグ／カナリア付き、Renderをフォールバックに）。決定事項1（Redis REST継続、§3.1）が前提 | Slice 2完了、かつYuhei本人がUpstash実読み取り量を確認済み（§3.1の未決定事項解消） | カナリア地点（既存の`LINE_WEB_FORECAST_CANARY_SPOT_IDS`相当の仕組みを再利用）で少数地点から段階的に流量を移す。既存の`compute_forecast.py`のシャドー比較の仕組み（PR #28〜#30で実証済み）をWorkers版にも適用 | カナリアフラグをOFFに戻すだけでRenderへ即時フォールバック |
| **Slice 4** | 残ルート（LINE・精度・分析・管理系すべて）をWorkersへ移植＋カットオーバー＋Render解約。Workers側の監視（`jobs/monitor_compute_forecast.py`相当の仕組みをWorkers向けに追加）も実装 | Slice 3が一定期間安定稼働 | LINE Webhook URL切替（Yuhei本人の手作業、§3.4）後、実際のLINE通知フローをテスト用アカウントで確認。Google Sheets同期（§3.5）のURL追従を確認 | Render解約前に十分な並行稼働期間を置く。解約は最後の、かつ一方向の操作のため、他のすべてのロールバック手段を使い切った後にのみ実施 |

各スライスは「前のスライスが安定稼働してから次に着手する」段階的移行（並行稼働→切替）を徹底する。本ドキュメントの
決定事項1・3は一部未決定のまま残しており、該当スライス（3・4）着手前にYuhei本人の追加確認を前提条件としている。

---

## 5. 次スライス（Slice 1）着手条件

1. 本PR（Slice 0設計ドキュメント）がマージされていること。
2. Cloudflareアカウント（Yuhei本人のアカウント、ID `e8016822eaae3c10116082120e9a6256`）でPagesプロジェクトを
   作成する準備ができていること（Workers Paid $5/moは既にCloudflare側で契約済みという前提——未確認、Yuhei本人に確認要）。
3. Slice 1はAPIを一切変更しないため、Render側の`render.yaml`・環境変数・LINE Webhook URL等は無変更のまま進められる
   ——つまりSlice 1に着手するための追加確認事項は実質的に「Cloudflareリソースを作成する許可」のみ。
4. Slice 1の検証観点（§4のテーブル）に従い、Pagesのプレビュー環境で本番と同等のユーザーフロー
   （地図表示・干場選択・LINE登録ボタン・チャットボット・エマグラム・島内分布タブ）を一通り手動確認できる体制を用意する。

---

## 付録: 未確認事項一覧

- CLAUDE.mdの「68エンドポイント」という数値の算出方法（本棚卸しの61という`@app.route`行数と相違する根拠）。
- Upstash Redisの現在の実際の読み取りバイト数/月（決定事項1の判断材料）。
- カスタムドメインの取得状況・取得予定（決定事項3）。
- Cloudflare Workers Paid（$5/mo）の契約が既に完了しているか。
- `/api/seasonal_outlook`（POST）がローカルディスクのみでRedisバックアップが無い点について、これまで実害
  （月1回更新が再デプロイで消えた事例）が発生したことがあるかどうか。
