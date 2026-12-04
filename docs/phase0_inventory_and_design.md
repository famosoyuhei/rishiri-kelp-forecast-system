# Phase 0: 責務棚卸しと分離設計書

**作成日**: 2026-12-04
**対象コミット**: `084eaf2`（ブランチ `claude/confident-ramanujan-qzdp1g` 分岐元）
**位置づけ**: 来シーズン進化（段階的完全移行）の **フェーズ0**。本ドキュメントは調査・設計のみであり、
**本番コード（start.py ほか）は一切変更していない**。

**確定方針（前提）**:
- 予報計算 → GitHub Actions バッチへ分離
- 配信・API・AI層 → Cloudflare（Workers / Pages / D1 / R2）へ移行
- Render は切替までの橋渡し

**きっかけ**: Render Starter（512MB）上で稼働する `start.py`（本調査時点で **10,074行**、CLAUDE.md記載の
「4,363行」は旧版の数値で大幅に食い違っている＝ドキュメントの陳腐化がそれ自体リスクの一つ）が
2026-12-04にOOM再起動を起こした。

---

## 0. 調査方法と前提の補足（最初に共有する発見）

このドキュメントを書く前提として、CLAUDE.md の記述と実コードの間に **無視できない食い違い** が複数見つかった。
設計の土台にする前にまずここを共有する。

| CLAUDE.md の記述 | 実コードの事実 | 影響 |
|---|---|---|
| 「メインファイル: start.py（4,363行）」 | 実際は **10,074行**（2.3倍） | 「4,500行を超えたら分割検討」はすでに大幅に超過済み |
| 「API エンドポイント（13個）」 | 実際は **`@app.route` が68個** | ドキュメントの実装率・API一覧は信頼できない。本棚卸しが実質的な一次情報になる |
| モバイル版は `mobile_forecast_interface.html` | `/mobile` ルートは実際には `drying_map()` を呼び、`mobile_forecast_interface.html` はコード中のコメントで明示的に「legacy mock input screen」と呼ばれ **配信されていない** | CLAUDE.md「よくある作業」セクションが誤誘導になる |
| n8n経由でGoogle Sheets連携 | 実際は `rishiri_sheets_sync.py` + GitHub Actions (`rishiri-sheets-sync.yml`) が **n8nを置き換え済み**（yaml内コメント "Replaces the n8n sync"）。`docs/n8n_*.json` はもう使われていない可能性が高い（要確認） | n8n関連ドキュメント（`docs/N8N_*.md`）は陳腐化の疑い |
| `render.yaml` に `plan: free` | ユーザー説明では「Render Starter（512MB）」 | render.yaml はダッシュボード設定と食い違っている可能性（要確認） |
| requirements.txt に `xarray`, `netCDF4`, `scikit-learn`, `cdsapi`, `openai`, `joblib`, `psutil`, `geopy`, `schedule` | **start.py / line_integration.py / wsgi.py / jobs/ のいずれからも importされていない**（archive候補の研究スクリプトのみが使用） | 本番コンテナに不要な重量級ライブラリが毎回インストールされている。OOMの直接原因ではないが、ビルド時間・ディスク・イメージサイズに無駄があり、per-process importがゼロでも「本番と研究の依存が1つのrequirements.txtに混在」というリスクの温床 |

これらは **start.py 自体のロジックの問題ではなく、ドキュメントと依存管理の陳腐化** の問題であり、
分離作業を始める前に別タスクとして直すべき（本書の対象外、対応方針は §4.4 参照）。

---

## 1. start.py の責務マップ

### 1.1 起動時に常駐する要素（import 〜 モジュールロード時点で確定）

`wsgi.py` が `from start import app, _start_background_threads` を実行し、`_start_background_threads()` を
呼んだ時点（gunicornワーカー起動時）で以下が常駐する。

| 要素 | 内容 | メモリ/起動コスト |
|---|---|---|
| import | `numpy`, `pandas`, `scipy.optimize.fsolve`, `flask`, `flask_cors`, `flask_limiter` | pandas/numpyは常時ロード。render-keepalive.ymlのコメントが「heavy pandas/numpy/scipy dependencies」によるコールドスタート遅延を明記しており、**運用者自身がこれを認識済み** |
| Flask app + CORS + Limiter | `app = Flask(__name__)`、CORS許可オリジン固定、`flask_limiter.Limiter`（Upstash Redisまたはin-memory） | 軽量 |
| グローバル辞書/キャッシュ | `_THREADS_OAUTH_CODE_CACHE`, `_AMEDAS_RT_CACHE`, `_NOWCAST_CACHE` など、プロセス生存期間中保持されるin-memory dict | リクエスト数に応じて増える可能性（TTLはあるが明示的なLRU上限なし） |
| `ThetaECorrector` クラス定義 | クラス自体は軽いが、インスタンス化のたびに `scipy.optimize.fsolve` を呼ぶ | リクエスト時コストに寄与 |
| 定数・パス定義 | `CSV_FILE`, `RECORD_FILE`, `KML_FILE`, `JS_ARRAY_FILE`, `FORECAST_HISTORY_DIR`, `AMEDAS_DATA_DIR`, `LOCK_DIR` など。`LOCK_DIR` は `os.makedirs` を起動時に実行 | ディスクI/O前提（§4.3のリスク） |
| **バックグラウンドスレッド6本**（`_start_background_threads()`） | ①AMEDAS収集@03:00 ②LINE夕方通知@16:00 ③LINE朝通知@01:30 ④予報スナップショット@16:20 ⑤整合性チェック@05:00 ⑥ナウキャスト観測@04:00-16:00/10分毎 | **daemon=True の無限ループスレッドが6本、1 workerプロセス内に常駐**。各スレッドは`time.sleep`で待機し発火時にのみ重い処理（pandas DataFrame生成、Open-Meteo一括取得等）を行うが、**6本同時に待機中でもスレッドスタック・GILコンテキストは常時消費**。OOM調査の際はまずこれらの発火タイミング重複を疑うべき |

### 1.2 責務ブロック一覧

`start.py` の関数・クラス（top-level定義 214個、`@app.route` 68個）を責務別に分類する。
（行番号は本調査時点のコミット `084eaf2` 基準）

