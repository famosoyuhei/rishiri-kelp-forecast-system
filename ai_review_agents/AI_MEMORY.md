# 🧠 AI社員 共有メモリー

> **使い方**: Claude CodeやCoworkでAI社員を動かした後、
> 発見した重要事項をこのファイルに追記してください。
> 次のセッションの冒頭で「AI_MEMORY.mdを読んでから作業してください」と
> 伝えるだけで、前回の続きから始められます。

---

## 📌 現在の既知問題（未解決）

| # | 重大度 | 担当社員 | 問題 | 発見日 | 状態 |
|---|--------|---------|------|--------|------|
| 1 | 🟡 MAJOR | 社員13 | `CORS(app, origins=[...])` にステージング環境URLがあれば追加が必要 | 2026-05-25 | 本番URL+localhostのみ設定済み。追加URLがあれば要対応 |
| 2 | 🟡 MAJOR | 社員9 | LINE `/api/line/status` エンドポイントに認証なし（誰でもLINE接続状況を確認可能） | 2026-05-25 | **✅修正済(2026-05-31)** `X-Admin-Secret` ヘッダー認証を追加。未設定時は開放（後方互換） |
| 3 | 🟡 MAJOR | 社員13 | `flask-limiter` のインメモリストレージ（Render再起動でリセット）。本番はRedis推奨 | 2026-05-25 | **✅修正済(2026-05-31)** Upstash REST URLから `rediss://` URI を自動導出してRedis化。未設定時は `memory://` にフォールバック |
| 4 | 🟡 MINOR | 社員12 | `_FIELD_CACHE_TTL` がインメモリ（Workerプロセス間でキャッシュ共有不可） | 2026-05-25 | **✅修正済(2026-05-31)** Upstash REST API でハイブリッドキャッシュ実装（Redis primary + インメモリ fallback） |
| 5 | 🔴 CRITICAL | 社員7/12 | `static/icons/icon-192x192.png` / `badge-72x72.png` 欠損。通知アイコンが表示されない | 2026-05-28 | **✅修正済(2026-05-28)** Pillowで192×192/72×72 PNG生成。kelp_drying_map.html 3箇所+SW統一 |
| 6 | 🟡 MAJOR | 社員5 | `dashboard.html:791` が廃止済み `/api/analysis/contours` を呼ぶ（410エラー） | 2026-05-28 | **✅修正済(2026-05-28)** `/api/analysis/field` に移行。ボタン刷新（等値線→分布図5種） |
| 7 | 🟡 MAJOR | 社員11 | `/api/forecast` URLに `shortwave_radiation` 未含有（`direct_radiation` 使用中、fieldと不整合） | 2026-05-28 | **✅修正済(2026-05-28)** hourlyに `shortwave_radiation` 追加。solar_radiation は SW優先/DR fallback |
| 8 | 🟡 MAJOR | 社員8 | 降水量レイヤー追加後、チャットボットに降水量レイヤーの説明が未追加 | 2026-05-28 | **✅修正済(2026-05-28)** PATTERNS contourにキーワード8個追加。respondContour()を全レイヤー説明に更新 |
| 9 | 🟡 MAJOR | 社員6 | scoreColor閾値（70/50/30点）が `_score_color()`（80/50点）と不一致 | 2026-05-28 | **✅修正済(2026-05-28)** kelp_drying_map.html 2671/2808行 → 80/50の2閾値に統一 |
| 10 | 🟡 MAJOR | 社員13 | `imageDiv.innerHTML` に `data.message` を直接inject（XSSリスク低いが原則違反） | 2026-05-28 | **✅修正済(2026-05-31)** `_esc(data.message)` に変更（ルールF準拠） |
| 11 | 🔴 MAJOR | フェーン多変数整合性監査担当 | `_build_rishiri_grid()`の山頂座標(45.1800/141.2392)がPR#19で統一したはずの`SUMMIT_LAT/LON`(45.1786/141.2419)と不一致。`_compute_score_field()`側のフェーン温位差計算に系統誤差(概算+1.67℃、較正レンジ1.384℃より大)混入 | 2026-08-04 | **✅修正済(2026-08-04)** `_CLAT/_CLON`を`SUMMIT_LAT/SUMMIT_LON`参照に変更。`tests/test_leeward_solar_boost.py`17件全パス、`check_consistency.py`全通過を確認 |
| 12 | 🟡 MINOR | フェーン多変数整合性監査担当 | `local_risk_adjustments.notes`（フェーン補正の説明文）がkelp_drying_map.htmlのどこにも表示されない。島内分布ツールチップは霧補正のみ表示 | 2026-08-04 | **✅修正済(2026-08-04)** `renderRiskNotes()`を追加し干場詳細パネルに内訳表示。実際にフェーン適用中の干場(H_1021_2473)のライブデータで動作確認済み |
| 13 | 🟢 MINOR | フェーン多変数整合性監査担当 | `_get_summit_hourly_temps()`と`_fetch_open_meteo_multi()`で山頂気温取得のモデル指定が不統一（`auto` vs `jma_seamless`明示） | 2026-08-04 | 局所修正は見送り（片方だけ直すと同一経路内で新たな不整合を生むため）。2026-08-04にChatGPTへ再検証依頼し妥当性確認。ただし「無期限放置」ではなく分類不一致率の影計測が推奨されている（未実装） |
| 14 | 🟡 MINOR | フェーン多変数整合性監査担当 | `get_forecast()`内で`stage_analysis['overall_score']`に霧/フェーン/SST補正を直接加算していたが、`predicted_completion_time`は補正前の値から既に文字列確定済みのため、`estimated_drying_time`（UIの「🕒 予測乾燥時間」表示、実際に表示されている）が古いまま更新されない矛盾があった | 2026-08-04 | **✅修正済(2026-08-04)** `stage_analysis['overall_score']`への直接補正を削除し、`calculate_stage_based_drying_assessment()`が返す生の値のまま保持（overall_scoreとpredicted_completion_timeが常に整合）。`foehn_bonus`等の表示用内訳値は引き続き算出 |
| 15 | 🟠 MAJOR候補 | フェーン多変数整合性監査担当（ChatGPT再検証で新規発見） | `_get_summit_hourly_temps()`の30分キャッシュ(`_field_cache_get/set`)と、干場側の毎回フレッシュ取得の間で、Open-Meteoのモデル実行世代がズレるタイミングが理論上あり得る（`/api/forecast`経路のみ。`_compute_score_field()`は全点を同一並列取得のため対象外）。`theta_spot - theta_summit`が異なる実行世代同士の比較になり得る | 2026-08-04 | **📊 診断ログ実運用化済(2026-08-05)** 環境変数`FOEHN_DIAGNOSTICS_ENABLED=true`をRenderに設定すると`rishiri_kelp.foehn_diagnostics`専用ロガー（app.loggerと独立、propagate=False）からINFOログが出力される。未設定時は従来どおり抑制、欠損WARNINGは常時出力。ハンドラ多重追加防止済み。予報値・キャッシュ動作・判定結果への影響なしを再確認。ロジック自体の修正（C項の影計測含む）は計測結果待ちで未着手 |
| 16 | 🔴 CRITICAL（本番障害） | Eの観測作業中に発見 | `_fc_redis_set()`のUpstash REST書き込みが`POST /set/<key>` + body`["EX", ttl, payload]`という誤った形式で、Upstashが配列全体をそのまま値として保存していた。結果、`_field_cache_get()`のRedis経由キャッシュヒットが常に破損データ（例: `['EX', 1800, '{"time":...}']`）を返し、2026-08-05に`FOEHN_DIAGNOSTICS_ENABLED=true`設定→再デプロイ直後、`/api/forecast`が全滅（500→ホットフィックスで503→今回の根本修正で解消）。ログ調査で`/api/analysis/field`（`get_analysis_field()`, L5228付近）でも**今回の変更と無関係な時刻(02:54, 03:09)**に同じ原因の500が既に発生しており、`_field_cache_get/set`を使う既存キャッシュ全般が前から間欠的に壊れていた既存バグと判明 | 2026-08-05 | **コード修正はデプロイ済み(commit fb77464, 2026-08-05)、本番検証は一部保留 🟡**。`_fc_redis_set()`をUpstash REST root endpointへの`["SET", key, payload, "EX", ttl]`（Redis本来の引数順）に修正し、`{"result":"OK"}`確認を追加。`_FC_KEY_PREFIX`を`fc:`→`fc2:`にバージョンアップし旧破損データを遮断。`_field_cache_get()`にdict型必須の共通ガードを追加。`get_analysis_field()`のキャッシュヒット処理を copy-then-mutate に修正。`tests/test_field_cache.py`(15件、HTTP mock で送信JSON配列を直接検証)新規追加、既存202件+新規15件全パス。デプロイ後`malformed value`警告は再発なし（修正は効いている兆候）。**ただし検証者自身の連続テストによりOpen-MeteoがRenderサーバーIPを429でレート制限しており、8項目の本番検証（/api/forecast・/api/analysis/fieldの200連続確認、キャッシュミス/ヒット値の一致等）はまだ完了と扱わない**。429解消後、間隔を空けた単発確認（/api/forecast×2、/api/analysis/field×2、計4回程度）で再開する。詳細は項目17参照 |
| 17 | 🟠 MAJOR候補（運用リスク） | 項目16のデプロイ検証中に発見 | 2026-08-05、根本修正のデプロイ後検証中、**Open-MeteoがRenderサーバーIPを429（Too Many Requests）でレート制限**。ローカルPCから直接Open-Meteoを叩くと200成功するため、Render側IP限定の制限と確認。原因は本日のデバッグ作業の累積リクエスト量（項目16の破損キャッシュが直っていなかった期間、`_get_summit_hourly_temps()`が常にキャッシュミス扱いとなり毎回フレッシュ取得していたことも一因）。5分待機後も解消せず、時間単位クォータ枯渇の可能性。**根本的な構造リスク**: 331干場は個別に`/api/forecast`ごとにOpen-Meteoを都度取得する設計のため、無料APIの日次・時間上限に本質的に接近しやすい（`_compute_score_field()`の49点グリッドのみ`_fetch_open_meteo_multi()`で複数座標バッチ取得済み、個別干場予報は未対応） | 2026-08-05 | 未着手・調査継続中。**中期対応候補**（未実装、規模の大きい変更のため別タスク）: ①複数座標のバッチ取得（Open-Meteoは緯度経度カンマ区切りで複数地点を1リクエストで返せる。`_fetch_open_meteo_multi()`と同じ手法を`/api/forecast`にも適用）、②定期一括更新+Redisスナップショット方式（ユーザーリクエスト時にOpen-Meteoを都度叩くのではなく、バックグラウンドジョブが定期的に全干場分をまとめて取得しRedisに保存、APIは保存済みデータを返すだけにする）、③Open-Meteo有料プラン検討。**短期対応候補**（未実装）: 429発生時にTTL切れ後もキャッシュを保持し「stale-if-error」的にフォールバック提供する設計（フィージビリティのみ検討、大規模変更のため今回はデプロイしない — 実装時は最大許容staleness・レスポンスへの「古いデータ」明示・`/api/forecast`と`/api/analysis/field`双方への統一適用が必要） |

---

## ✅ 解決済み問題

