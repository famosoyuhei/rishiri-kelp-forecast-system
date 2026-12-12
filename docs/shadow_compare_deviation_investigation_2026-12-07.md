# シャドー比較ずれ原因調査（Run #12, 2026-12-07）

**調査のみ。コード変更・PR・ワークフロー実行・Redis書き込みは一切行っていない。**
対象: `famosoyuhei/rishiri-kelp-forecast-system` main @ `a64d558`
対象Run: [Run #12](https://github.com/famosoyuhei/rishiri-kelp-forecast-system/actions/runs/47952842286)（`prefetch`/`compute`/`shadow_compare` 3ジョブ）

## 1. 結論（1〜2行）

0/21完全一致の主因は **バッチ側の標高が全3地点で誤って0mになっている構造的バグ**（`_approximate_elevation_no_network()`）であり、フェーン補正・湿度補正の両方を介してスコアを体系的に過小評価させている。これに **SSTの取得方式差（島中心1点 vs 各地点の実座標）** と **予報取得タイミング差（スナップショットの経過時間）** が重なり、`shadow_compare_forecast.py`側の**完全一致（許容誤差ゼロ）判定**がこれらの小さな差even を「不一致」として全件カウントしている。計算式自体（`_apply_local_risk_adjustments()`等の純粋関数）はバッチ・ライブで完全に同一であり、フォーミュラレベルのバグは確認されなかった。

## 2. 項目別調査結果

### 2.1 時刻ずれ（prefetch_vs_live_time_skew）

**リクエストパラメータの比較（実コード突き合わせ、推測なし）**

| 項目 | バッチ (`open_meteo_prefetch.all_spots_forecast_request()`, L781-836) | ライブ (`start.py` `get_forecast()`, L1306-1323) |
|---|---|---|
| hourly変数リスト | `ENHANCED_HOURLY_VARS` | 同一文字列（インライン構築だが文字単位で一致）|
| daily変数リスト | `ENHANCED_DAILY_VARS`（=`LINE_DAILY_VARS`） | 同一文字列で一致 |
| timezone | `Asia/Tokyo` | `Asia/Tokyo`（一致） |
| forecast_days | `7` | `7`（一致） |
| elevation パラメータ | **なし**（複数地点同時リクエストのため仕様上付けられない） | **あり**（`get_elevation()`の実測値） |
| エンドポイント/APIキー切替 | `om_host('api')` + `om_apikey_suffix()`（`open_meteo_guard.py` L36-69、両者共通のヘルパー） | 同じ `om_host('api')` + `om_apikey_suffix()` を使用（`start.py` L31-32でimport、L858/1315/1892等で呼び出し） |

→ **変数・timezone・forecast_days・有料/無料ティア切替は完全に同一**（`start.py`と`open_meteo_prefetch.py`がともに`open_meteo_guard.om_host`/`om_apikey_suffix`を共有しているため、`OPEN_METEO_API_KEY`環境変数の有無によるティア差は発生しない）。唯一のパラメータ差は`elevation`であり、これは§2.2の標高問題と同一の論点（別の差ではない）。

**summit経路も同様に確認**（`_get_summit_hourly_temps()` start.py L5249-5303 vs `summit_forecast_request()` open_meteo_prefetch.py L386-412）: `SUMMIT_LAT`/`SUMMIT_LON`は`start.py`が`open_meteo_prefetch.py`から**直接import**（L37-38）しており同一オブジェクト。hourly変数（`temperature_2m`）・timezone・forecast_days も一致。差は緯度経度の文字列表現精度のみ（`"45.1786"` vs `"45.17860"`、数値としては同一）。

**`_enhanced_prefetch_enabled()`の真偽値**: 3地点（H_1631_1434, A_1783_1383, A_2417_1867）はいずれも`LINE_WEB_FORECAST_CANARY_SPOT_IDS`の静的許可リストに含まれず、かつLINE通知登録もないため`False`（`start.py` L1156-1182）。これはRun #12の`possible_causes`が全21行に`elevation_source_difference`を付けている事実（§2.2参照）と整合する。

**9分のギャップがデータを変える可能性**: CLAUDE.mdの「Open-Meteo API 仕様」節に「更新頻度: 1時間間隔（一部6時間データから補間）」と明記されている（CLAUDE.md、「気象データソース技術仕様」セクション）。9分はこの更新間隔より短いが、**スナップショット取得（00:18:37Z）とライブ取得（約00:27、shadow_compare実行時刻）がちょうど1時間境界を跨いだ可能性は否定できない**（Open-Meteo側の実際のモデル更新時刻は非公開のため）。この一点は**未確認**。

**取得時刻の実ログ確認**: `all_spots_forecast_age_minutes: 4`, `all_spots_forecast_fetched_at: "2026-12-08T00:18:37Z"`（Run #12 compute job実ログより直接取得、`gh api .../jobs/147096449347/logs`）。

### 2.2 標高の違い（elevation_source_difference）

**実測値（直接計算・直接API、推測なし）**

| 地点 | バッチ `_approximate_elevation_no_network()` 実測 | 参考値1: CLAUDE.md記載値 | 参考値2: `rishiri_terrain.db`最近傍点 |
|---|---|---|---|
| H_1631_1434 (45.1631035, 141.1434784) | **0.0 m**（直接計算で確認） | 記載なし | 56.6 m |
| A_1783_1383 (45.1783, 141.1383) | **0.0 m** | **14 m**（CLAUDE.md「3つの特別地点」節） | 47.3 m |
| A_2417_1867 (45.2417, 141.1867) | **0.0 m** | **39 m**（同上） | 62.3 m |

`_approximate_elevation_no_network()`（start.py L1867-1877）は `max(0, 200 - distance_from_mountain_center*10000)` という式で、利尻山中心(45.1821, 141.2421)から各スポットまでの距離が約0.02°以上あると即座に0mを返す。3地点とも山から離れた沿岸部のため、計算上必然的に0mになる。

**ライブ側**: 3地点はすべて非canary（§2.1）のため`get_elevation(lat, lon, source='forecast')`（start.py L1880-1913）が呼ばれ、Open-Meteo Elevation API（Copernicus GLO-90 DEM）の実測値を返す設計。**本セッションからのOpen-Meteo Elevation APIへの直接呼び出しは無料ティアの日次クォータ上限に達しており（`"Daily API request limit exceeded"`）、3地点の「ライブが今実際に返す正確な値」は未確認**。上表の14m/39m/56-62mはいずれも代替・参考ソースであり、`get_elevation()`の実測値そのものではない。ただし2系統の独立した参考値がいずれも「0mではなく数十m」で一致しており、方向性としては強く裏付けられる。

**フェーン補正式での影響（`_compute_foehn_intensity_hours()`, start.py L5204-5246）**

```
theta_spot   = spot_temp_0600 + 0.0098 * spot_elevation
theta_summit = summit_temp_0600 + 0.0098 * 1721.0
signal = theta_spot - theta_summit
ratio  = clip((signal - (-6.65)) / ((-5.266) - (-6.65)), 0, 1)
```

標高14〜62mの差は `0.0098 × (14~62) = 0.137〜0.608℃` のtheta_spot押し上げに相当する。これはsignalの可変域 `(-5.266) - (-6.65) = 1.384℃` の **約10〜44%** を占める —— 無視できない大きさ。

foehn補正は `_apply_local_risk_adjustments()`（start.py L5484-5548）で `foehn_adj = min(15, foehn_hours * 3)` としてスコアに加算される。Run #12の実データでは**全ての`foehn_bonus`ずれ行が `ours_drying_score < theirs_drying_score`（バッチが常にライブより低い）** という一方向の偏りを示している。これは「バッチの標高0mは常に実際の標高以下（過小評価）」という方向と完全に整合し、**標高差がfoehn過小評価の実質的な原因であることを強く支持する**（偶然の一致ではなく、理論式の予測方向と実データの偏りが一致）。

ただし、観測された2件の15.0点（上限キャップ値）のずれについては、**ratio自体が既に1.0近傍で飽和している可能性があり、その場合は標高差だけでなく時刻ずれ由来の風速/気温入力差も境界を押し上げる一因になり得る** —— この2件を標高差だけで完全に説明できるとは言い切れない（飽和前の非飽和ケース: 2.6〜7.6点のずれは標高差の寄与度合いがより明確）。

**第二の標高依存メカニズム（gel本調査で新たに確認）**: `jobs/compute_forecast.py` L315-316 に `if elevation > 10: humidity -= (elevation/100)*1.0` という湿度補正がある。バッチは常に標高≤10（=0）のためこの補正は**発火しない**が、ライブは標高が14〜62mであれば**発火する**（湿度を約0.1〜0.6%押し下げる）。これはfoehnとは独立した、もう一つの小さな湿度差要因。

### 2.3 SSTのずれ（全21行、0.0042〜0.2958℃）

**取得方式の比較（実コード突き合わせ）**

| | バッチ (`marine_forecast_request()`, open_meteo_prefetch.py L417-445 + `jobs/compute_forecast.py` L485) | ライブ (`get_sea_surface_temperature()`, start.py L9464-9493) |
|---|---|---|
| エンドポイント | `om_host('marine-api')/v1/marine`（一致） | 同一 |
| hourly変数 | `sea_surface_temperature`（`MARINE_HOURLY_VARS`）（一致） | 同一文字列 |
| timezone/forecast_days | `Asia/Tokyo` / `7`（一致） | 同一 |
| 日次集約 | `start._reduce_hourly_sst_to_daily()` を**同じ関数**を呼んで使用 | 同じ関数を内部で使用 |
| **緯度経度** | **`ISLAND_CENTER_LAT/LON = (45.1821, 141.2421)`固定（島中心・全334地点共通の1点）** | **各地点自身の実座標**（H/A各地点のcsv座標） |

→ パラメータ・エンドポイント・集約方式はすべて同一。**唯一かつ確実な差は緯度経度そのもの**。島中心(45.1821, 141.2421)と3サンプル地点（最大で緯経度0.06〜0.19°、概算5〜15km相当）は明確に異なる地点であり、これは「取得方式の違い」として確定的に説明できる構造的差異（推測ではない）。

**Marineスナップショットの鮮度**: `jobs/compute_forecast.py` L486-489 は `load_prefetch(marine_req, fresh_max_age_minutes=MARINE_FRESH_MAX_AGE_MINUTES(=20h), stale_max_age_minutes=MARINE_STALE_MAX_AGE_MINUTES(=48h))` でRedisスナップショットを読む。Run #12実ログ（`gh api`で取得）は `"marine_reason": "hit"` であり、これは **age_minutes ≤ 20時間** であったことのみを意味する。**正確な経過時間（分単位）はログに出力されておらず**、Upstash Redisの`fetched_at`タイムスタンプを直接読む以外に確認手段がない。本セッションにはRender側のシェル/exec機能も、Render上のKey Valueインスタンス一覧（`list_key_value`で確認済み: 存在しない）もなく、**この経過時間そのものは未確認**。

**判断**: 空間差（島中心 vs 各地点の実座標、確定）と時刻差（≤20時間という範囲のみ確定、正確な値は未確認）の**両方が実在する**。どちらが主要因かを数値的に切り分ける材料は現時点で不足している。小さなSSTずれ（最大0.2958℃）の規模から見て、どちらか単独でも、両方の複合でも説明可能な大きさであり、**「時刻ずれが主因」「取得方式差が主因」のどちらか一方に断定することはできない**。

### 2.4 パターンの説明

**計算式の同一性（フォーミュラレベルのバグの有無）**: `jobs/compute_forecast.py`の`compute_spot_forecasts()`と`start.py`の`get_forecast()`の呼び出し順を実コードで突き合わせた。

```
elevation → calculate_spot_theta → mountain_azimuth →
[日次ループ] is_forest_area/is_coastal_area → ... →
_compute_foehn_intensity_hours → _apply_leeward_solar_boost →
calculate_enhanced_drying_score → calculate_stage_based_drying_assessment →
calculate_remoistening_risk → assess_cape_risk → _compute_fog_from_hourly_flags →
assess_sst_fog_risk → _apply_local_risk_adjustments → calculate_solunar_score →
_make_wind_warning
```

両ファイルで**呼び出し順序が完全一致**し、かつ`jobs/compute_forecast.py`は`import start`してこれらを`start.X(...)`の形でそのまま呼んでいる（コードの複製ではなく**同一のPython関数オブジェクトを実行**）。したがって**フォーミュラレベルのバグの可能性は排除できる**。ずれの原因は入力値（標高・SST・取得タイミング）に限定される。

**day-0が最大になる理由（推定・未確定）**: 標高差由来のfoehn過小評価は理論上**日によらず一定**のはず（同じ地点・同じ標高ギャップが毎日効く）。day-0で最大のずれが出るという観察は、標高差だけでは説明できず、**day-0（最も近い将来）がOpen-Meteoの短時間予報の更新頻度（CLAUDE.md記載: 1時間間隔）に最も近く、取得タイミング差の影響を最も受けやすい**という仮説が考えられる。これは示唆的だが、実際にどの変数がどれだけ動いたかを生データ突き合わせで確認できていないため、**推定であり断定ではない**（Open-Meteo APIの日次クォータ上限により、本セッションから対照用の新規フェッチができなかったため）。

**H_1631_1434のday 3/4のみ`suitability`が完全不一致になる理由**: `suitability`は`drying_score`を離散バケットに変換する処理（start.py L1623-1634、`jobs/compute_forecast.py`も同一ロジックを使用）で、閾値は`score>=80→excellent / >=60→good / >=40→fair / else poor`という**非連続な階段関数**。他の19行は数値としてのずれ（最大15点）があっても閾値をまたいでいないが、H_1631_1434のday3/4だけが偶然この閾値付近に乗っていた場合、小さな入力差でもカテゴリラベルが変わる。これは機構としては確認できたが、**day3/4の実際のスコアが閾値のどちら側で発生したかの再確認は、本レポートでは数値を再計算していない**（Muse提供の表にある数値をそのまま信頼せず自分で再現するには、同時刻のライブ再フェッチが必要で、Open-Meteoクォータの制約で実施できなかった）。

### 2.5 判定基準の問題

**SSTがスコアに与える影響は連続値ではなく「段差」**: `assess_sst_fog_risk()`（start.py L9496-9506）は `SST<10→very_high / SST<15→high / (temp-SST)>5→medium / else low`。`_apply_local_risk_adjustments()`（L5524-5525付近）は `sst_adj = -5 if sst_fog_risk in ('very_high','high') else 0`。つまり **0.02〜0.3℃のSSTずれそのものがスコアを動かす量は、境界をまたがない限り常に0点**。境界（10℃または15℃）のごく近傍（0.3℃以内）に真値がある場合に限り、**-5点が一瞬で生じるか生じないかの二値的な差**になる。

Run #12の21行では`sst_fog_risk`自体の不一致は報告されていない（`possible_causes`に挙げられたのは`drying_score`/`foehn_bonus`/数値SST差のみ）。これは「このRunでは真のSSTが10℃/15℃境界から十分離れていた」ことを示唆するが、**別の日・別の季節でこの境界に近いSST値が出た場合、同じ0.02〜0.3℃規模のずれが5点のスコア差として現れるリスクは構造的に残っている**。

**`shadow_compare_forecast.py`の完全一致判定の問題点**: `_compare_day()`（L120-136）は `if a != b: ...` という許容誤差ゼロの判定であり、§2.1〜2.4で確認した「期待される入力差（標高・SST取得方式・取得タイミング）」由来の小さなずれと、「本当のバグ」由来のずれを区別できない。`possible_causes`のラベリングも機械的（`not _enhanced_prefetch_enabled(name)`が真であれば無条件に`elevation_source_difference`を付与、等）であり、**`unexplained_deviation_count=0`は「すべてのずれにラベルが付いた」ことを意味するだけで、「すべてのずれが実際に標高/時刻差で説明可能と証明された」ことは意味しない**（この区別は本調査の依頼文自体が明示的に警告していた点であり、Run #12の結果を鵜呑みにせず再検証する必要があった）。

**提案（コード変更はしない、提案のみ）**:
- `drying_score`: ±2点程度の許容誤差（観測された非飽和ケースのfoehnずれ2.6〜7.6点よりは小さいが、丸め誤差や微小な入力ノイズは吸収できる値として提案）。
- `foehn_bonus` / `sea_surface_temperature` 等の数値フィールド: それぞれの観測ずれ上限（SSTなら0.30℃程度）より少し広い許容誤差（例: SST ±0.5℃）を設定し、「既知の入力差の範囲内」と「それを超える異常」を分離する。
- `suitability`等のカテゴリフィールド: 数値的な許容誤差を直接当てはめられないため、**対応する数値（drying_score等）が上記の許容誤差の範囲内であれば、カテゴリの不一致も「許容範囲内の境界ジャンプ」として別扱いする**ロジックを提案（例: `abs(score_diff) <= tolerance` なら`suitability`の不一致も「説明済み」とする）。
- 許容誤差の具体値は、Run #12という**単一データ点**から決めるのではなく、複数日・複数季節のRunを重ねて分布を見た上でキャリブレーションすべき。

## 3. Step 3b（本番切替）へ進むための条件

1. **標高パリティ**: バッチが標高0mで固定される現状のまま本番切替すると、foehn補正・湿度補正が体系的に過小評価されたスコアを配信することになる。実測値に近い標高をバッチにも供給する（ネットワーク呼び出しを許容する設計変更、またはより精度の高いネットワーク不要の近似式）が必要。これは「ずれの主因」であり、放置したままの切替は推奨されない。
2. **SST取得方式の決定**: 島中心1点を使い続けるか、各地点ごとのMarine取得に揃えるかを明示的に決める。どちらを選ぶにせよ、Marineスナップショットの経過時間（分単位）をログに出す（現状`"hit"/"stale_hit"`の二値のみで、実際の鮮度が見えない）ようにすべき。
3. **許容誤差付き比較への変更**: 現状の完全一致判定では「本当のバグ」を発見する能力が低い（既知の入力差に埋もれる）。§2.5の提案に基づくtolerance導入を、本番切替の判断材料として先に実施すべき。
4. **複数Run・複数条件での再検証**: Run #12は「初めて実データで到達した1回」であり、単一データ点。フェーン発生日・SST境界に近い日など、異なる気象条件下での比較結果が同じ傾向（標高過小評価による一方向のスコア過小評価）を示すか確認する必要がある。
5. **day3/4のsuitability不一致の実数値での再確認**: 閾値境界への近接が原因という仮説を、実際のスコア値で裏付ける（本調査では未実施、Open-Meteo APIクォータの制約）。

## 4. 修正提案一覧（提案のみ。コード変更は行っていない）

1. `_approximate_elevation_no_network()`をバッチでも`get_elevation()`の実測値（キャッシュ付き）に置き換える、または近似式自体の精度を上げる。
2. バッチのSST取得を島中心1点から各地点ごとのMarine取得に変更する（もしくは、島中心近似を使う場合はその旨をドキュメント化し、許容誤差に反映する）。
3. Marineスナップショットの`age_minutes`を`compute_forecast.py`のログに追加する（`all_spots_forecast_age_minutes`と同様に）。
4. `shadow_compare_forecast.py`に数値フィールドごとの許容誤差を導入し、カテゴリフィールドの不一致は対応する数値差が許容範囲内かどうかで「説明済み/未説明」を再分類する。
5. `possible_causes`のラベリングを「原因になり得る条件が真」ではなく、「実際にそのラベルの差分が観測されたずれの大きさを説明できるか」を数値的に検証する方向に強化する（現状は機械的な条件一致のみ）。

## 5. 調査中に判断が必要だった点・不確実性

- **Upstash Redisの`fetched_at`の直接確認は本セッションから不可能**だった。Render上にKey Valueインスタンスは存在せず（`list_key_value`で確認）、Render MCPサーバーにシェル/exec系ツールもないため、「サービスに設定済みの環境変数を使ってRenderシェルで読み取る」という依頼内容を実行する手段がなかった。`marine_reason: "hit"`（≤20時間）という範囲のみ実ログで確認できた。
- **Open-Meteo Elevation APIの実測値を3地点について直接取得できなかった**（本セッションの無料ティア日次クォータが枯渇、`"Daily API request limit exceeded"`）。CLAUDE.md記載値（14m/39m）と`rishiri_terrain.db`の最近傍点（47〜62m）という2つの独立した参考値で代替したが、いずれも`get_elevation()`が「今まさに」返す値そのものではない。
- **day-0の最大ずれ・H_1631_1434のday3/4限定の`suitability`不一致**は、どちらも機構としては（時刻差の影響を最も受けやすい/閾値境界近接という）説明を用意できたが、**実際の生データ差分を突き合わせて定量的に裏付けるには至っていない**。これはOpen-Meteoクォータの制約による。
- **標高差の寄与度**は、非飽和ケース（foehnずれ2.6〜7.6点）については理論式と実データの偏りの方向が一致するため強く支持されるが、**15.0点の飽和ケース2件については、標高差単独の説明には留保が必要**（ratioが既に1.0近傍にある場合、時刻ずれ由来の入力差も境界を押している可能性を排除できない）。
- SSTのずれは**空間差（確定）と時刻差（範囲のみ確定）の両方が実在する**ことまでは確認できたが、どちらが主要因かを数値で切り分けることはできなかった。