| 責務カテゴリ | 代表関数（行番号） | 概要 | 重いライブラリ | 常駐/リクエスト時 |
|---|---|---|---|---|
| **気象データ取得** | `get_weather`(845), `get_elevation`(1878), `_seed_canary_elevations`(1829), `fetch_pressure_level_data`(4263), `fetch_marine_data`(4305), `get_sea_surface_temperature`(9462), `_fetch_jma_amedas_realtime`(8022), `get_amedas_realtime`(8092), `_fetch_nowcast_precip_rishiri`(8200), `_parse_hrpns_pixel`(8131: PNGバイナリをゼロ依存で手動デコード), `_fetch_open_meteo_multi`(4883), `_collect_amedas_from_openmeteo`(7332), `collect_amedas`(7527), `fix_amedas_wind_units`(7463) | Open-Meteo / JMAアメダス / JMA高解像度ナウキャスト / 気圧面・海面水温の外部API呼び出しとレスポンス整形 | `requests`（API呼び出し）, `numpy`(配列処理一部) | **リクエスト時**＋一部は③⑥のスケジュールスレッドから定期実行 |
| **予報計算（コア）** | `get_forecast`(1267, **430行の巨大関数**), `calculate_enhanced_drying_score`(1723), `apply_terrain_correction_to_grid`(2008), `ThetaECorrector`(113), `_compute_foehn_intensity_hours`(5202), `_get_summit_hourly_temps`(5247), `_compute_fog_from_dewpoint`(5119), `_apply_leeward_solar_boost`(5444), `_apply_local_risk_adjustments`(5482, **スコア統一ルールの正規定義元**), `_compute_score_field`/`_compute_wind_field`/`_compute_humidity_field`/`_compute_solar_field`/`_compute_temperature_field`/`_compute_precipitation_field`(5549-6080: 49点グリッド島内分布), `estimate_vertical_p_velocity`(+700hPa版), `estimate_ssi_simplified`, `calculate_equivalent_potential_temperature`(+850hPa版), `calculate_500hpa_vorticity`, `assess_drying_risk`, `calculate_stage_based_drying_assessment`, `calculate_pwv_*`, `estimate_pblh_from_conditions`, `calculate_remoistening_risk`, `assess_cape_risk`, `assess_sst_fog_risk`, `calculate_solunar_score`, `get_onshore_wind_factor`, `is_forest_area`/`is_coastal_area` | 気象予報値→乾燥スコアへの変換ロジック全体。地形補正・フェーン・霧・CAPE・SST・海陸風・エマグラム系診断を含む「CLAUDE.mdが最重要と位置づける」部分 | `numpy`（数値計算）, `scipy.optimize.fsolve`（ThetaECorrector内） | **純粋にリクエスト時**（CPU負荷の中心。状態を持たない=分離の優先候補） |
| **DB読み書き（CSV/Redis/4ファイル同期）** | `sync_kml_file`/`sync_js_array_file`/`sync_all_files_from_csv`(427-530), `add_spot`(2909), `delete_spot`(2976), `_redis_blob_encode`/`decode`(3103-3133), `_records_redis_save`/`restore`(3133-3200), `merge_records_with_spots`(3200), `_load_records`(3967), `add_record`(3990), `get_record`/`delete_record`(4095/4146), `list_recent_records`(4177), `_fc_redis_get`/`set`(4364-4433: forecast cache), `_obs_redis_get`/`set`/`mget`/`mset`/`scan_keys`(4433-4559: 観測データ永続化), `_field_cache_get`/`set`(4559-4613), `_load_spot_metadata_map`(3386) | CSV4ファイル同期、Upstash Redisへの各種永続化（記録・観測・フィードバック・フィールドキャッシュ）。**ほぼ全てがpandas DataFrameを介してディスクまたはRedisを読み書き** | `pandas`（**この責務の核。全関数がDataFrame経由**） | リクエスト時（`add_spot`/`delete_spot`/`add_record`等）＋スケジュールスレッドから（AMEDAS収集・ナウキャスト保存） |
| **API応答（JSON整形・集計のみの薄いルート）** | `api_info`(795), `health`(841), `get_spots`(2163), `get_spot_master_for_sheets`(2189), `get_forecast_snapshots_for_sheets`(2361), `get_amedas_observations_for_sheets`(2801), `get_nowcast_observations_for_sheets`(2822), `get_nowcast_daily_summary_for_sheets`(2841), `get_forecast_precip_accuracy_by_horizon_for_sheets`(2860), `get_spots_legacy`/`get_favorites`/`get_forecast_legacy`(2886-2900: 旧API互換シム), `get_terrain_info`(4197), `get_analysis_field`(6080), `get_contour_analysis`(6209, **廃止予定・matplotlib依存を除去済みの残骸**), `get_emagram_data`(6821), `get_forecast_calibration`(7032), `get_forecast_accuracy`(7077), `get_integrity_check`(7578), `get_spot_weather_differences`(8319) | n8n/Sheets向けエクスポート系が**特に多い**（約10エンドポイント）。これらは「予報計算」や「DB読み書き」の結果を整形して返すだけの薄い層 | `pandas`（整形処理の多くで使用） | リクエスト時 |
| **画面配信（静的HTML/JS/PWA）** | `dashboard`(530), `mobile`(534), `rishiri_island_landing`(543), `drying_map`(740), `serve_all_spots_js`(751), `serve_wind_names_js`(756), `serve_manifest`(763), `serve_service_worker`(770), `serve_offline`(775), `serve_icon`(780), `serve_favicon`(785), `serve_app_icon`(790) | `send_file`/`send_from_directory`によるファイル配信のみ。ロジックなし | なし | リクエスト時（最も軽量。**Cloudflare Pages/R2への移行最優先候補**） |
| **LINE連携** | `line_webhook`(10005), `line_status`(10012), `line_debug`(10022), `line_subscriptions_summary`(10029), `line_notify`(10057), `line_setup_rich_menu`(10064), `get_enhanced_forecasts_for_line`(1697), `_scheduled_line_notify`(9606) | すべて `line_integration.py` への遅延import＋薄いデリゲート（循環import回避のためのlazy import、コード中コメントに明記）。実体は別ファイル | なし（start.py側） | リクエスト時＋②③の通知スレッド |
| **通知（スケジューリング）** | `_scheduled_line_notify`(9606), `_try_acquire_notify_lock`(9555), `_scheduled_forecast_snapshot`(1121), `_scheduled_nowcast_observation_snapshots`(7660), `_scheduled_integrity_check`(9925), `_start_background_threads`(9961) | cron的スケジューリングを **Pythonスレッド＋`time.sleep`の自前ループ**で実装（外部cronではない）。GitHub Actions側にも同種の通知トリガー（`line-notifications.yml`）があり、**Render内スレッドとActions Webhookの二重トリガー構成**になっている（Actionsは `/api/line/notify` をHTTP越しに叩くだけで、実際の計算はRender上のこの関数群が担う） | `pandas`(一部) | **起動時にスレッド生成＝常駐**、発火時のみ重い処理 |
| **海霧アラート** | （独立した責務ブロックは存在しない） | CLAUDE.mdの責務カテゴリには「海霧アラート」があるが、start.py内では **独立機能として実装されていない**。霧判定は `_compute_fog_from_dewpoint`/`_compute_fog_from_hourly_flags`として「予報計算」ブロックの中の一補正項（スコア減算）に統合済み。旧来の独立した「海霧アラートシステム」は `sea_fog_alert_system.py`（トップレベル、本番未参照）に残っているのみ | — | — |
| **精度検証** | `_save_forecast_history`(966), `_save_daily_forecast_snapshot`(1015), `run_forecast_snapshot_batch`(2382), `_load_amedas_observation_rows`(2454), `_load_nowcast_observation_rows`(2519), `_load_nowcast_daily_summary_rows`(2577), `_load_forecast_precip_accuracy_by_horizon_rows`(2671), `_build_accuracy_summary_tables`(3590), `_build_reliability_by_days_ahead`(3683), `_build_coverage_by_day_days_ahead`(3725), `_build_recent_accuracy_health`(3752), `get_accuracy_reliability`(3787), `_record_forecast_feedback`(3838), `_feedback_log_redis_save`/`restore`(3273-3327), `_archive_and_prune_old_feedback_rows`(3327), `_load_feedback_sheet_rows`(3429), `_auto_compare_precip_forecast`(7720), `_compare_amedas_full_weather`(9647), `_check_redis_persistence`(9727), `_check_records_have_feedback`(9769), `_daily_data_integrity_check`(9815) | 予報と実測（AMEDAS/ナウキャスト）の比較、フィードバックログ管理、整合性チェック。**start.py内で最も「バッチ的」な性質が強い**（即時応答を要求しない集計処理） | `pandas`（`_build_reliability_by_days_ahead`/`_build_coverage_by_day_days_ahead`は`pd.DataFrame`引数を明示的に要求） | リクエスト時（Sheetsエクスポート用）＋④⑤のスケジュールスレッド |
| **その他（ユーティリティ/雑多）** | `_score_color`/`_score_category`等の色・カテゴリ判定関数群(4768-4847), `_normalize_yyyymmdd`, `_spot_type_from_name`, `_safe_pct`/`_safe_max`/`_safe_min`/`_safe_avg`/`_safe_sum`, `generate_terrain_description`, `get_direction_name`, `calculate_difference_confidence`, `_check_admin_secret`, `main()`(8457), `_configure_foehn_diagnostics_logger`/`_log_foehn_diagnostics`, `get_seasonal_outlook`/`update_seasonal_outlook`(928-966), **`threads_oauth_callback`(554, Threads/Meta OAuth)** | 小粒のヘルパー群。1件だけ異質なのが `threads_oauth_callback` — Meta Threads APIのOAuthコールバックで、`ai_marketing_agents/`のSNS自動化連携のためのコードが**予報APIの本体ファイルに混在**している | なし | リクエスト時 |