| # | 重大度 | 問題 | 解決日 | 修正コミット |
|---|--------|------|--------|------------|
| C-1 | 🔴 CRITICAL | `matplotlib` をサーバーサイドで使用（Render Free Planでメモリ超過リスク） | 2026-05-25 | `generate_contour_map()` 約500行を完全削除、`/api/analysis/contours` → HTTP 410 に変更 |
| C-2 | 🔴 CRITICAL | `app_icon.png` と `logo.png` のパス不一致（調査結果: 同一ファイルでMD5一致。誤検知） | 2026-05-25 | 対応不要と確認 |
| C-3 | 🔴 CRITICAL | `get_analysis_field()` のdispatchブロック欠落（`cache_key`・`target_date`未定義、if/elif全体なし） | 2026-05-25 | 変数割り当て＋if/elif/else分岐を完全復元 |
| M-1 | 🟡 MAJOR | `datetime.now()` をタイムゾーンなしで使用（UTC環境のRenderでJSTオフセットバグ） | 2026-05-25 | モジュール先頭に `JST = timezone(timedelta(hours=9))` 追加、全11箇所を `datetime.now(tz=JST)` に変換 |
| M-2 | 🟡 MAJOR | `CORS(app)` で全オリジン許可（本番環境でセキュリティリスク） | 2026-05-25 | `CORS(app, origins=["https://rishiri-kelp-forecast-system.onrender.com", "http://localhost:5000", "http://127.0.0.1:5000"])` に変更 |
| M-3 | 🟡 MAJOR | APIレート制限なし（`/api/forecast` が無制限→Open-Meteo連続呼び出しリスク） | 2026-05-25 | `flask-limiter` 導入、`/api/forecast` に30回/分、`/api/analysis/field` に20回/分の制限を追加 |
| M-4 | 🟡 MAJOR | `/add` エンドポイントでCSV Injection（改行・NULLバイトをCSVに書き込み可能） | 2026-05-25 | `_sanitize_csv_field()` 関数追加、town/district/burakuをサニタイズ |
| M-5 | 🟡 MAJOR | `/api/analysis/contours` の非推奨エンドポイントが旧コードのまま動作 | 2026-05-25 | matplotlibブランチ → HTTP 410 Gone レスポンスに差し替え |
| M-6 | 🟡 MAJOR | `manifest.json` に存在しないPNG画像を参照（`screenshots` セクション） | 2026-05-25 | `screenshots` セクションを丸ごと削除 |
| M-7 | 🟡 MAJOR | `manifest.json` のショートカットアイコンに存在しないPNGを参照 | 2026-05-25 | 全ショートカットアイコンを `/static/icons/icon.svg` に変更 |
| M-8 | 🟡 MAJOR | `line_integration.py` のLINE署名検証スキップ警告が `WARNING` レベル（見落としリスク） | 2026-05-25 | `logger.error()` に昇格し、Renderで必須設定を促すメッセージに変更 |
| M-9 | 🟡 MAJOR | `<canvas>` 要素にaria属性なし（アクセシビリティ違反） | 2026-05-25 | `emagramCanvas` と `forecastChart` に `role="img"` と `aria-label` を追加 |
| M-10 | 🟡 MAJOR | GitHub ActionsのCI（flake8）で `.venv` をスキャンして誤F821大量発生 | 2026-05-25 | `quality.yml` の `--extend-exclude` に `.venv` と `rishiri-kelp-forecast-system` を追加 |
| CI-1 | 🔴 CRITICAL | 7つのヘルパー関数が `start.py` から欠落（rebaseで消失）→ F821エラーでCI失敗 | 2026-05-25 | `_field_target_date` / `_fetch_open_meteo_multi` / `_extract_day_window` / `_safe_max` / `_safe_min` / `_safe_avg` / `_safe_sum` を完全復元 |

---

## 🏛️ 確定した設計判断（覆さないこと）

- **降水量閾値**: `precipitation == 0`（`< 1` は不可。0.5mm雨でも昆布干し不可）
- **降水ゲート**: `calculate_enhanced_drying_score()` 末尾に必ず最終ゲートを置く（`>=0.5mm → cap 8`, `>0mm → cap 30`）。局所リスク調整は呼び出し側で適用する
- **4補正の統一**: CAPE・霧・フェーン・SST は `/api/forecast` と `_compute_score_field` の両方で同じ関数/ロジックで計算すること。片方だけ0固定は不可
- **SST取得**: 島は直径20kmのため Marine API は島中心1点（45.1821N, 141.2421E）で代表。48格子点で個別取得は不要
- **時刻統一**: すべてJST（UTC+9）。`datetime.now()` ではなく `datetime.now(JST)` を使う
- **気温補正**: 削除済み（Open-Meteoが自動補正するため二重補正を避ける）
- **特別地点**: A_/R_ プレフィックスの3地点は削除禁止・記録禁止
- **4ファイル同期**: CSV/KML/JS/Records は常に同時更新。単独更新は不可

---

## 📊 レビュー実施履歴

| 日付 | モード | 担当社員 | 🔴CRITICAL | 🟡MAJOR | 🟢MINOR |
|------|--------|---------|-----------|---------|---------|
| 2026-05-25 | /full-review（13エージェント全員） | 社員1〜14 | 3件発見→**0件**（全修正） | 22件発見→**4件残**（低優先度のみ） | 47件検出（次バージョン対応） |
| 2026-05-25 | /quick-review（高速5項目） | 統括社員 | **0件** ✅ Go判定 | - | - |
| 2026-05-28 | /full-review（13エージェント全員） | 社員1〜13 | **2件**（通知アイコンPNG欠損）| **11件**（dashboard/SW/API/chat等） | 12件 → **全修正済(2026-05-28)** |
| 2026-05-31 | /full-review（17エージェント全員） | 社員1〜17 | **0件** ✅ | **2件**（manifest.json version / LINE L1違反）→ **全修正済(2026-05-31)** | 2件（scoreColor同期・SW命名）→ **全修正済(2026-05-31)** |

---

## 🗓️ 今週のスプリント状況

**リリース目標日**: 2026年5月31日（あと2日）

### 2026-05-29 完了
- [x] ~~お気に入り・Web通知の完全削除（v2.6.5）~~
- [x] ~~LINEリッチメニュー文字化け修正~~
- [x] ~~モバイルスクロール修正（v2.6.7）~~
- [x] ~~LINE予報ヒント・降水量行・友達追加誘導（v2.6.8）~~
- [x] ~~Upstash Redis設定確認~~
- [x] ~~CLAUDE.md / AI_MEMORY.md 更新（ドキュメントv2.3）~~
- [x] ~~UptimeRobotでRenderスリープ防止（monitor #803177862）~~
- [x] ~~`登録解除 呼び名` コマンド追加（v2.6.9）~~
- [x] ~~干場削除にLINE登録チェック追加・ブロック理由一括表示（v2.6.10〜11）~~

### 2026-05-28 完了
- [x] ~~二重リング49点グリッドの実装・微調整~~（完了）
- [x] ~~時刻選択UIのスコア時無効化~~（完了）
- [x] ~~降水量レイヤー実装（島内分布タブ）~~（完了）
- [x] ~~/full-review 実行 → CRITICAL 2件 + MAJOR 11件確認~~（完了）
- [x] ~~CRITICAL修正（PNG生成 + パス統一）~~（完了）
- [x] ~~MAJOR MA-1〜MA-5 修正（dashboard/shortwave/chatbot/HTTP207/scoreColor）~~（完了）
- [x] ~~整合性3大予防ルール → CLAUDE.md 追記 + check_consistency.py 新規作成~~（完了）
- [x] ~~MINOR 12件全修正 + CLAUDE.md ミニルール集A〜H追記~~（完了）

### 残タスク（5/31まで）
- [x] ~~/full-review（17エージェント）実行 → CRITICAL 0件、MAJOR 2件修正済み（2026-05-31）~~
- [ ] 漁師さんにURL＋RELEASE_GUIDE_FOR_FISHERMEN.mdを共有（5/31）
- [ ] MA-10残件（XSSリスク低優先度）は5/31後でOK
- [ ] kelp_drying_map.html 7,000行超過 → 次回大型機能追加時にJS分離

### 2026-05-31 完了
- [x] /full-review（17エージェント全員）実行
- [x] MAJOR #1修正: manifest.json version "2.6.12" → "2.6.15"
- [x] MAJOR #2修正: line_integration.py L664 L1ルール違反（干場ID直接入力誘導）→ Webアプリへの誘導に変更
- [x] MINOR #1修正: kelp_drying_map.html scoreColor JS→Python _score_color() に16進値同期
- [x] SW version v2-6-16 → v2-6-17 にバンプ（kelp_drying_map.html変更に伴う必須更新）
- [x] 降水量実測比較ループ実装（v2.6.15）: _auto_compare_precip_forecast(), /api/nowcast/precip

---

## 💬 セッションログ（新しい順）

### 2027-01-02（干場を選ぶたびに例外が出る不具合の修正・旧等値線マップの残骸を削除）

- **原因**: v2.6.1で `#contourMapSection` をHTMLから消したのに、`selectSpot()` を包む処理が参照し続けていた。旧等値線マップのJS（`showContourMap()`・`loadCalibrationData()`・`loadContourAnalysis()` など）はすべて廃止済みと確認して削除した。
- **影響**: 例外は呼び出し元も止めていた。ポップアップの「LINE通知登録」を押しても、登録欄へのスクロールと呼び名欄へのフォーカスが動いていなかった（修正後は動く）。
- **要素をHTMLから消すときは、その `id` をJSでも検索すること。** 干場選択まわりは `node scripts/test_select_spot_elements.mjs` で検出できる。
- **未対応**: `start.py` の `/api/forecast_calibration` は画面から呼ばれなくなった（APIは残した）。

### 2026-12-23（LINE登録が全員分消える経路の修正・干場削除の確認強化）

- `line_subscriptions` は全員分が1つの値。読み取り失敗を「登録者なし」とみなして書き戻すと全員の登録が消えていた。
- **ルール**: 登録データを変更する処理・「登録者がいない」ことの確認には `load_subscriptions_strict()` 系
  （`get_subscription()` / `upsert_subscription()`）を使う。`load_subscriptions()` は表示・配信用で、書き戻しに使わない。
- `save_subscriptions()` は保存を確認できなければ `SubscriptionsNotSaved` を投げ、利用者に再送をお願いする。
  1つの操作の変更は1回の `upsert_subscription()` にまとめる（分けると途中失敗後の再送が効かない）。

### 2026-07-22（フェーン検知の06時アンカー化・地形断面プロトタイプ・世界の技術調査）

**背景**: 前日の`FOEHN_PHYSICS_AUDIT_20260721.md`で「弱い風下日でも補正が効きすぎる」問題を発見した続き。