### 1.3 start.py 自体から見える主要リスク（設計の裏付け）

1. **`get_forecast()` が430行の単一関数**（L1267-1696）。予報計算・地形補正・フェーン・霧・CAPE・SST・ローカルリスク補正をすべて1関数内で直列に呼び出しており、Actions分離時はこの関数の入出力契約（spot座標→7日分予報dict）を境界として切り出すのが最も自然。
2. **「予報計算」と「DB読み書き」の両方が、どのリクエストでも `pandas.read_csv`/DataFrame生成を伴う**。334地点×7日分の予報を返す `/api/forecast` や49点グリッドの `/api/analysis/field` は、リクエストごとにCSVをDataFrame化しており、キャッシュ（Redis `_field_cache_get/set`, `_fc_redis_get/set`）はあるが**CSVそのもの（hoshiba_spots.csv/hoshiba_records.csv）はリクエストごとに都度ファイルI/O**している箇所が複数ある（例: `get_spots`, `merge_records_with_spots`）。OOM調査ではここが有力な候補。
3. **n8n/Sheets向けエクスポートAPIが10個前後存在し**、いずれも実体データ（スポット一覧・精度ログ・観測ログ）をpandasで全件メモリロードしてJSON化している。これらはCloudflare D1に移した後は「D1への直接クエリ」に置き換えられる、最も設計がシンプルな部類。
4. **`threads_oauth_callback`（マーケティング用Threads OAuth）が予報APIファイルに同居**しており、責務分離の観点では明確な「その他」まで含めて全部移行対象にする前に、まずこの関数だけ別ファイルへ切り出す価値がある（ただし本フェーズでは変更しない）。

---

## 2. 全ファイルの仕分け

リポジトリ全体で **459ファイル**（`.git`除く）。ディレクトリ単位でまとまりが強いものは表の1行にまとめ、
トップレベルの個別ファイル（238件）は責務ベースでグルーピングして列挙した。
**本番から import/参照されているファイルは確認済みのものだけを「本番」に入れている**（推測は一切していない）。

### 2.1 本番（Renderで実際に動くプロセス、またはビルド/デプロイに必須な設定）

| ファイル | 根拠 |
|---|---|
| `start.py` | Flaskアプリ本体 |
| `wsgi.py` | gunicornエントリポイント（`Procfile`/`render.yaml`の`startCommand`が参照） |
| `open_meteo_guard.py` | `start.py`/`line_integration.py`/`open_meteo_prefetch.py`/`jobs/*`が直接import（サーキットブレーカー・レート制限ガード） |
| `open_meteo_prefetch.py` | `start.py`/`line_integration.py`/`jobs/fetch_field_grid_cache.py`が直接import（49点グリッド定義・prefetch読み込み） |
| `line_integration.py` | `start.py`がLINE関連6ルートで遅延import。3,590行で単独でも大きい | 
| `line_web_forecast_compare.py` | `line_integration.py`がimport（LINE配信とWeb予報のシャドー比較） |
| `hoshiba_spots.csv` / `hoshiba_records.csv` / `hoshiba_spots_named.kml` / `all_spots_array.js` | 「4ファイル同期システム」の実データ。`start.py`の`CSV_FILE`等の定数が直接参照 |
| `kelp_drying_map.html` | `/drying-map`, `/map`, `/`, `/mobile` が配信するメインUI（約7,100行） |
| `dashboard.html` | `/dashboard` が配信 |
| `rishiri_island_lp.html` | `/rishiri-island`, `/island` が配信（CLAUDE.mdに記載なし＝ドキュメント欠落） |
| `manifest.json` / `service-worker.js` / `offline.html` | PWA。`/manifest.json`, `/service-worker.js`, `/offline.html` が配信 |
| `favicon.svg` / `app_icon.png` | `/favicon.svg`, `/app_icon.png` が配信 |
| `static/icons/*`, `static/fonts/NotoSansJP.ttf`, `static/img/logo.png` | `/static/icons/<filename>`が配信、LINEリッチメニュー生成でNotoSansJPを使用（`line_integration.py`） |
| `seasonal_outlook.json` | `SEASONAL_OUTLOOK_FILE`としてstart.pyが読み書き（⚠️ Renderのephemeral FS上にあるため§4.3のリスク対象） |
| `Procfile` / `render.yaml` / `requirements.txt` / `runtime.txt` | Render本番デプロイ設定（`render.yaml`の`plan: free`はCLAUDE.mdの「Starter」と食い違う＝要確認） |
| `Dockerfile` / `railway.toml` | Railway向け代替デプロイ経路（CLAUDE.md「Railway-compatible」。現行の主系はRenderで、これは待機系） |
| `.env.example` | 環境変数テンプレート |
| `jobs/fetch_field_grid_cache.py` | `fetch-field-grid-cache.yml`から実行。本番Redisキー（`_field_cache_*`と同じ命名規則）を直接更新する「本番運用の一部」 |
| `jobs/fetch_open_meteo_for_notifications.py` | `fetch-open-meteo-cache.yml`から実行。LINE通知の事前キャッシュを作る「本番運用の一部」 |
| `rishiri_sheets_sync.py` | `rishiri-sheets-sync.yml`から実行。n8nを置き換えた現行のSheets同期 |
| `archive_nowcast_observation.py` | `archive-nowcast.yml`から実行（one-off保守用だが本番Sheetsデータに触るため本番運用ツールとして分類） |
| `.github/workflows/*.yml`（6本：`archive-nowcast`, `fetch-field-grid-cache`, `fetch-open-meteo-cache`, `line-notifications`, `render-keepalive`, `rishiri-sheets-sync`） | **既にGitHub Actionsバッチ化が一部進行中**。確定方針のフェーズ1はゼロからではなく、この6本の拡張・統合として始められる |

### 2.2 バッチ・検証で使用

| ファイル/ディレクトリ | 根拠 |
|---|---|
| `tests/`（16ファイル） | `start`, `line_integration`, `open_meteo_guard`, `open_meteo_prefetch`, `line_web_forecast_compare`, `jobs.*` を直接importするpytestスイート。本番コードのテストとして現役 |
| `.github/workflows/quality.yml` | flake8/black/isort/bandit/safetyのCI |
| `check_consistency.py` | CLAUDE.md本文が「`python check_consistency.py` で機械的に検出可能」と明記する開発者向け整合性チェックツール。start.pyからのimportはないが、手動実行前提の正規の検証ツール |
| `check_data_integrity.py` | 同種の手動検証ツール（データ整合性）。本番import無し |
| `backup_system.py` | CLAUDE.md「データバックアップ」節に対応する保守スクリプトと推測されるが、start.pyからの参照は無く、`schedule`ライブラリで自前スケジューリングする設計（現行のGitHub Actions方式とは異質）。**要確認**（現在も手動/cronで使われているか不明） |
| `scripts/create_rishiri_qr_launch_assets.py` | QRコード生成（Pillow使用）。マーケティング資産生成用の手動実行スクリプト |
| `auto_classify_new_hoshiba.py` | 新規干場追加時の町/地区/部落自動分類。start.pyからの参照は無いが手動運用ツールの可能性。**要確認** |

### 2.3 研究・実験（archive候補）

#### 2.3.1 すでに `archive/` に格納済み（93ファイル、4サブフォルダ: `verification/`, `development/`, `deprecated/`, `analysis/`）
本番コードからのimportは **ゼロ件**（58個のモジュール名すべてを総当たりで確認済み）。すでに正しく隔離されている。

#### 2.3.2 トップレベルに残っている研究・実験スクリプト（未archive、要移動）
以下はすべて `start.py` / `line_integration.py` / `wsgi.py` / `jobs/*` / `.github/workflows/*` のいずれからも
参照されないことを確認済み。

**ERA5/ラジオゾンデ/相関分析系**（CLAUDE.md「アーカイブ構成」が言及する種類と同質。xarray/netCDF4/scikit-learn/cdsapi/openaiはこの一群のみが使用）:
`analyze_air_mass_transitions_2025.py`, `analyze_emagram_variance_by_altitude.py`, `analyze_era5_850hpa.py`,
`analyze_era5_contours.py`, `analyze_ezo_tsuyu_pattern.py`, `analyze_ocean_influence_2025.py`,
`analyze_stage_weights.py`, `atmospheric_stability_analyzer.py`, `atmospheric_stability_enhanced.py`,
`calculate_viable_drying_hours.py`, `cancellation_impact_analysis.py`, `cloud_formation_analysis.py`,
`compare_data_sources.py`, `compare_potential_temperature.py`, `compare_sst_2024_vs_2025.py`,
`correlate_air_mass_with_drying_records.py`, `correlate_sst_precipitation.py`, `estimate_pond_vapor_contribution.py`,
`fetch_era5_data.py`, `fetch_era5_ocean_data_2024.py`, `fetch_era5_ocean_data_2025.py`,
`fetch_era5_precipitation_2024_2025.py`, `fetch_era5_summer2025.py`, `fetch_era5_vs_openmeteo.py`,
`fetch_radiosonde.py`, `fetch_radiosonde_batch.py`, `fetch_radiosonde_wakkanai.py`, `find_amedas_id.py`,
`find_closest_spot.py`, `find_kutsugata_spots.py`, `historical_weather_analysis.py`,
`hourly_drying_progress.py`, `isoline_analysis_engine.py`, `meteorological_analysis.py`,
`multi_source_weather_api.py`, `predict_fog_dissipation.py`, `radiosonde_correlation_analysis.py`,
`realistic_wind_filter.py`, `recalculate_closest_spot.py`, `temporal_robustness_kutsugata.py`,
`theta_e_correction.py`, `three_variable_correlation.py`, `validate_thresholds.py`,
`validate_vorticity_correlation.py`, `validate_wind_angle_correlation.py`, `verify_api_resolution.py`,
`verify_kutsugata_location.py`, `verify_theta_e_correction_variance.py`,
`visualize_850hpa_equivalent_potential_temperature.py`, `visualize_850hpa_thermal_wind.py`,
`visualize_contour_maps.py`, `wind_moisture_analysis.py`, `forecast_calibration.py`（※`start.py`内の文字列
`'forecast_calibration'`はルート名/辞書キーであり、このファイルのimportではないことを確認済み）,
`forecast_performance_analyzer.py`, `forecast_speed_analysis.py`, `generate_all_spots.py`,
`weekly_forecast_comprehensive_report.py`, `weekly_forecast_simulation.py`, `install_ocean_forecast_ui.py`,
`integrated_ocean_forecast.py`, `serena_mcp_integration.py`, `data_visualization_system.py`,
`kelp_drying_model.py`, `model_parameter_calibration.py`, `parameter_tuning_system.py`,
`enhanced_forecast_system.py`, `enhanced_geographic_differentiation_test.py`