**実施内容**（すべてスクリプトでの検証のみ、`start.py`は未変更）:
1. **06時アンカー方式**: 代表風向を04-16時平均→06時単独の実測値に変更（ユーザー指摘: 昼は谷風・海風収束のノイズが乗る）。50日バックテストで①風上完全不変②風下スコア50/50日で上昇（平均+11.5点）③風下日射50/50日で上昇（平均+86W/m²）④気温96%の日で風下高温⑤湿度84%の日で風下低湿度、を確認。
2. **山頂座標の誤りを発見**: `start.py`のSUMMIT定数(45.1800,141.2392)はGSI標高で1551.2mしかなく、JMA公式の山頂座標(45.1786,141.2419, 45°10'43"N 141°14'31"E)では1700.2m（文書値1721mとほぼ一致）。約260m水平にズレていた。
3. **地形断面（streamline effective barrier height）プロトタイプ**: 各地点の06時風上方向に地形をサンプリングし、実際に超える標高を使う設計。Open-Meteo Elevation APIの1日クォータを使い果たし（複数回のリトライ試行錯誤が原因）、国土地理院(GSI)標高API（1mレーザー、Rishiri全域カバー確認済み）に切替。ただし2kmグリッド解像度では山頂を1,246mまでしか捉えられず、かつ実装コストが高い割に「弱い日/強い日」比例性の改善は限定的（0.76→0.65、地形なし角度改良のみでも0.69まで到達）と判明。
4. **山頂(R_1800_2392)を精密アンカーとして注入**する案を検証 → 地形の絶対精度は上がるが（194/2400地点日で発動）、比例性は逆にやや悪化（0.65→0.69）。地形は「地理的に静的」なため日々の大気の強弱とは無関係、という理由を特定。
5. **コスト対効果の結論**: 山頂座標修正＋`_leeward_intensity()`の角度ランプ改良（不感帯90°→100°、二乗ランプ化）が最も安価（`start.py`定数・数式数行、外部依存なし）で、比例性0.76→0.69まで改善。地形断面は「ついで」の追加候補（データ取得済みでコストほぼゼロだが主目的の解決にはならない）。
6. **世界の技術調査**（`AGENT_foehn_parameterization_research.md`新設）: MeteoSwissの客観的フェーン指数（Dürr 2008、2008年から運用中）が**山頂リファレンス観測点との温位差**で判定する方式と判明。本システムには既に山頂特別地点(R_1800_2392)の予報インフラがあるため、幾何学的な角度×風速ランプより**実測（予報）ベースの山頂-地点差分**の方が精度・コストともに優れる可能性が高いと結論。詳細は`FOEHN_PARAMETERIZATION_RESEARCH_20260722.md`。

**訂正**: 本ログ執筆時点では「PR #18は既にマージ済み」と誤認していたが、実際は**未マージ（OPENのまま）**だった。実装着手時に発覚し、PR #18の内容（連続値検知・50%上限・15点上限）を本セッション最終PRに統合してPR #18はクローズする方針に変更（下記「実装完了」参照）。

**実装完了（同日 2026-07-22 続き）**:
MeteoSwiss式（山頂温位差ベース）を`start.py`に実装。詳細:
- `_compute_foehn_intensity_hours()`新規実装（旧`_leeward_intensity()`/`_compute_foehn_hours()`置き換え）。06時角度ゲート(>90°)＋山頂(R_1800_2392基準、JMA公式座標45.1786/141.2419に修正)との温位差でスケーリング
- `_get_summit_hourly_temps()`新規実装。`_field_cache_get/set()`流用でRedis+インメモリ30分キャッシュ、新規APIコールは実質1回/30分
- `_apply_leeward_solar_boost()` 30%→50%、`_apply_local_risk_adjustments()`フェーンボーナス 8pt→15pt（stage_analysis側と統一）
- 較正定数はキャッシュ済み50日データで再計算（山頂標高1721m定数を反映）: LOW=-6.65, HIGH=-5.266
- 検証: 風上完全不変（差分0.0）、比例性0.76→0.518、`/api/forecast`・`/api/analysis/field`ともローカル起動で実地確認済み、テスト17件全パス
- PR #18はこのPRに統合されるためクローズ（マージしない）
- ブランチ: `feature/foehn-meteoswiss-index`（`main`＝PR#17マージ後の状態から分岐）

---

### 2026-07-21（風下側フェーン補正の実装・バックテスト・物理監査）

**背景**: 漁業者フィードバック「南西風で鴛泊、北東風で沓形が、曇り予報でも実際は晴れて乾く」に対応。

**実施内容**:
1. **PR #17**: `_apply_leeward_solar_boost()` 新規実装。フェーン判定時間の比率でスコア入力用日射量を最大+30%補正（マージ済み）
2. **50日バックテスト（AMeDAS2点）**で反転日数=0件を発見 → **PR #18**: フェーン検知を離散AND条件（角度差>150°かつ風速>3m/s毎時間同時）から連続値 `_leeward_intensity()` に変更、倍率を30%→50%、フェーンボーナス上限8→15点に引き上げ（→2026-07-22時点で未マージと判明。2026-07-22実装で内容ごと統合、PR #18はクローズ）
3. ユーザー指摘「代表風向は06:00の実測値のみを使うべき（昼は谷風・海風収束のノイズ）」→ **スクリプト側のみ**06時アンカー方式で再シミュレーション（`start.py`は未変更）
   - 結果: 風上完全不変、風下スコア50/50日で上昇（平均+11.5点）、日射50/50日で上昇（平均+86W/m²）、気温96%の日で風下高温（平均+0.41℃）、湿度84%の日で風下低湿度（平均-1.12%）
4. **`ai_review_agents/AGENT_foehn_physics_audit.md` 新設**: 新潟・浜松のフェーン実測データ（富山+7.9℃、教科書2500m越え+7.2℃、浜松41.1℃の伊吹山地1,377m要因等）と比較する専任AI社員を追加
5. **`FOEHN_PHYSICS_AUDIT_20260721.md`**: 気温差3分位で補正量を検証 → **弱い風下日（気温差+0.13℃、ノイズレベル）でも平均+9.81点というほぼ最大値近い補正が乗っており過大補正の疑い**。原因は `_leeward_intensity()` の角度ランプが90°から間髪入れず立ち上がる設計。修正案（不感帯の追加、二乗ランプ化）を提示済み、**未実装**

**次回やること**:
- `_leeward_intensity()` のランプ形状修正（90°起点の不感帯追加 or 二乗ランプ）を実装するか判断
- 06時アンカー方式を実際に `start.py` に反映するか判断（現状スクリプトのみ）
- 修正後は再度「気温差3分位 vs 補正量」の比例関係を検証してから本番反映

---

### 2026-06-14（降水量比較ループの Redis 永続化 + 04:00-16:00 窓統一）

**実施内容**:

#### 背景確認
- 「干せません通知が続いている」→ Open-Meteo Archive API で6月上旬の実測降水量を確認
  - 6/6: 0mm、6/7: 0mm、6/8: 微量、6/9〜12: 0mm — 降雨は限定的
  - →「干せません」通知の原因は降水量ではなくスコア閾値の問題の可能性が高い
- 予報 vs 実測比較が機能していない根本原因: Render のエフェメラルファイルシステムがデプロイ毎にリセットされ `amedas_data/` と `forecast_history/` が消える

#### コミット 68e93f5: AMeDAS+ナウキャスト降水量をRedisに永続化
- `_obs_redis_get()` / `_obs_redis_set()`: AMEDAS・ナウキャスト用 Redis 汎用ヘルパー
  - key: `amedas:obs:{station_id}:{YYYYMMDD}`, TTL: 90日
- `_collect_amedas_from_openmeteo()`: Redis 優先 → ローカルファイル migration → API 取得 → Redis保存 の順
- `_auto_compare_precip_forecast()`: AMEDAS データ読み込みを Redis 優先に変更
- `_record_nowcast_snapshot()`: 全334干場のナウキャスト降水量を `nowcast:daily:{YYYYMMDD}` に保存
  - NX dedup キー `nowcast:snap_done:{YYYYMMDD}:{HHMM}` (1時間TTL) で重複防止
  - `_daily_amedas_collection()` (03:00 JST) と `_scheduled_line_notify()` から呼び出し
- `/api/collect_amedas?days=14` で June 1〜13 のバックフィルを実行済み

#### コミット b7847d8: 予報履歴の降水量を04:00-16:00積算に修正
- `_save_forecast_history()` に `precipitation_0416` フィールドを追加
  - `/api/forecast` の `hourly_details` から時刻4〜16のデータを積算
  - `precip_0416 = round(sum(h.get('precipitation', 0) or 0 for h in hourly_data[4:17]), 2)`
  - 旧 `precipitation` (24時間合計) も互換用に残す

#### コミット 6d816fa: 乾燥スコアの降水量判定を04:00-16:00積算に変更
- `/api/forecast` の各日スコア計算で `daily['precipitation_sum'][i]` → 時間別データから04:00-16:00のみ積算に変更
  ```python
  start_hour = i * 24 + 4
  end_hour   = start_hour + 13
  precipitation = round(sum(p for p in _ph[start_hour:end_hour] if p is not None), 2)
  ```
- **設計根拠**: 干場は砂利。前夜どんなに雨が降っても04:00-16:00が0mmなら「干せる」と判定すべき

#### コミット 3bf3920: forecast_history を Redis に永続化
- `_obs_redis_scan_keys(pattern)`: SCAN ページング対応の新ヘルパー（count=500、cursor=0まで繰り返し）
- `_save_forecast_history()`: Redis に `forecast:hist:{spot_name}:{target_YYYYMMDD}` として保存
  - 同一 `forecast_date` の重複登録を dedup チェックで防止
  - ローカルファイルは副（バックアップ）、Redis が主
- `_auto_compare_precip_forecast()`: 予報履歴読み込みを Redis SCAN 優先に変更
  - SCAN pattern: `forecast:hist:*:{date_str}` → 全干場を一括取得
  - `fc_precip` は `precipitation_0416` 優先（旧データは `precipitation` で代替）
  - ローカルファイル fallback も維持（開発環境向け）
- SW: v2-6-21 → v2-6-22

**設計確認**:
- `/api/forecast` の降水量は 04:00-16:00 積算のみ（`_compute_score_field` も `_extract_day_window()` で同様）→ 完全統一
- `forecast:hist:*` キーは今夜 16:00 通知から蓄積開始、翌日以降の比較で利用可能

---

### 2026-05-31（v2.6.15〜: 降水量実測比較ループ + フルレビュー修正）

**実施内容**:

#### v2.6.15: 降水量実測比較ループ実装
- `_auto_compare_precip_forecast(date_str, station_id='11151')`: 毎朝03:00（AMEDAS収集後）に自動実行
  - `amedas_data/amedas_11151_{date}.json` から04:00-16:00降水量を集計
  - `forecast_history/*/forecast_*_for_{date}.json` を全干場でスキャン
  - `hoshiba_records.csv` と照合して干し記録の有無を確認
  - `feedback_log.csv` に upsert（キー: date + spot_name + days_ahead）
- `FEEDBACK_COLUMNS` 拡張: `actual_precip_0416_mm`, `actual_rain_0416`, `precip_forecast_correct` 等を追加
- `/api/validation/accuracy` に `precip_forecast_accuracy` ブロック追加: `no_rain_precision_pct`, `missed_rain_cnt`, `false_alarm_cnt`
- `/api/collect_amedas` でも手動トリガー時に同期実行

#### v2.6.15: JMA降水ナウキャスト（hrpns）追加
- `GET /api/nowcast/precip`: 250mメッシュ、5分更新、利尻島全334干場対応
- z=10で2タイル（913,367）（914,367）のみ取得 → 全干場カバー
- PNG 4ビットインデックス形式を正確にデコード（実タイルで確認済み）
- キャッシュTTL=300秒、レート制限20/分
- `kelp_drying_map.html`: 「🛰 ナウキャスト（この干場）」行をAMEDASバーに追加
- SW: v2-6-15 → v2-6-16

#### フルレビュー（2026-05-31）修正 → v2.6.15パッチ
- **MAJOR修正1**: `manifest.json` version "2.6.12" → "2.6.15"（ルールD）
- **MAJOR修正2**: `line_integration.py` L664 L1ルール違反修正（「干場IDを直接入力」→ Webアプリ誘導）
- **MINOR修正**: `kelp_drying_map.html` scoreColor 16進値をPython `_score_color()` に同期（ルール1）
  - `#16a34a → #1f9d55`（緑）、`#ca8a04 → #c9a500`（アンバー）、`#dc2626 → #d64545`（赤）
- SW: v2-6-16 → v2-6-17（kelp_drying_map.html変更に伴う必須バンプ）

#### v2.6.15 継続修正（2026-05-31 セッション2）— 全残件完了
- **伝統風名廃止**: `rishiri_wind_names.js` 物理削除。`/rishiri_wind_names.js` ルートを HTTP 410 Gone に変更
- **windDisplay() 統合**: `_WIND_DIR_16`（16方位英略語）+ `_WIND_ARROWS`（8方向矢印）→ `windDisplay(deg)` で `"↙ NE"` 形式に統一
  - kelp_drying_map.html 冒頭の旧 `RISHIRI_WIND_NAMES`/`getRishiriWindName()`/`getWindArrow()` 等 ~80行を削除
  - 日次サマリーカード・時間別テーブル共に `windDisplay()` に統一
- **#10 XSS修正**: `imageDiv.innerHTML` 内の `data.message` → `_esc(data.message)` に変更
- **#2 `/api/line/status` 認証追加**: `LINE_ADMIN_NOTIFY_SECRET` が設定されている場合、`X-Admin-Secret` ヘッダー必須。不一致で HTTP 401
- **#3 flask-limiter Redis化**: `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` から `rediss://` URI を自動導出。未設定時は `'memory://'` にフォールバック
- **#4 `_field_cache_get/set` Redis化**: Upstash REST API を使ったハイブリッドキャッシュ実装
  - `_fc_redis_get()` / `_fc_redis_set()`: REST GET/POST で JSON を EX TTL 付きで読み書き
  - `_field_cache_get()`: Redis primary → インメモリ fallback（同一Worker内の高速再読み用）
  - `_field_cache_set()`: Redis + インメモリに同時書き込み（best-effort）
- **CLAUDE.md 更新**: Section 4「利尻島伝統風名システム」→「風向表示システム（v2.6.15〜）」
- **SW**: v2-6-18 → v2-6-19（start.py + kelp_drying_map.html 変更に伴う必須バンプ）
- **PROJECT_STRUCTURE.md / README.md**: `rishiri_wind_names.js` のエントリを削除

**既知の問題（全て解決済み）**: なし

**設計確認**:
- 実測データ収集の「使命」: 毎日04:00-16:00の実測降水量 → 予報評価 → 干し記録照合 → 手がかり蓄積 ✅
- 1kmメッシュ降水短時間予報（JMA HRPNS）は「機能重複」のため今は実装不要と確認 ✅

---

### 2026-05-29（v2.6.9〜v2.6.11: 登録解除コマンド・削除ブロック改善）

**実施内容**:

#### v2.6.9: `登録解除 呼び名` コマンド追加（コミット 5a8afa2）
- 「干場削除」はWebアプリの物理削除と混同するため「登録解除」に命名
- `parse_command`: `登録解除` / `登録解除 呼び名` を `remove_spot` コマンドにマッピング
- `handle_remove_spot()`: 呼び名 or spot_id で検索し spot_nicknames + spots から削除
- `handle_list_spots()`: 末尾に「個別解除: 登録解除 呼び名」ヒントを追加
- `_HELP_TEXT`: 「干場一覧」「登録解除 呼び名」を追記
- `handle_register_spot_nickname()`: 登録完了メッセージに undo hint（`登録解除 {nickname}`）を追記

#### v2.6.10: LINE登録済み干場の削除ブロック（コミット 0b18158 / d9c196a）
- `delete_spot()` の旧2（お気に入り）・旧3（Web Push通知）を整理
- LINE購読チェック追加: Upstash Redis から `load_subscriptions()` を呼び出し、
  `spots` or `spot_nicknames.values()` に対象干場があれば 403 を返す
- エラーメッセージは「なぜ削除できないか」のみ。登録者特定・解除依頼の文言は不採用

#### v2.6.11: 削除ブロック理由の一括表示（コミット 72b666f）
- 早期リターンをやめ `block_reasons = []` に全理由を収集してから一括 403 を返す
- 記録あり＋LINE登録ありの両該当時も一度のメッセージで全理由を表示

**干場削除の現行条件（3条件）**:
1. 乾燥記録がない（`hoshiba_records.csv`）
2. LINE通知登録ユーザーがいない（Upstash Redis）
3. 同時編集ロックがかかっていない（5分、`edit_locks/`）

**UptimeRobot設定（monitor #803177862）**:
- `https://rishiri-kelp-forecast-system.onrender.com/health` を5分おきにping
- Renderフリープランのスリープ→LINEのreplyToken失効問題を解消

---

### 2026-05-29（v2.6.5〜v2.6.8: LINE一本化・モバイル修正・3機能追加）

**実施内容**:

#### v2.6.5: お気に入り・Web通知を完全削除（コミット ae613cb）
- `favorites` 変数・favoritesPanel・favoritesButton・Web Push Notification 関連を kelp_drying_map.html から全除去
- LINEリッチメニュー文字化け修正（NotoSansJP Black weight + stroke）
- SW v2-6-4 → v2-6-5

#### v2.6.7: モバイルスクロール修正（コミット ba7b644）
- 「7日間予報を表示」「LINE通知」ボタンを押してもパネルが見えなかった問題を修正
- 根本原因: モバイルのflex-direction:columnレイアウトではパネルが地図の下（画面外）に配置される
- 修正: `selectSpot()` に `panel.scrollIntoView({ behavior:'smooth', block:'start' })` を追加（768px以下のみ）
- `openLineRegistration()` も同様のスクロール処理を追加し、nickInput.focus() を350ms遅延実行
- SW v2-6-6 → v2-6-7

#### v2.6.8: LINE予報ヒント・降水量行・友達追加誘導（コミット 58c4814）
**Q1: LINE予報に追加干場ヒント** (`line_integration.py`)
- 新定数 `_ADD_SPOT_HINT = '📍 他の干場も追加したい場合はリッチメニュー「干場登録」からどうぞ。'`
- `handle_today()`, `handle_tomorrow()`, `handle_weekly()` の応答末尾に追加
- `handle_record_start()` にも「他の干場を追加したい場合は〜」ヒントを追加

**Q2: 一般タブ降水量行** (`kelp_drying_map.html`)
- `generateHourlyDetails()` の一般向けカテゴリ末尾に1時間刻み降水量行を追加
- 配色: 0mm=グレー / 0mm超=水色 / ≥1mm=濃青太字 / ≥5mm=赤背景太字
- データは `hour.precipitation ?? 0` で既存の hourly_details から取得（追加API不要）

**Q3: LINE友達追加誘導** (`kelp_drying_map.html`)
- `lineRegisterBtnWrap` の先頭に緑枠ボックスを追加
  - 内容: 「まずLINEで友達追加が必要です」＋「利尻昆布干場予報を友達追加する →」リンク
  - LINE OA: `@766cfpki` / URL: `https://line.me/R/ti/p/%40766cfpki`
- SWバージョン: v2-6-7 → v2-6-8

**Upstash Redis確認**:
- Render環境変数 `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` 設定済みを確認
- `load_subscriptions()` はUpstash優先、失敗時にローカルJSONフォールバック
- `save_subscriptions()` も同様の優先順位
- Redisキー: `line_subscriptions`
- **注意**: Renderの無料プランのファイルシステムはデプロイ毎にリセットされるため、ローカルJSONフォールバックにデータが入った状態でデプロイすると消える。Upstashに書かれたデータは永続

**既知の問題（引き続き未解決）**:
- 問題#2: `/api/line/status` に認証なし（誰でも確認可能）
- 問題#3: flask-limiterのインメモリストレージ（Render再起動でリセット）
- 問題#10: imageDiv.innerHTML に data.message 直接inject（低優先度）

**CLAUDE.md更新内容**:
- バージョン: v2.6.0 → v2.6.8 (2026年5月29日)
- kelp_drying_map.html 行数: 6,235 → 約7,100行（7,000行超過のため次回大型機能追加時にJS分離）
- Section 6: Web通知 → LINE通知に完全書き換え
- ドキュメントバージョン: 2.2 → 2.3
- v2.6.8 / v2.6.2〜v2.6.7 のchangelogエントリを追加

---

### 2026-05-28（島内分布グリッド: 二重リング + 利尻山頂）
**実施内容**: `_build_rishiri_grid()` を適応型48点リングから固定49点（山頂+二重リング）に刷新。

**変更内容**:
- 旧: CSV学習型適応リング 48点（重心45.1757N, 141.2222Eを中心に干場距離中央値で半径を調整）
- 新: 固定設計 49点
  - 利尻山頂 1点: (45.1800N, 141.2392E) `label='利尻山頂'`
  - 内リング 24点: r=7km, 方位 0°/15°/30°/.../345°, `label='内北1'`〜`'内北西3'`
  - 外リング 24点: r=8km, 方位 7.5°/22.5°/.../352.5°（内リングと7.5°千鳥）, `label='外北1'`〜`'外北西3'`

**設計根拠**:
- 利尻島の干場は沿岸 r=6〜9km 帯に分布（CSV測定: 平均7.53km）
- 7km/8kmの二重リングは実際の干場密集帯を網羅しつつ重複を最小化
- 山頂点を追加することで島全体の気象支配点（標高1,721m）のスコアを可視化
- 千鳥配置によりどの方位でも1km未満の空間分解能を確保

**ラベル規則** (8方位 × 3サブ = 24点/リング):
- 内リング: `内{8方位名}{1-3}`（例: 内北1, 内北東2, 内西3）
- 外リング: `外{8方位名}{1-3}`（例: 外北1, 外南東3）

**API検証結果** (`/api/analysis/field?type=score&day=0`):
- `points.Count = 49` ✅
- `points[0].name = '利尻山頂'` ✅
- `points[1].name = '内北1', bearing=0` ✅
- `points[25].name = '外北1', bearing=7.5` ✅（千鳥確認）
- `points[48].name = '外北西3', bearing=352.5` ✅

**次回やること**: 5/31リリース前の最終確認と漁師さんへの共有準備

---

### 2026-05-28（ローカルリスク補正の完全統一）
**実施内容**: `/api/forecast` と `/api/analysis/field` の4補正を完全一致させた（`d20727d`）。

**修正した不整合**:
| 補正 | /api/forecast | _compute_score_field（修正前） | 修正後 |
|---|---|---|---|
| CAPE | assess_cape_risk() | **0固定** | 同じ関数 |
| フェーン | 山頂方位角+angle_diff>150° | **0固定** | 同じ計算 |
| SST | Marine API取得 | **0固定** | 島中心で1回取得→共通適用 |
| 霧 | fog_risk集計 | dewpoint降下法 | 変更なし（同等） |

**実装の核心**:
- `hourly_vars` に `'cape'`, `'wind_direction_10m'` を追加
- ループ前に SST を島中心（45.1821N, 141.2421E）で1回取得（Marine API節約）
- フェーン計算: 格子点→利尻山頂の方位角 + `(wind_dir+180)%360` との角度差 > 150° + 風速 > 3m/s
- 適用順序も /api/forecast に準拠（CAPE → 霧 → フェーン+SST）

**検証結果**:
- `precip=1.7mm` → gate(8) → fog(-10)→0 → foehn(+8) → **val=8** ✓
- `precip=0mm` → 補正なし → **val=17** ✓
- `precip=1.8mm` → gate(8) → fog(-10)→0 → foehn 0 → **val=0** ✓

**次回やること**: 5/31リリース前の最終確認、漁師さんへの共有準備

---

### 2026-05-28（スコア不整合バグの根本修正）
**実施内容**: 島内分布タブと部落ランキングのスコアが大きく食い違う問題を調査・修正・コミット（`cdd8849`）。

**発見した根本原因**:
`calculate_enhanced_drying_score()` が降水量の「加点除外」しか行っておらず、**気温・風速・日射の積み上げ点が雨天でも自由に累積**していた（最大~45点）。
- `/api/forecast` は24時間合計降水量 + デフォルトモデル(ECMWF) で計算 → 0〜7点
- `/api/analysis/field` は04-16 JST窓降水量 + JMA seamlessモデル で計算 → 40〜48点
- 2つのコードパスの「降水ペナルティなし」問題が重複して見かけ上の大差を生んでいた

**修正内容** (`start.py` L1218-1226):
```python
# --- 最終降水ゲート（実測根拠による強制圧縮） ---
# 実測21件: 0.5mm以上は全件乾燥失敗 → 最大8点に強制圧縮（「不可」帯）
# 0〜0.5mm未満（微量）: 最大30点に圧縮（「要注意」帯）
if precipitation >= 0.5:
    score = min(score, 8)
elif precipitation > 0:
    score = min(score, 30)
return max(0, min(100, score))
```

**検証結果**:
- `precip=1.7mm → value=0`（局所リスク調整-10後にclamp）✅ （修正前: 40台）
- 島内全48格子点が `value=0` でランキングと整合 ✅
- `/api/forecast` との視覚的一致を確認 ✅

**設計判断の更新**:
- `calculate_enhanced_drying_score()` の末尾に必ず降水ゲートを置くこと
- 局所リスク調整（fog_penalty等）は呼び出し側で適用するため、ゲートはその前（=基礎スコア）に働く
- 2つのAPIパスが完全に同一スコア関数を使うようになったが、モデル/窓の差は残存（許容範囲）

**次回やること**: 5/31リリース前の残MAJOR対応、漁師さんへの共有準備

---

### 2026-05-28（ベンチマーク推奨機能の実装 — Feature A/B/C）
**実施内容**: グローバルベンチマーク結果に基づく3機能を実装・コミット（`77d47e0`）。

**Feature A: 自然言語サマリーカード（Captain's Brief方式）**
- `generateDailySummary()` + `summaryCardHTML()` を実装
- hourly_detailsから最長連続条件窓（降水0mm + 湿度≤94% + 風速≥2.0m/s）を検出
- 窓終了後リスクブロック: 実降水 > PoP≥60% > PoP≥40% > CAPE≥1000/500 — 事実ベース警告
- 各予報日カードの先頭にカード形式で自動挿入

**Feature B: 全島部落ランキング**
- `loadIslandRanking()`: hoshibaSpotsを部落でグループ化し中心点を選択、~32部落を並列fetch
- スコアを/100表示（/10ではなく）、閾値70/50/30でカラーリング
- 悪天候時のタイブレーカー: 条件窓の長さで二次ソート
- 30分TTL localStorageキャッシュ + 🔄更新ボタン
- `start.py`: `/api/forecast` レート制限 30→60 回/分（並列fetch対応）

**Feature C: 島内分布タブ完成**
- スコアマーカー: `L.circleMarker` → `L.marker` + `L.divIcon`（スコア数値入り円、20/24/28px）
- `_dimSpotMarkers()` / `_restoreSpotMarkers()`: タブ活性中は334干場マーカーを12%に減光
- `field-tooltip` CSSを追加（未定義クラスだった）
- バックエンド(`_compute_score_field`等)は既実装済みを確認済み

**確認済み動作**:
- 48格子点スコアが地図上に数値付きで表示 ✅
- タブ離脱/復帰で干場マーカーの透明度が正確に切り替わる（0.8↔0.12）✅
- field-tooltipが適切なダーク背景で表示 ✅

**次回やること**: 5/31リリース前の残MAJOR対応、または漁師さんへの共有準備

---

### 2026-05-28（グローバルベンチマーク実施）
**実施内容**: `/benchmark-review` スキルを初回実行。世界15本の漁業・沿岸・農業向け専門気象アプリを調査し8軸比較マトリクスを作成。

**結果サマリー**（詳細は `ai_review_agents/BENCHMARK_REPORT_20260528.md`）:
- 本システム現状スコア: **33/40**（PredictWind 30, Windy Marine 29, Meteoblue 29）
- 「漁業特化専門アプリ」カテゴリで**世界最高水準**と評価
- 強み軸: UX(5/5)・精度(5/5)・地域性(5/5)・通知(5/5)
- 改善軸: ビジュアル(3/5)・不確実性(2/5)

**重要発見: WINDY_RESEARCH.mdのロードマップ記述は古い**:
以下が v2.6.2 ですでに実装済みであることを確認:
- CAPE指数（W10）→ `assess_cape_risk()` 実装済み・スコア反映済み
- 降水確率PoP（W11）→ `precipitation_probability_max` 取得・スコア反映済み
- 海水温SST霧リスク（W6）→ `assess_sst_fog_risk()` 実装済み
- ソルナー理論（W9）→ `calculate_solunar_score()` 実装済み
- 霧リスクスコア（CLAUDE.md「未実装」）→ 露点降下量による fog_risk 判定実装済み

**ロードマップへの新規追加推奨**:
1. 「今日の作業サマリー」自然言語出力（Buoyweather Captain's Brief方式）
2. 「最適2時間窓」自動計算（Meteoblue Agro Spraying Window方式）
3. 日別予報信頼度インジケーター★表示（PredictWind方式の簡易版・極小コスト）
4. 干場間「今日のベスト干場」ランキング（Passage Weather概念の応用）

**次回やること**: WINDY_RESEARCH.mdとCLAUDE.mdの「未実装」記述を修正。ビジュアル向上（島内分布タブ）を優先着手。

---

### 2026-05-25（フルレビュー実施 + CRITICAL全修正 + v2.6.2デプロイ）
**実施内容**: Claude Codeで `/full-review`（13エージェント）を初回実行し、発見した全CRITICALを当日中に修正・デプロイ。

**レビュー結果**:
- 🔴 CRITICAL 3件 → 全修正（matplotlib削除 / dispatchブロック修復 / CI F821修復）
- 🟡 MAJOR 22件 → 18件修正、4件残（低優先度 → v2.7.0以降）
- 🟢 MINOR 47件 → 次バージョン対応

**主な修正内容**:
1. **matplotlib完全削除** (`generate_contour_map()` 約500行削除、requirements.txtから除去)
2. **datetime.now() → JST統一** (全11箇所、モジュール先頭に `JST = timezone(timedelta(hours=9))`)
3. **CORS本番制限** (`origins=[本番URL, localhost:5000, 127.0.0.1:5000]`)
4. **APIレート制限追加** (flask-limiter: /api/forecast 30/min, /api/analysis/field 20/min)
5. **CSV Injection対策** (`_sanitize_csv_field()` 追加)
6. **非推奨API → HTTP 410** (`/api/analysis/contours` matplotlibブランチ)
7. **manifest.json修正** (存在しないPNG削除、SVGに統一)
8. **LINE署名警告 → ERROR昇格**
9. **canvasアクセシビリティ** (aria-label追加)
10. **7つのヘルパー関数復元** (rebaseで消失: `_field_target_date`など)
11. **get_analysis_field() dispatch修復** (cache_key, target_date, if/elif全体)
12. **CI設定修正** (flake8 --extend-exclude に .venv追加)

**デプロイ**: v2.6.2（コミット `c56eb93`）→ Render本番に自動デプロイ済み  
**確認**: `curl https://rishiri-kelp-forecast-system.onrender.com/health?v=262` → `{"version":"2.6.2"}` ✅  
**/quick-review**: CRITICAL=0件 → **Go ✅**

**残り課題（v2.7.0バックログ）**:
- LINE `/api/line/status` 認証追加
- flask-limiter → Redis移行
- CORSステージングURL追加（必要になった時点で）
- `_FIELD_CACHE_TTL` → Redis移行

**次回やること**: 5/31リリースに向けて残MAJOR対応 or 漁師さんへの共有準備

---

### 2026-05-25（AI社員チーム整備）
**実施内容**: Coworkでリリース前チェック体制を一式構築  
**作成したもの**:
- `ai_review_agents/` 配下に専門AI社員14名分のMDファイル
  - タブ系5名（地図・エマグラム・島内分布・長期予報・ダッシュボード）
  - 機能系5名（通知・LINEテキスト・チャットボット・アルゴリズム・データ同期）
  - インフラ系3名（APIバックエンド・PWA・性能セキュリティ）
  - 統括1名（リリース判定・Claude Codeプロンプト生成）
- `AGENT_orchestrator.md`（Claude Code専用・grep駆動型）
- `.claude/commands/full-review.md`（`/full-review` スラッシュコマンド）
- `.claude/commands/quick-review.md`（`/quick-review` スラッシュコマンド）
- `AGENT_gmail_router.md`（GitHub通知→担当社員振り分け）
- Gmail毎朝9時自動チェックのスケジュールタスク（Cowork）
- `AI_MEMORY.md`（本ファイル）
- `RELEASE_GUIDE_FOR_FISHERMEN.md`（漁師さん向け試供品案内）
- `CLAUDE.md` 冒頭にAI_MEMORY.md参照を追記

**主な発見**: コードレビューは未実施。設計・ドキュメント整備のみ。  
**決定事項**:
- スキルMD・チケットMDは今週不要（GitHub Issuesで代替）
- Gmailルーターは Claude Code では動かない（Cowork専用）
- `/full-review` は Claude Code で、Gmailチェックは Cowork で行う役割分担を確立

**次回やること**: Claude Codeで `/full-review` を実行してCRITICAL問題を洗い出す  

---

## 📝 追記ルール

---

### 2026-10-01（💰 社員19 最終報告: Open-Meteo API Standard 9月トライアル → 🟡条件付き推奨）

**ユーザー依頼**: 「9月が終わったので課金の効果を判定してください」。`AGENT_open_meteo_roi.md`に
定義された最終報告（当初予定9/28-29、実施は10/1）を実施。

**計測結果**（詳細・数値根拠は公開レポート参照）:
- 429/サーキットオープン（メイン予報・LINE経路）: 9月中**0件**。サーキットブレーカー作動も**0件**、
  fallback_to_simpleも**0件**——いずれもOpen-Meteo固有シグナルとして「狙い通り」
- 429（archive-api経由）: **4件**（2026-09-29に集中）。Standardプラン対象外のため想定内、評価対象外
- `precip_forecast_accuracy`: 73.4%（8月相当）→ **69.9%（▲3.5pt）**。429起因のfallbackがゼロだった
  以上、この悪化をOpen-Meteo有料化に結びつける根拠はない
- `judgment_accuracy_overall`: **比較不可**——9月中、`has_drying_record=true`の新規記録提出が
  **0件**（`/api/validation/accuracy/sheets?days=25&has_record=true`で確認、7月の77行から不変）。
  Open-Meteoとは無関係だが、シーズン終盤の利用状況として別途注目に値する
- Open-Meteo起因の障害メール: 8月0件・9月0件（両月とも実際の障害は全てRender起因で、原因が
  異なる2種類——8月は無料枠のヘルスチェックタイムアウト14件、9月は本セッションで対応中の
  feedback_log.csv肥大化によるメモリ超過7件（2026-09-06・09-24〜09-30）——いずれもOpen-Meteoの
  評価には算入していない

**推奨度**: 🟡 条件付き推奨（🟢でも🔴でもない）。
**理由**: Open-Meteo固有の信頼性シグナルはクリーンだったが、9月は昆布漁期の終盤でリクエスト量が
年間最少の月であり、無料枠のレート制限に本来いちばん引っかかりやすい6〜8月の繁忙期を検証でき
ていない。「払ったから問題が起きなかった」のか「この時期は払わなくても平気だった」のかを
切り分けられないデータ不足の状態で🟢推奨は時期尚早と判断した。

**提案**: 2027年は実際の繁忙期（6〜8月）に入ってから同条件で再トライアルし、まず無料枠のまま
429/サーキットブレーカーの発生有無を観測する。契約・解約自体は数分で完了することを今回確認済み
のため、繁忙期に問題が出た時点で即座に有料化すればよい。

**本日2026-10-01、Open-Meteoトライアルは自動解約予定日**（9月契約時に設定済み）。本報告の
推奨はこの解約を止めない前提。実際に解約されたかはユーザー自身がOpen-Meteoダッシュボード/
請求メールで確認する必要がある（課金操作はAI社員の範囲外）。

**成果物**: ROI判定レポート（Artifact）を作成・公開: https://claude.ai/artifact/Jnb3PmbZ38jspieyM81GCY

---

### 2026-09-27（🔴 CRITICAL続報: 前日の修正では別経路のOOMが再発。`_load_feedback_sheet_rows()`を修正済み・他5箇所は未対応で残存）

**発見の経緯**: 前日（2026-09-26）に`_auto_compare_precip_forecast()`のOOMを修正・
デプロイしたが、翌日03:35 JSTに再びRenderから「exceeded its memory limit」メールが
届いた。ユーザーから「今日も来た」と至急報告。

**調査結果**: `render logs`で確認すると、**前日修正した箇所（03:01 JST、line 7745）は
今回クラッシュせず正常終了していた**——前日の修正は有効に機能している。だが34分後の
03:35 JSTに、n8n連携（`/api/observations/amedas/sheets`と推定される前後のリクエスト群）
の処理中、`_load_feedback_sheet_rows()`（Google Sheets同期用にfeedback_log.csvを
フラット化する関数、`start.py:3439`）内の`pd.read_csv(FEEDBACK_FILE)`直後にワーカーが
OOM再起動した。本番の`/api/integrity_check`で確認したところ`feedback_log.csv`は
既に**13,647,449文字（13.6MB）**まで増加していた（2026-09-01時点8.8MB、2026-09-10の
アーカイブ機能は365日超のデータしか削らないためシーズン中の増加には無力）。

**根本原因**: `_load_feedback_sheet_rows()`は`days_back`（既定90日、上限365日）分の
行しか使わないにもかかわらず、**ファイル全体を読み込んでから**絞り込む実装だった。
n8nが夜間バッチで複数のSheets同期エンドポイントを連続で叩く際、他のバックグラウンド
スレッドと重なって単一ワーカープロセスのメモリを圧迫したとみられる。

**修正内容**（`start.py`、`_load_feedback_sheet_rows()`）:
- `pd.read_csv(..., chunksize=20000)`で分割読み込みし、各チャンクの時点で
  `days_back`（および`spot_name`指定時はそれも）に該当する行だけを残してから結合する
  よう変更。ピークメモリを「全行数」ではなく「チャンクサイズ＋該当行数」に削減
- 出力結果・フィルタ条件・並び順は完全に維持（挙動は変えていない）

**テスト**: `tests/test_accuracy_sheets_api.py`に1件追加（25,000行＝チャンク境界を
跨ぐ量のCSVを用意し、境界の前後どちらにある該当行も正しく拾えることを検証）。
既存461件中、日付ドリフト起因の既知11件を除き全パス。`check_consistency.py`全通過。

**未対応・重要な残存リスク**: `feedback_log.csv`を`pd.read_csv(FEEDBACK_FILE)`で
全件読み込んでいる箇所は他に**6箇所**残っている（`start.py`内、行番号は目安）：
- `_archive_and_prune_old_feedback_rows()`（3338、毎日05:00 JST）——全件走査が本質的に
  必要な処理のため、chunked化しても効果は限定的
- `_record_forecast_feedback()`（3874、**/recordへのPOSTのたびに同期実行**）——
  読み込んだ内容を書き戻す必要があるためchunked絞り込みが使えず、今回と同じ設計の
  修正が効かない。**ユーザー向け機能（漁業者の記録提出）に直結するため6箇所の中で
  最も懸念度が高い**が、今回は安全な修正手段が無いため未着手
- `get_forecast_accuracy()`内2箇所（7199, 7237）——管理者/ダッシュボード向けの
  オンデマンド呼び出しとみられ、相対的にリスク低
- `_check_records_have_feedback()`（9659）・`_daily_data_integrity_check()`（9718）
  ——毎日05:00 JSTの同一バッチ内、前日修正した処理とは別時間帯

これらは`feedback_log.csv`が単一の巨大CSV文字列としてRedis/ディスクに保存される
設計そのものに起因する（2026-09-10の記載と同根）。ファイルが今後も増え続ける限り
同種の事故が別経路で再発する可能性が高く、恒久対応としては行単位のRedisキー化や
DB移行等、より大きな設計変更が必要になる見込み。次にOOMメールが来た場合は、
まず上記6箇所のうちどれが該当するかを`render logs`のクラッシュ直前の行番号で
特定してから対処すること。

---

### 2026-09-26（🔴 CRITICAL: `_auto_compare_precip_forecast()`のO(干場数×既存件数)アップサートがRenderメモリ上限をOOM・修正済み）

**発見の経緯**: ユーザーから「Renderで上限に達したというメールが来た、至急確認して」と報告。
Gmail検索で `no-reply@render.com` から「exceeded its memory limit」（自動再起動）を
**2026-09-06・09-24・09-25** の3回確認。直近2回は連日発生と悪化傾向。

**根本原因**: `render logs`で09-25 03:01 JST頃のログを確認したところ、
`start.py:7745`（`_auto_compare_precip_forecast()`内の`fb_df = pd.read_csv(FEEDBACK_FILE)`）
の直後（1分強）にgunicornワーカーが再起動していた。同関数は毎晩、その日の予報履歴
（最大334干場）を1件ずつループしながら、**干場ごとに`feedback_log.csv`全体を
3列（date/spot_name/days_ahead）のブール比較でスキャンして一致行を探す**設計だった
——O(干場数×feedback_log.csvの全行数)。シーズン終盤で`feedback_log.csv`の行数が
数十万件規模まで積み上がっており、334干場分×数十万行のブール配列を毎晩生成する
コストが、Render Starterプラン（512MBメモリ上限）を超えるようになっていた。
ログに出ていた`DtypeWarning: Columns (15,16,17,21,22) have mixed types`も、
一部列がobject dtypeになっていたことでブール比較がさらに重くなっていた一因。
2026-09-10に追加した`feedback_log.csv`アーカイブ機能は365日超のデータしか削らないため、
シーズン中（365日未満）のこの行数膨張には無力だった——似た問題だが原因も対象も別。

**修正内容**（`start.py`、`_auto_compare_precip_forecast()`）:
- 関数の先頭で`fb_df`から`(date, spot_name, days_ahead) → 行indexのリスト`の辞書を
  **1回だけ**構築（O(既存件数)）。干場ごとのループでは`fb_df`全体のスキャンをやめ、
  この辞書を`dict.get()`でO(1)引きするだけに変更——全体でO(既存件数+干場数)に改善
- 一致した行が複数あった場合（本来あってはならないが、旧`.loc[mask, col]=value`の
  ブロードキャスト挙動を保つため）、辞書の値をindexのリストにして全件更新する設計に
  している
- 挙動は完全に維持（アップサートのセマンティクスは変えていない）

**テスト**: `tests/test_precip_verification_nowcast.py`に2件追加
（再実行時に既存行が更新されて重複行が増えないこと、大量の無関係な既存行の中から
正しい行だけを見つけて更新すること）。既存460件中、日付ドリフト起因の既知11件を除き
全パス。`check_consistency.py`全通過。

**未対応・今後のリスク**: 今回の修正はこのループ自体をO(N)に改善したが、
`fb_df = pd.read_csv(FEEDBACK_FILE)`で毎晩ファイル全体をメモリに読み込む設計自体は
変えていない。シーズンがさらに長期化・干場数が増えるなどして`feedback_log.csv`が
今回よりさらに大きくなった場合、読み込みだけでもメモリを圧迫する可能性は残る。
恒久対応が必要になった場合は、Redis上のCSV全体読み込みをやめてスキーマ化された
保存方式（行単位のRedisキー等）に移行する等、より大きな設計変更が候補になる。

---

### 2026-09-10（🔴 CRITICAL: feedback_log.csv のRedis永続化が9/1から9日間サイレント失敗・修正済み）

**発見の経緯**: ユーザーから「Upstashがいっぱいになったというメールが来た」と報告を受け調査。
Gmail検索で `support@upstash.com` から **2026-09-01・09-03・09-06・09-09** の4回、
「Your Max Request Size Limit is Reached」（データベース"rishiri-line"、無料プランの
リクエストサイズ上限10MBに到達）を確認。

**根本原因**: `_feedback_log_redis_save()` が `feedback_log.csv` 全体を無圧縮の生CSV
文字列としてRedis SETコマンド1回で送信する設計だった。本番の`/api/integrity_check`を
叩いて確認したところ、`feedback_log_csv.size_chars` が **8,829,889（2026-09-01のベース
ライン記録と完全一致）のまま9日間まったく変化していなかった** ——つまり9/1以降に発生した
Redis SET失敗（10MB上限超過によるもの）が一度も回復しておらず、Redis側は9/1時点の
スナップショットのまま凍結されていたことが判明。

**実害（重大）**: `_feedback_log_redis_restore()` はローカルファイルが存在しない場合
（＝Renderの再デプロイ直後）にRedisから復元する設計のため、9/1以降のRenderへの
再デプロイのたびに、その日ローカルに蓄積されていた最新の精度統計（judgment_correct等）
が凍結された9/1のスナップショットで上書きされ、消失していた。これは過去に発覚した
「LINE記録が精度改善に使われない」系の重大不具合（2026-08）と**同一の症状パターン**
（このセッション冒頭でユーザーが再発防止策の有無を尋ねていた、まさにその種類の不具合）。
既存の安全策 `_check_records_have_feedback()`（2026-09-01新設）はローカルファイルの
整合性のみ検証しており、Redis保存が実際に成功しているかまでは検知できていなかった
——今回の根本原因はこの安全策の対象外だった。

**修正内容**（`start.py`）:
- `_redis_blob_encode()`/`_redis_blob_decode()` を新設（gzip+base64）。CSVはテキストの
  反復性が高く大幅に圧縮できるため、これだけで当面の再発を防げる想定
  （`tests/test_records_persistence.py`で886,000文字超のCSVが1MB未満に圧縮されることを確認）
- `_feedback_log_redis_save/_restore`・`_records_redis_save/_restore`（records.csvは
  現状小さいが将来の同種再発を予防するため先行対応）を圧縮方式に変更
- 2026-09-10より前の無圧縮データとの後方互換のため、`_redis_blob_decode()`は
  gzip+base64として解釈できない場合は入力をそのまま返す（旧データも正しく復元できる）
- `_check_redis_persistence()`の`feedback_log_csv.size_chars`は解凍後の文字数を測るよう
  修正（圧縮後サイズを出すと、今後のROI比較で誤って「データが減った」ように見えるため）

**テスト**: `tests/test_feedback_log_redis_persistence.py`（新規5件）、
`tests/test_records_persistence.py`（新規3件追加）、既存442件（線引き済みの日付ドリフト
起因10件を除く）全パス。`check_consistency.py`全通過。

**未対応・今後のリスク**: gzip圧縮は延命措置であり、feedback_log.csvは今後も無期限に
増え続ける設計のため、いずれ圧縮後サイズでも10MB上限に近づく可能性がある。現状は
「1レコードあたりのサイズ×蓄積期間」から見て数年単位の余裕があると推定しているが、
正確な監視はしていない。恒久対応としては①古い行を別キーにアーカイブしてRedisキー
自体を小さく保つ、②Upstashの有料プランへの切替、のいずれかが候補。加えて、
`_feedback_log_redis_save()`のRedis書き込み失敗は現状 `app.logger.warning()`止まりで
日次整合性チェックのCRITICALアラートには昇格していない——次回同種の不具合（圧縮後も
上限に達した場合等）を9日間気づかないまま放置しないよう、失敗が続いた場合に
`_daily_data_integrity_check()`側で検知する仕組みの追加を検討する余地がある（未実装）。

**追記（同日）: 恒久対応①「古い行のアーカイブ」を実装**——ユーザーから「使用済みで
今後必要にならないデータを定期的に削除するタスクを作れるか」と依頼を受け、上記の
恒久対応候補①を実装した。`/api/validation/accuracy`系エンドポイントは
`days_back = min(max(int(request.args.get('days', 90)), 1), 365)` と3箇所とも
**max 365日にクランプ**されており、365日より古い行は現行のどのAPIからも二度と
参照されないことを確認済み。`_archive_and_prune_old_feedback_rows()`
（`start.py`）を新設し、365日超の行を `feedback_log:archive:csv`（10年TTL＝実質恒久、
圧縮方式は本体と同じ）へ追記マージ（date+spot_name+days_ahead でdedupe）してから
本体`feedback_log.csv`を削る。アーカイブ書き込みが失敗した場合は削除自体を見送り、
データ消失より現状維持を優先する設計。日付が壊れている(NaT)行は誤って消さないよう
保持側に残す。ユーザーの希望により**新規スレッドは立てず**、既存の05:00 JST
`_scheduled_integrity_check()`（`_daily_data_integrity_check()`の直前）に相乗りして
毎日実行される。テスト: `tests/test_feedback_log_redis_persistence.py`に6件追加
（archive無し/既存archiveとのマージ/NaT行保護/archive書き込み失敗時の削除見送り 等）、
既存448件（日付ドリフト起因10件を除く）全パス。**注意**: これはあくまで延命策——
アーカイブキー自体も理論上はいつか無期限に増え続けるが、圧縮後サイズと年間データ量の
概算からみて向こう数年〜十年単位の余裕はあると判断し、今回はそれ以上の設計（例:
アーカイブの多段化）は行っていない。

---

### 2026-09-01（Render Starter + Open-Meteo API Standard 有料化、社員19新設・ベースライン記録）

**背景**: 来年（2027年）の昆布本格運用シーズンに向けて、9月の1ヶ月間だけOpen-Meteo
「API Standard」（€29/月、実測約¥5,500）を試験契約した（10/1に自動解約設定済み）。
これが来年再契約する価値があるかを、実データで判断する。

**実施内容**:
1. Renderを無料枠→Starter（$7/月）へアップグレード（無料枠のスリープ・750時間枠問題を解消）
2. Open-Meteoの全19呼び出し箇所を`OPEN_METEO_API_KEY`環境変数の有無で有料/無料
   エンドポイントを切り替えられるよう改修（`om_host()`/`om_apikey_suffix()`,
   `open_meteo_guard.py`）。ただし`archive-api`（Historical Weather API、AMEDAS実測
   収集に使用）はStandardプラン対象外と判明したため、恒久的に無料エンドポイント固定
3. `ai_review_agents/AGENT_open_meteo_roi.md` を新設（社員19、詳細は同ファイル参照）。
   RenderとOpen-Meteoが同日に有料化されたため、改善要因の切り分けにはOpen-Meteo
   固有シグナル（429/サーキットブレーカー）だけを見る必要がある点に注意

**契約前（無料枠時代）のベースライン**（2026-09-01時点で記録、今後の比較用）:
- `judgment_accuracy_overall`（has_record=true, 365日, 主にH_2480_2198等13件・77行、
  すべて2026年7月・無料枠時代のデータ）: 正答率 **55.8%**
- `precip_forecast_accuracy`（過去30日、334干場自動巡回）: **73.4%**
- 「Server failure detected」メール（Render起因、`HTTP health check failed`）: 8月中
  **14件**（8/1, 8/3, 8/4, 8/7, 8/8×3, 8/10, 8/11, 8/13, 8/20, 8/24, 8/26, 8/27）。
  ただし全件Render無料枠のヘルスチェックタイムアウトが原因で、Open-Meteo 429固有の
  障害メールは確認できていない（Open-Meteo 429はサーキットブレーカーで静かに処理され、
  ユーザー向けアラートを発生させない設計のため）
- **既知の限界**: Renderログの保持期間が過去に遡れず、8月中のOpen-Meteo 429発生回数
  そのものを正確にカウントすることはできなかった。9月以降は同じ方法（
  `render logs ... | grep -iE "429|circuit|OpenMeteoRateLimitError"`）で新規発生分を
  追跡できるので、そちらを本比較の主データとする

**次回やること**: 9月28〜29日頃、`AGENT_open_meteo_roi.md`の採点基準に沿って最終報告を
作成し、2027年フルシーズンでの再契約可否をユーザーに提案する。中間チェックはユーザーが
いつでも「社員19に採点報告を求める」形で依頼可能。

---

### 2026-07-26（Open-Meteo 429 P0ガード本番デプロイ済み・観測待ち）
**実施内容**: Open-Meteo 429再発時に同一実行・他対象経路から叩き続ける問題を止めるP0最小修正を4コミットで実装し、Render本番へデプロイ。

**対象経路**:
- LINE通知
- `/api/forecast`
- `/api/analysis/field`
- 16:20 JSTの予報履歴保存

**本番反映**:
- pushed commit: `392e86227b56ee4083be15967bd6fd568287ca05`
- Render deploy: `dep-d9ijac7lk1mc739jb0c0`
- status: `live`
- `OPEN_METEO_CIRCUIT_BREAKER_ENABLED=true` をRender本番サービスへ明示設定済み
- `FOEHN_DIAGNOSTICS_ENABLED=false` 維持

**確認**:
- `/health` を1回のみ確認し、HTTP 200 / `{"status":"healthy","version":"2.6.15"}` を確認
- 起動直後ログで import error / 起動例外 / Redis接続例外なし
- `/api/forecast`、`/api/analysis/field`、LINE通知、Open-Meteo直接疎通は手動実行していない
- デプロイ直後ログでは429/circuitログなし。通常アクセスまたは定期処理で429が発生した場合、`om:circuit:v1` が開き後続Open-Meteoアクセスが止まるか既存ログで観測する

**ロールバック条件**:
起動障害、正常応答の誤遮断、Redis処理による500、サーキット期限後も閉じない問題が確認された場合のみ、`OPEN_METEO_CIRCUIT_BREAKER_ENABLED=false` に変更する。

---

### 2026-12-23（PR #43 残ブロッカー2件の修正）

- D1フォールバック記録（`hoshiba_records:d1_fallback_overlay`）はRenderから見えない。
  Pages側の取得・一覧・削除・訂正と`scripts/merge_records_overlay.mjs`で扱う。
  **`hoshiba_records:csv`へPagesから直接書き戻してはいけない**（Renderの全件上書きで消える）。
  統合は必ずRenderの`/record`経由
- `/add`・`/delete`は受付から20秒を過ぎるとD1へ書き込まない（`D1_WRITE_DEADLINE_MS`）。
  切り戻し手順の待ち時間120秒はこの値が根拠なので、変更時は手順書も直す
- テストの教訓: `test_9`は対象の処理に到達しないまま成功していた。モックが実際に
  呼ばれたこと・応答ステータスもassertする
- 記録の保存は必ず「削除済みの印（`spots:d1_deleted`）がなければ保存」をLuaで
  一度に行う（Render・LINEは`start._records_redis_save_csv()`、Pagesは
  `upsertRecordAndPersist()`）。**`hoshiba_records:csv`への単純なSETを新設しないこと**。
  期限つきロックだけでは、地点のない記録を防げない
- D1で分岐するPagesのルートを足すときは、最初に`spotsD1Misconfigured(env)`を見て
  `d1BindingMissingResponse()`を返し、`scripts/test_d1_binding_misconfigured.mjs`に加える

### 2026-12-23（LINE記録で全記録が消える不具合の修正）

- 2026-09-10の圧縮保存（`702e07e`）はstart.py側だけに入り、LINE側は圧縮文字列を
  そのままCSVへ書いていた。起動後最初のLINE記録で既存の全記録が1件に置き換わる
- 復元処理は`start._records_redis_restore()`の1か所だけにした。**記録の保存形式や
  「復元済み」の状態をLINE側に再実装しないこと**
- `_obs_redis_get()`の`None`は「データなし」と「通信失敗」を区別しない。`None`を見て
  ローカルの内容をRedisへ書き戻す処理は、必ず不在を確認してから行う
- 未対応: feedback_logの復元にも同じ区別がない。本番の被害有無は未確認

### 2026-12-23 デプロイ切り替え中の記録消失を修正

- 新旧2つのRenderプロセスが並行して動く間、保存（CSV全体の上書き）がもう一方の保存した記録を消していた。
- 読み込み・保存の前に`_records_redis_refresh()`でRedisの最新を取り込む。読めなければRedisを上書きせず`redis_persisted: false`を返す。
- 記録の保存は必ず`_records_redis_save_csv()`を通す（`_records_stale`の確認と`_records_synced_csv`の更新をここで行う）。
- 残る隙間: 両プロセスが同時（読み取りから保存までの一瞬）に保存した場合は防げない。

### 2026-12-24 Sheets同期を分割取得に変更

- 同期（12/18 JSTからOOM対策で停止中）は90日分を1回で要求していた。`/sheets/summary`も応答は
  小さいが、サーバー内部で同じ90日分を展開する。**同期からこの2つを90日分で呼ばないこと**
- `raw_feedback`は`start`/`end`で7日ずつ取得し、集計4タブは同期スクリプト側で計算する。
  `_build_accuracy_summary_tables()`の集計を変えるときは`rishiri_sheets_sync.py`の`summarize()`も
  変える（一致は`tests/test_sheets_sync_chunked.py`で確認）
- 再開（ワークフローとcron-job.orgの2ジョブ）は、この変更が本番に反映された後に人間が行う
- 未対応: 停止中の`forecast_snapshot`等は再開しても埋まらない（同期は1日分のみ、元データは90日で消える）

### 2026-12-24 照合がOOM・アメダス失敗で抜ける不具合の修正

- **症状**: feedback_log に 12/4・5・12・15・17 分がない（予報とナウキャストは残っている）。15・17日分は 3:01 の照合中のOOM（Renderのイベントで確認）。4・5・12日分はアメダス実測が欠けており、取得失敗で照合ごと飛ばしたとみられる。
- **原因**: 照合・記録の反映・05:00の検査が feedback_log.csv 全行（推定約17万行、1日約2,300行増）をDataFrameに読み込んでいた。
- **修正**: `_read_feedback_rows()` / `_replace_feedback_rows()` で対象日の行だけをメモリに載せ、ほかの行は1行ずつ書き写す。**feedback_log.csv を書き換える処理は必ずこの2つを `_feedback_lock` の中で使い、`pd.read_csv(FEEDBACK_FILE)` で全行を読まないこと。**
- アメダスが2回とも失敗した日は、ナウキャストで照合する。ナウキャストも最寄り局もない干場は、もう一方の局では判定しない。
- 実測（17万行 / 39万行、合成データ）: 照合の増分 +151MB → +9MB / +344MB → +11MB。
- **未対応**: 抜けた日の自動補完と5日分の補填（元データの期限は最短で2027年3月上旬）、`/api/validation/accuracy` の全行読み込み。

### 2026-12-24 同時保存による記録消失と、精度検証への反映漏れの修正（T-022）

- **記録の消失**: 2つのプロセスが同じ内容を読んでから続けて保存すると、両方が成功を返して1件が消えた。保存は「読み込んだときのRedisの値のまま」のときだけ成功するようにし（`_SAVE_RECORDS_LUA`）、競合したら読み直してこちらの変更だけを重ねる（`_records_redis_save_csv_locked()`）。**`hoshiba_records:csv` へ比較なしのSETをしないこと。**
- 保存を確認できない記録に成功を返さない（Webは503、LINEは「確定」の再送を案内）。
- この修正より前の版は比較なしで上書きするため、**旧版と並行して動く間（初回デプロイ・ロールバック中）は防げない**。記録入力のない時間に行い、前後で件数を照合する。
- 同じ干場・同じ日の記録が競合したら、先に保存された変更（削除を含む）を残し、後の操作には409を返す。**記録時刻で優劣を決めないこと**（同じ秒の別内容や削除済みの記録の復活を見落とす。PR #53の独立レビューで再現）。
- 応答を失った保存が届いていたかは、記録の内容では判断できない（届いた後に別プロセスが消すと、届かなかったときと同じ内容に戻る）。保存と同時に受領証 `hoshiba_records:saved:*` を残して確かめる。
- **`_redis_blob_encode()` は同じCSVでも毎回違う値を返す必要がある**。追加と削除で内容が元に戻ると、値の比較では間の変更に気づけず、遅れて届いた保存が削除済みの記録を復活させた。gzipを固定値（mtimeのみ等）に戻さないこと。
- 記録CSVはBOMなしに揃えて扱う（読むときは `utf-8-sig`）。残すと最初の列名が `date` にならず、日付の空いた行が増える。
- 記録の比較で文字の列を数値に変換しないこと（`1234567` と `1234568` が同じになった）。`_read_records_file()` は `did_dry` と `correction_count` 以外を文字のまま読む。
- 「ローカルのCSVにある」は「保存済み」ではない。feedback_log は `feedback_log.csv.unsaved` がある間、Redisへ未保存。
- 精度検証に入れるのはRedisに保存できた記録だけ。
- **反映漏れ**: LINEで前日より前の日付を記録すると精度検証に入らなかった。Web・LINEとも `_reflect_saved_records()` を通す。
- 12/24の `records_missing_feedback=11` は、当時の予報が残っていない2026年6月分の記録（照合不能）。検査は件数を変えず、`missing_by_reason` で「反映できる」「予報なし」「確認不能」を分ける。**件数を減らすために判定条件を緩めないこと。**
- 再現テスト: `tests/test_records_concurrent_processes.py`（実redis-serverと別プロセス。redis-serverがなければskip）。
- **未対応**: 記録を削除しても feedback_log の反映済みの行は残る。`feedback_log:csv` はプロセス間で比較なしの上書き（記録と予報から再反映できる）。

### 2026-12-27 記録取得（GET /record）がnumpyの型で500になる不具合の修正

- `did_dry`に空欄が1行もないと、pandasが列をbool型で読み、`numpy.bool_`をjsonifyできず500になっていた。整数だけの`correction_reason`でも同じ失敗が起きた。
- `get_record()`の`_val()`でPython標準の型に直す（修正はPR #59でmainに入った。PR #54は再現テストの追加のみ）。**pandasから取り出した値をjsonifyに渡すときは型を直すこと**（空欄が混ざるデータでは再現しない）。
- 再現テスト: `tests/test_get_record_json_types.py`

### 2026-12-28 ナウキャストのタイル取得失敗が「降水なし」と記録される不具合の修正

- **症状**: タイルの取得失敗・解読失敗が 0.0mm/h になり、`nowcast:daily:*` に「観測された降水なし」として残り、夜間の照合が実測として使っていた。
- **修正**: 失敗した干場は `spots` に入れず `missing_spots` に入れる。**欠測を0.0にしないこと**（`float(x or 0.0)` も同じ誤りになる）。全タイルが失敗した回も `spots` を空にして保存する（保存しないと `coverage_pct` が100のまま残る）。欠測を含む結果は5分キャッシュに入れない。
- **トレードオフ**: 1回の欠測でその干場のその日はナウキャスト照合から外れ、最寄りのアメダス（なければ照合なし）になる。雨が見えた日だけ残すと雨の日に偏るため、雨・晴れとも除く。334地点中332地点が同じタイル (913,367) にあるので、このタイルの失敗1回でほぼ全島に及ぶ。頻度は `[nowcast] tile fetch error` / `tile decode error` のログで確認できる。
- 修正前に保存された0.0は、失敗か本当の降水なしか区別できない。
- **未対応**: `targetTimes_N1.json` の取得に失敗した回とプロセス停止中の回は保存されず、`coverage_pct` に表れない。
- **弱い雨の見落とし（別PRで修正）**: 500バイト以下のタイルを一律0.0としていたが、弱い雨のあるタイルも500バイト以下になる（2026-12-28の実タイルでは487バイトに36地点分の0.1-1mm/h）。サイズでの判定をやめ、すべて解読する。**タイルの大きさで降水なしと判断しないこと。** 反映後は降水ありの実測が増えるため、反映日の前後で降水の的中率をそのまま比べないこと。
- 再現テスト: `tests/test_nowcast_missing_tile.py`

### 2026-12-29 オフライン用の事前保存が0件だった不具合の修正

- **原因**: `cache.addAll()` は1件でも失敗すると何も保存しない。リストに存在しないファイルが4件あり、外部サイトのLeafletも `no-cors` で取得していたため必ず失敗し、`.catch()` がエラーを隠していた。普通に一度開いたあとでも、Leafletが保存されず地図は壊れていた。
- **修正**: 1件ずつ、失敗したら2回まで取り直して保存する。必須（地図・`offline.html`・干場一覧・Leaflet）が欠けたらインストールを失敗させ、次に開いたときにやり直す。任意（Chart.js・アイコンなど）は警告だけ。**必須の失敗を `.catch()` で握りつぶさないこと。**
- **内容検査**: HTTP 200のメンテナンス画面を保存すると、正常な地図が上書きされる。保存は必ず `save()`（`FILE_CHECKS` で種類と中身を確認）を通すこと。インストール時も普段の閲覧時も同じ。地図の写しは `/` の1つだけにした。
- **サーバーエラー**: 地図が5xxを返したら保存済みの地図を出す。`offline.html` の復旧確認は、別のファイルではなく地図本体（`/?connection-check=...`。クエリがないとSWが保存済みの写しで答えてしまう）を見る。
- 保存リストのURLは `kelp_drying_map.html` と `?v=` まで一致させる。`check_consistency.py` がRender・Pagesの両方で配信されるかも含めて確認し、読み取れない書き方は失敗にする。
- 航空写真（Googleのタイル）は、規約で保存が制限されているため保存しない。オフラインでは背景が出ないことがある。
- 確認方法: `node scripts/test_offline_precache.mjs`（実ブラウザ。Playwrightがなければskip）。
- 予報はオフラインでは見られない。オフラインで入力した記録の送信は、次の項で対応した。

### 2026-12-29 オフラインで入力した乾燥記録の自動送信

- **原因**: 送信待ちに入れる `addPendingSyncData()` を、どこからも呼んでいなかった。送信側にも、失敗すると間を置かずに送り直し続ける・`redis_persisted: false` でも消す、という不具合があった。
- **送信待ちの形**: `{ id, order, seen, data, refused }`。この形でない項目は送らず、消さない。変更は必ず `_updatePendingItems()`（Web Locksでタブ間も直列化）を通し、消すときは `id` で指定する（「同じ干場・同じ日」で消すと、応答待ちの間に入った新しい入力を消す）。
- **`updateConnectionStatus()` から同期を始めないこと**（無限に送り直す原因だった）。
- **サーバー**: `seen_record`（入力時に見ていた記録）と今の記録が一致するときだけ上書きし、判断できなければ409。最初は入力からの経過秒数で新旧を比べたが、通信が遅れると古い記録が新しく見え、上書きした。**到着時刻から入力時刻を逆算する方式に戻さないこと。**
- **入力の新旧は `order`（タブで共有する番号）で比べる。`Date.now()` で比べないこと**（時計が戻ると、新しい入力を捨てた）。
- **`seen` に入れてよいのは、フォームで表示した記録と、応答の `action` が `added`・`updated` の記録だけ。** `unchanged` は、別の人が同じ内容を保存しただけかもしれない。
- **端末に書けないとき**: 送信の結果を `unstoredResults` に持ち、書けるまでそのタブの送信を止める（書けたか確かめずに続けると、同じ記録と警告を繰り返す）。
- **限界**: 送信はアプリを開いている間だけ。応答が失われたあとで管理者が、入力時になかった記録を消すと、再送で復活する。D1が有効なときに `functions/record.js` がRedisへ直接書く経路（現在OFF）は `seen_record` を見ない。ドメイン切替前の手順は `system_specification.md` の「オフラインでの乾燥記録」。

### 2027-01-01 立体地図（MapLibre 3D地形）の試作

- **標高PNGをMapLibreに直接読ませないこと。** 地理院の無効値 (128,0,0) が約8万mの壁になる。`gsiToTerrarium()` で0mに直している。
- 地理院タイルは、データのない沖合で404を返す（CORSヘッダーつき）。404は正常、通信エラーと5xxだけを失敗に数える。
- MapLibreはv6ではなくv5を使う。v6はES Modules専用でワーカーが別ファイルになり、`<script integrity>` の1ファイルで読めない。
- 平面地図は `visibility: hidden` で隠す。`display: none` にすると大きさが0になり、絞り込みの `fitBounds` が狂う。
- **既存の不具合（未対応）**: 干場を選ぶたびに `selectSpot()` の途中で例外が出る。画面から消えた `contourMapSection` を参照しているため。その後の `loadCalibrationData()` と `showContourMap()` は実行されていない。
- 未確認: iPhone・Androidの実機（動作の軽さ、指での操作）。

### 2027-01-01 作業フォルダの移動と、気象研究週報の自動評価（T-028）

- PCの作業フォルダは、AIチームフォルダ内の `06_開発部/干場アプリ/アプリ本体` の1つだけになった。旧 `rishiri_konbu_weather_tool`・旧 `rishiri-kelp-forecast-system` は再作成しない。
- このフォルダのAI社員12名（統括と予報・気象系11名）は、毎週の局地気象研究の週報も評価する。起動するのはPCの定期実行で、このリポジトリの外にある。**`AGENT_*.md` の名前を変える・消すときは、その社員が候補から外れるため、T-028の取り込みスクリプトの候補一覧（`CANDIDATES`）も直すこと。**
- `AGENT_orchestrator.md` は、`## PHASE 0` より前の部分だけが週報の統括にも使われる。この見出しを変えると、リリース前レビューの手順まで読み込まれる。

---

AI社員がこのファイルを更新するときは：
1. 「現在の既知問題」テーブルに問題を追加する（解決したら「解決済み」に移動）
2. 「レビュー実施履歴」に今日の結果を記録する
3. 「セッションログ」に作業メモを追記する（古いものは残す）
4. 「確定した設計判断」は追加できるが、削除・変更は人間だけが行う