**「旧お気に入り/旧Web通知/旧海霧アラート」クラスタ**（相互参照はあるが本番からは孤立。CLAUDE.mdの更新履歴
「v2.6.5でお気に入り機能廃止」「v2.6.5でWeb通知廃止」と整合する“置き換えられた旧実装”と判断できる）:
`favorites_manager.py`, `fishing_season_manager.py`, `notification_system.py`,
`personal_notification_system.py`, `sea_fog_alert_system.py`, `sea_fog_prediction.py`,
`sea_fog_visualization.py`, `system_monitor.py`, `terrain_database.py`,
`forecast_accuracy_db.py`, `daily_forecast_collector.py`, `accuracy_analyzer.py`, `accuracy_reporter.py`,
`amedas_data_fetcher.py`（トップレベル版。`forecast_accuracy/`配下にも同名ファイルが別に存在し、
別個の孤立クラスタを形成している）

**本番で使われそうな名前だが実際には死んでいるコード**（要注意。名前だけ見るとproductionと誤認しやすい）:
`security.py`（`SecurityManager`クラス。start.pyはこれをinit_appしていない。CORSもレート制限もstart.py内に
直書きされており、このファイルは完全に未使用）, `monitoring.py`（`MonitoringManager`クラス。同様に未使用）,
`config.py`（トップレベル。`start.py`からの`import config`は無し。`from config import`で検索しても0件）

**ad-hocなテストスクリプト**（`tests/`ディレクトリの外にある。pytestスイートの一部ではない）:
`test_4file_sync.py`, `test_amedas_11151.py`, `test_amedas_api_urls.py`, `test_pwa_setup.py`,
`test_radiosonde.py`, `test_theta_e_api.py`, `test_time_range.py`

**孤立JS/旧UI**:
`kelp_forecast_api.js`（参照ゼロ）, `ocean_forecast_integration.js`（`install_ocean_forecast_ui.py`からのみ
参照＝そのスクリプト自体も未使用）, `mobile_forecast_interface.html`（start.py内コメントで明示的に
「legacy mock input screen」と呼ばれている）, `kelp_drying_map.html.bak`, `konbu_flask_final.py.backup`

**`forecast_accuracy/`（13ファイル）** : 独自の`__init__.py`/`config.py`/`database.py`/`forecast_accuracy.db`を
持つ自己完結した旧・精度検証プロトタイプ。トップレベルの`daily_forecast_collector.py`/`amedas_data_fetcher.py`
と相互参照するが、本番(`start.py`)の精度検証（`/api/validation/accuracy*`、Redisベースのfeedback_log）とは
**別系統**。CLAUDE.mdにも記載がない。

**`ai_marketing_agents/`（17ファイル）** : SNS/マーケティング用AIエージェント定義（`AGENT_*.md`）。
Flaskアプリの実行には関与しない、Claude運用側のプロンプト資産。ただし `start.py` の
`threads_oauth_callback` はこのクラスタの運用（Threads投稿連携）のために存在しており、**コードとドキュメント
資産の責務境界がファイル配置上ねじれている**点は分離設計上も記録しておく。

**`ai_review_agents/`（32ファイル）** : レビュー用AIエージェント定義＋`AI_MEMORY.md`（CLAUDE.md冒頭で
参照される「前回セッションの既知問題」の格納場所）＋いくつかの調査レポート（`BENCHMARK_REPORT_*.md`,
`FOEHN_*_AUDIT_*.md`）。研究・運用ドキュメントであり実行コードではない。

### 2.4 生成物・データ（コードではない出力物）

| 種別 | ファイル | 備考 |
|---|---|---|
| matplotlib生成の等値線図PNG（28枚） | `contour_500hpa_t00*.png`, `contour_700hpa_omega_t00*.png`, `contour_850hpa_thermal_wind_t00*.png`, `contour_850hpa_theta_e_t00*.png`, `air_mass_drying_correlation_2025.png`, `air_mass_transitions_2025_timeseries.png`, `emagram_variance_by_altitude_20251009_190430.png`, `ezo_tsuyu_analysis_2024_vs_2025.png`, `fog_dissipation_analysis.png`, `ocean_influence_analysis_2025.png`, `pond_vapor_contribution.png`, `potential_temperature_comparison.png`, `sst_comparison_2024_vs_2025.png`, `sst_precipitation_correlation_2025.png`, `sst_precipitation_scatterplots_2025.png`, `theta_e_correction_variance_analysis.png`, `validation_plots.png` | §2.3の研究スクリプトの実行結果。CLAUDE.md的には「matplotlibは廃止」済みだが、過去の生成物は残っている |
| ERA5 netCDFデータ（5ファイル） | `era5_rishiri_ocean_summer2024.nc`, `era5_rishiri_ocean_summer2025.nc`, `era5_rishiri_precipitation_summer2024.nc`, `era5_rishiri_precipitation_summer2025.nc`, `era5_rishiri_summer2025.nc` | `fetch_era5_*.py`の出力。netCDF4/xarray依存の根拠データ |
| 分析結果JSON（約35ファイル） | `air_mass_*_results.json`, `era5_*_results.json`, `ezo_tsuyu_analysis_results.json`, `kutsugata_*.json`, `*_correlation_results.json`, `theta_e_correction_*.json` 等 | 各研究スクリプトの出力。**本番からの参照なし**（`spots.json`は旧`forecast_accuracy/`クラスタ内のみ、`spot_classification.json`/`special_points_classification.json`は参照元ゼロ＝完全な孤立データ） |
| 旧機能のユーザーデータ（死にデータ） | `user_favorites.json`, `notification_users.json`, `favorites_settings.json`, `notification_subscribers.json`, `notification_history.json`, `notification_templates.json`, `sea_fog_alert_history.json`, `sea_fog_alert_subscribers.json` | `start.py`は`USER_FAVORITES_FILE`/`NOTIFICATION_FILE`という定数を**定義してはいるが、どこからも読み書きしていない**ことを確認済み（v2.6.5/v2.6.8で機能自体が廃止されたのに定数とファイルだけ残存）。残り（`favorites_settings.json`等）はarchive候補クラスタの自己参照データ |
| その他テキスト出力 | `amedas_id_search_result.txt`, `analysis_output.txt`, `radiosonde_sample.txt`, `test_time_range_output.txt` | 手動実行スクリプトの出力ログ |
| QR/ローンチ画像 | `outputs/rishiri_launch_assets/*.png`（6枚） | `scripts/create_rishiri_qr_launch_assets.py`の出力 |
| 誤って紛れ込んだ個人環境ファイル | `CUsersichry.cdsapirc`（Windowsパス名がファイル名化した`.cdsapirc`設定）, `_UL` | 開発者のローカル環境に由来する、リポジトリに本来含めるべきでないファイルの疑い。**要確認（削除候補）** |

### 2.5 要確認（本書では判断を保留）

| ファイル | 保留理由 |
|---|---|
| `render.yaml`（`plan: free`） | CLAUDE.md/ユーザー説明の「Render Starter」と矛盾。Renderダッシュボード側の実設定が優先されている可能性があり、このyamlが実態を反映しているか不明 |
| `docs/N8N_GOOGLE_SHEETS_ACCURACY.md`, `docs/N8N_GOOGLE_SHEETS_SETUP_CHECKLIST.md`, `docs/n8n_accuracy_google_sheets_import.json`, `docs/n8n_accuracy_google_sheets_workflow_blueprint.json`, `docs/n8n_sns_approval_publishing_blueprint.json` | `rishiri_sheets_sync.py`がn8nを置き換えたとワークフローのコメントにあるが、SNS承認フロー（`n8n_sns_approval_publishing_blueprint.json`）がn8nで現在も稼働中かは確認できていない |
| `requirements_simple.txt`（内容は`Flask==2.3.3`のみ） | どのビルドコマンドからも参照されていない。軽量デプロイを試みた形跡だが、現行のRender/Railwayいずれの設定も`requirements.txt`を使っており放棄された実験の可能性。ただし**今回の分離設計（Cloudflare Workers向けの最小依存セット）の参考資料としては有用** |
| `backup_system.py`, `auto_classify_new_hoshiba.py` | 本番コードからのimportはないが、CLAUDE.mdの記述内容と部分的に対応するため「使われなくなった旧実装」か「今も手動実行されている運用ツール」か判別できない |
| `局地的気象予測に必要な準備.pdf` | 内容未確認（バイナリ）。研究資料の可能性が高いが仕分け対象外として保留 |
| `docs/`配下のマーケティング系Markdown（`MARKETING.md`, `NATIONAL_PRIMARY_INDUSTRY_*.md`, `RISHIRI_ISLAND_*.md`, `SNS_*.md`等、十数ファイル） | 実行コードではなく明確に「ドキュメント」だが、本フェーズの分離対象（start.pyの責務）とは無関係なプロダクト外ドキュメントのため、本書では分類のみ行い内容評価は対象外 |

### 2.6 件数まとめ

| 分類 | 件数（概算） |
|---|---|
| 本番 | 約 30ファイル/ディレクトリ（`.github/workflows`6本含む） |
| バッチ・検証 | `tests/`16 + トップレベル運用ツール 約5 + CI設定1 = 約22 |
| 研究・実験（archive候補） | 既存`archive/`93 + トップレベル未archive 約75 + `forecast_accuracy/`13 + `ai_marketing_agents/`17 + `ai_review_agents/`32 = **約230** |
| 生成物・データ | PNG28 + netCDF5 + JSON約35 + 死にデータ8 + その他出力・画像 約15 = **約91** |
| 要確認 | 約10 |
| （合計は概算。重複カウントや分類境界の曖昧さを含むため厳密な合計一致は保証しない） | 459 |

---

## 3. データフロー図（テキスト）

### 3.1 リクエスト時（ユーザーがアプリを開いた瞬間）

```
[ユーザー端末]
   │  GET /drying-map
   ▼
[Render: gunicorn worker (start.py)]
   │  drying_map() → send_file(kelp_drying_map.html)   …画面配信・実行タイミング=即時
   ▼
[ユーザー端末のJS]
   │  GET /api/spots                      …地点一覧取得
   │  GET /api/forecast?name=H_xxxx        …干場ごとに7日予報取得
   ▼
[Render: start.py get_forecast()]
   │  ① Redisキャッシュ確認 (_fc_redis_get)       …実行タイミング=リクエスト時、ヒットなら即返却
   │  ② キャッシュmiss → Open-Meteo API呼び出し    …実行タイミング=リクエスト時（外部API同期呼び出し）
   │  ③ 地形補正・フェーン・霧・CAPE等のローカルリスク補正 …実行タイミング=リクエスト時（CPU計算、pandas/numpy不使用の純粋計算が主）
   │  ④ hoshiba_spots.csv / hoshiba_records.csv をpandasで読み込み …実行タイミング=リクエスト時（ファイルI/O）
   │  ⑤ Redisへ結果キャッシュ保存 (_fc_redis_set)
   ▼
[ユーザー端末] ← JSON予報
```

### 3.2 定期実行（Render内スレッド、プロセス常駐）

```
[wsgi.py起動時] → _start_background_threads()
   ├─ t1: 03:00 JST  _daily_amedas_collection()         → JMA/Open-Meteoアーカイブ取得 → Redis保存
   ├─ t2: 16:00 JST  _scheduled_line_notify('evening')  → 全LINE登録者分の予報を再計算 → LINE Push
   ├─ t3: 01:30 JST  _scheduled_line_notify('morning')  → 同上（当日予報）
   ├─ t4: 16:20 JST  _scheduled_forecast_snapshot()     → 334地点×7日分をまとめてRedis保存（精度検証の元データ）
   ├─ t5: 05:00 JST  _scheduled_integrity_check()       → Redis永続化・feedback突合の検証
   └─ t6: 04:00-16:00/10分毎  _scheduled_nowcast_observation_snapshots() → JMAナウキャストタイル取得 → Redis保存
```

### 3.3 GitHub Actions（既に部分的に分離済みの定期実行）

```
cron-job.org（外部サービス）
   │  20-30分毎 workflow_dispatch
   ▼
fetch-field-grid-cache.yml → jobs/fetch_field_grid_cache.py → Open-Meteo API → Upstash Redis（49点グリッド用キー）
                                                                      ▲
cron-job.org（外部サービス）                                          │ start.py get_analysis_field() がここを読む
   │ 15:30/15:40/01:00/01:10 JST                                     │
   ▼                                                                 │
fetch-open-meteo-cache.yml → jobs/fetch_open_meteo_for_notifications.py → Upstash Redis（通知prefetch用キー）
                                                                      ▲
                                                                      │ start.py の LINE通知処理がここを読む
cron-job.org（外部サービス）
   │ 16:05/16:15/01:35/01:45 JST
   ▼
line-notifications.yml --(HTTP POST /api/line/notify)--> [Render start.py] --(実際の計算・配信はここ)--> LINE Messaging API

cron-job.org（外部サービス）
   │ 01:00-20:00 JST 10分毎
   ▼
render-keepalive相当のping --(HTTP GET /health)--> [Render] （Renderの15分スリープを防止）

GitHub Actions cron
   │ 16:40 / 03:35 JST
   ▼
rishiri-sheets-sync.yml → rishiri_sheets_sync.py → [Render API各種 /sheets エンドポイント] → Google Sheets API
```

**観察**: 「予報の事前取得」（Open-Meteo生データのprefetch）はすでにActionsへ分離済みだが、
**「予報値→乾燥スコアへの変換計算」自体は依然Render上の`get_forecast()`/`_compute_score_field()`が担う**。
確定方針の「予報計算をActionsバッチへ分離」は、このprefetchの延長で「計算まで含めてActions側で完結させ、
結果をRedis/D1に書き込み、Render/Cloudflareはそれを読むだけにする」という次の一段を指す。

### 3.4 外部連携

```
LINE Messaging API  ←→ line_integration.py ←→ start.py（lazy import）
Google Sheets       ←  rishiri_sheets_sync.py（GitHub Actions, 直接書き込み）
                     ←  start.py の /api/*/sheets エンドポイント（n8n時代の名残りのエンドポイント名。
                        現在はrishiri_sheets_sync.pyがこれらを呼んでいると推測されるが未確認＝要確認）
Threads (Meta) OAuth ←→ threads_oauth_callback（start.py内。ai_marketing_agents運用のため）
cron-job.org         →  複数のGitHub Actions workflow_dispatchエンドポイントをHTTPで起動（GitHub Actions
                        の`schedule`トリガーが不安定なため、2026年8月の複数インシデントを経てこの構成になった
                        ことがworkflowファイル内コメントに記録されている）
```

---

## 4. 分離設計案

### 4.1 振り分け

| 移行先 | 対象 | 根拠 |
|---|---|---|
| **GitHub Actions バッチ**（既存6ワークフローの拡張） | ①`get_forecast()`の計算本体（334地点×7日） ②`_compute_score_field`系（49点グリッド） ③`_scheduled_forecast_snapshot`（精度検証用スナップショット） ④`_daily_amedas_collection`/`_scheduled_nowcast_observation_snapshots`（観測データ収集） ⑤LINE通知の実際の計算（現状`/api/line/notify`に残っている重い部分） | すでに`jobs/fetch_field_grid_cache.py`/`jobs/fetch_open_meteo_for_notifications.py`がOpen-Meteo**生データ**の取得をActions化済み。次段は「計算」もActions側に持ち込み、Renderの役割を「配信専用」に縮小する |
| **Cloudflare Workers（薄いAPI）** | §1.2「API応答」ブロックの大半（`get_spots`, `get_terrain_info`, `get_analysis_field`, n8n/Sheets向け約10エンドポイント, `get_emagram_data`等）＋§1.2「画面配信」ブロック全体 | これらはロジックが薄く、D1からの読み出し＋JSON整形がほぼ全てで、pandasのような重量ライブラリへの依存を切れる。Workersは1リクエスト128MB程度のメモリ制約があるため、むしろ軽量な層にこそ向く |
| **Cloudflare Pages / R2** | `kelp_drying_map.html`, `dashboard.html`, `rishiri_island_lp.html`, `manifest.json`, `service-worker.js`, `offline.html`, `static/*`, PWAアイコン群 | 静的配信そのもの。CDNで配る方がRender専有メモリを使うより適切 |
| **Cloudflare D1に移すテーブル** | `hoshiba_spots.csv`→`spots`テーブル／`hoshiba_records.csv`→`records`テーブル／Redis上の`forecast:hist:*`→`forecast_history`テーブル／`feedback_log`→`feedback`テーブル／整合性チェック結果 | 現在CSV+Upstash Redisに分散しているものをSQLに統一。「DB読み書き」責務ブロック（§1.2）がそのまま移行対象になる |
| **R2に置くファイル** | KML(`hoshiba_spots_named.kml`)、`all_spots_array.js`（生成物として）、精度検証の過去スナップショットのアーカイブ、ERA5/研究系の大容量生成物（PNG・nc）を外部に出す場合の退避先 | バイナリ/大容量ファイルの保管 |
| **現状維持（Render、ただし縮小）** | LINE Webhookの受信（`line_webhook`）、Threads OAuthコールバック、管理用の即時操作API（`add_spot`/`delete_spot`/`add_record`） | リアルタイム性が必要、または状態変更を伴う操作はFlaskプロセスを完全には捨てにくい。移行の最終段で「Renderを薄い司令塔として残すか、Workersの書き込みAPI化するか」を再検討する対象 |

### 4.2 移行の順序と、本番を止めない進め方

**原則**: 各ステップは「新経路を並行稼働させてから切替え、旧経路は確認後に止める」。
すでにOpen-Meteo prefetchで実証済みのパターン（Actions→Redis→Render読み取り）をそのまま再利用する。

| ステップ | 内容 | 並行稼働の方法 |
|---|---|---|
| **Step 0（今回）** | 本調査書の作成のみ。コード変更なし | — |
| **Step 1** | requirements.txtの棚卸し（本番非依存の`xarray`/`netCDF4`/`scikit-learn`/`cdsapi`/`openai`/`joblib`/`psutil`/`geopy`/`schedule`を本番ビルドから除外する案を別タスクとして提示）。トップレベルのarchive候補ファイルを`archive/`へ移動 | コード実行経路には影響しない変更なので、並行稼働は不要（ただしrequirements変更は本番再ビルドを伴うため、ステージングでのビルド確認は必須） |
| **Step 2** | `_compute_score_field`系（49点グリッド島内分布）の計算をActionsジョブ化し、結果をRedis（将来的にD1）へ書き込む。Render側の`get_analysis_field()`は「計算」ではなく「キャッシュ読み出しのみ」に変更 | 既存の`_field_cache_get/set`と同じキー空間に新ジョブが書き込み、Render側は読み出しロジックを変えずに済む形で先に新ジョブだけ動かし、出力を目視検証してから古い計算パスを削除する |
| **Step 3** | `get_forecast()`（334地点×7日）をActionsバッチ化。1日数回（朝夕通知のタイミングに合わせる）実行し、Redis/D1に結果を書き込む。`/api/forecast`はキャッシュ読み出しのみに縮小 | 既存の`_fc_redis_get/set`のキー命名を維持したまま新ジョブを追加し、ヒット率を見ながら段階的にTTLを伸ばして「計算の主体」を切替える |
| **Step 4** | 画面配信（HTML/JS/PWA）をCloudflare Pagesへ複製し、DNSを切り替える前にPages側URLで動作確認。問題なければRender側のルートをリダイレクトに変更 | Pages側を別URLで先行公開し、実URLはRenderのまま。十分検証してから切替える |
| **Step 5** | 薄いAPI群（Sheets向けエクスポート、`get_spots`等）をCloudflare Workers+D1へ移植。移行期間中はRenderとWorkers両方を立て、フロントエンド側のAPI_BASE_URLを段階的に切替える（A/Bではなく機能単位で切替え） | 両者が同じD1/Redisを参照するよう設計すれば、切替えはURLのルーティング変更のみで済む |
| **Step 6** | LINE Webhook・即時書き込みAPI（`add_spot`/`delete_spot`/`add_record`）・Threads OAuthなど「状態変更を伴う/リアルタイム性が必要」な部分の移行方針を再検討（Workers化するかRenderを残すか） | 本書のスコープ外。十分な実績が貯まった段階で別途設計する |

### 4.3 リスクが高い箇所

1. **状態を持つ処理**: `_AMEDAS_RT_CACHE`/`_NOWCAST_CACHE`/`_THREADS_OAUTH_CODE_CACHE`などのプロセス内グローバル
   dict。Workers（ステートレス、実行ごとに破棄される）に素朴に移すとキャッシュが機能しなくなる。
   移行時はこれらをKV/D1/Redisに明示的に外出しする必要がある。
2. **ファイル前提の処理**: `seasonal_outlook.json`はRenderのephemeralファイルシステムに書き込まれており、
   再デプロイで消える（CLAUDE.mdのv2.6.16での「forecast_historyのRedis永続化」と同じ問題が未対応のまま残っている）。
   `LOCK_DIR`（`edit_locks/`、同時編集ロック）も同様にファイルベースで、複数Workersインスタンス間では機能しない。
   Cloudflare移行時は両方をD1/KVのロック機構に置き換える必要がある。
3. **時刻表記まわり**: Render内スレッドのスケジューリングは`datetime.now(JST)`ベースの自前ループ（CLAUDE.md
   「すべての時刻はJST」規約通りだが、実装はPythonスレッドのsleep計算に依存）。GitHub Actionsのcronは
   UTC基準で、各workflowファイル内で「JST→UTC変換済みの分表記」を手計算でコメントしている
   （例: 16:00 JST = `cron: "0 7 * * *"`相当）。Cloudflare Workers Cron Triggersも同様にUTC基準のため、
   **三者（Renderスレッド／Actions cron／将来のWorkers Cron）でJST↔UTC変換がそれぞれ別の場所に
   手書きされる**状態になりやすく、ズレの原因になりやすい。一箇所に変換ロジックを集約すべき。
4. **二重トリガー構成**: `line-notifications.yml`のコメントに明記されている通り、GitHub Actionsの`schedule`
   トリガーは過去に遅延・欠落実績があり、現在は「cron-job.org（外部）→Actions workflow_dispatch→Render API」
   という多段構成になっている。移行時にこの多段性を単純化せずに増築すると、障害点が増える。
5. **Redisキー空間の暗黙の結合**: `_fc_redis_get/set`、`_obs_redis_*`、`_field_cache_get/set`のキー命名規則は
   `start.py`・`jobs/*.py`・`line_integration.py`の複数ファイルに分散して「同じ文字列パターン」で書かれており、
   一元化されたスキーマ定義が無い。D1移行時にスキーマを一箇所に定義し直す好機だが、逆に言えば
   **現状は暗黙の契約に依存しており、どのファイルがどのキーを読むかを機械的に追跡しにくい**（本書の
   figured outはgrepベースの推測であり、保証はない）。
6. **CLAUDE.mdの記述が信頼できない**: §0で示した通り、行数・エンドポイント数・使用ファイルの記述が
   実コードと食い違っている。分離作業中に「ドキュメントに書いてあるから」という理由だけで判断すると、
   誤った前提で設計してしまう。実装（grep/import追跡）を一次情報として扱うべき。

### 4.4 本書のスコープ外だが記録しておく推奨事項

- requirements.txtから本番非依存の重量パッケージ（§0表参照）を分離する（別の変更として提案し、承認を得てから実施）。
- CLAUDE.mdの行数・エンドポイント数・モバイル版記述・n8n記述を実態に合わせて更新する。
- トップレベルに散らばる約75個の未archiveな研究スクリプトと、孤立データ（死にJSON、`CUsersichry.cdsapirc`、`_UL`）を
  `archive/`またはリポジトリ外へ整理する。

---

## 5. 要約

- **start.pyの責務ブロック数**: 10種（気象データ取得／予報計算／DB読み書き／API応答／画面配信／LINE連携／
  通知／精度検証／その他ユーティリティ／※海霧アラートは独立責務として存在せず予報計算に統合済み）。
  関数・クラス定義214個、Flaskルート68個（CLAUDE.md記載の「13個」から大幅に増加）。
- **archive候補の件数**: 既存`archive/`93ファイルに加え、トップレベルに残る未archive研究スクリプト
  約75ファイル＋孤立データ（PNG28枚・netCDF5本・JSON約35本・死にJSON8本等）約91ファイル＝
  **合計で約260ファイルがarchive/整理候補**（リポジトリ全459ファイルの過半数）。
- **分離のステップ数**: 6ステップ（Step0=本調査、Step1=依存関係とファイル整理、Step2=49点グリッド計算の
  Actions化、Step3=334地点予報計算のActions化、Step4=静的配信のPages移行、Step5=薄いAPIのWorkers+D1移行、
  Step6=状態変更系・リアルタイム系の扱いを別途検討）。
- **最大のリスク3点**:
  1. Renderのephemeralファイルシステムに依存する処理（`seasonal_outlook.json`、`edit_locks/`）がCloudflareの
     ステートレス実行モデルでは動かない。
  2. GitHub Actionsのcron trigger自体が過去に複数回の遅延・欠落を起こしており（workflowコメントに記録済み）、
     「外部cron-job.org→Actions→Render」という多段構成がすでに存在する脆さを、分離を進めるほど増築してしまう危険。
  3. CLAUDE.mdを含むドキュメント群が実コードと食い違っており（行数2.3倍、エンドポイント数5倍超）、
     分離設計をドキュメントベースで進めると誤った前提を引き継ぐ。

本書は `docs/phase0_inventory_and_design.md` として保存した。本番コード・設定ファイルの変更は行っていない。
