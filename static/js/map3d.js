// 立体地図（試作）: MapLibre GL JS で利尻島の地形を表示する。
//
// 利用者が「立体」を選んだときだけ kelp_drying_map.html が読み込む。
// 干場の状態（表示・色・選択）は平面地図の allMarkers が正で、ここでは写すだけ。
// 失敗したら必ず onExit(理由) を呼び、平面地図へ戻す。
window.RishiriMap3D = (() => {
    const LIB = 'https://unpkg.com/maplibre-gl@5.24.2/dist/maplibre-gl';
    const LIB_JS_SRI = 'sha384-X6kbdejl82fAIaiA17OIV7LfhWyT6rQvwuUjE6h1+vcrMM+DMjVkzy6lgHDrNksF';
    const LIB_CSS_SRI = 'sha384-uTttxo/aOKbdE5RlD/SPzSDoDmNvGlUYPjONi2MN/b7c9HPSvW07OIuyP7uL6jxK';

    const GSI = 'https://cyberjapandata.gsi.go.jp/xyz';
    const GSI_LIST = 'https://maps.gsi.go.jp/development/ichiran.html';
    // ズーム9〜13の写真はLandsat画像のため、地理院タイル一覧が指定する出所も書く
    const ATTRIBUTION =
        `<a href="${GSI_LIST}" target="_blank" rel="noopener">地理院タイル</a>` +
        '（全国最新写真、標高タイルを加工して作成）｜' +
        'データソース：Landsat8画像（GSI,TSIC,GEO Grid/AIST）, ' +
        'Landsat8画像（courtesy of the U.S. Geological Survey）, 海底地形（GEBCO）';

    // 1.0倍では山頂が島の輪郭に埋もれ、1.5倍では山が北側の干場を隠しすぎる
    const EXAGGERATION = 1.3;
    // タイルを取りに行く範囲。写真は遠くの海まで（切れ目が見えないように）、標高は島だけ
    const PHOTO_BOUNDS = [140.5, 44.75, 142.0, 45.5];
    const DEM_BOUNDS = [141.0, 45.05, 141.48, 45.3];

    const SEA_COLOR = [38, 78, 100];  // 航空写真の海に近い色

    const STALL_MS = 20000;         // この間1枚も届かなければ、表示をあきらめる
    const MAX_FAILURES_IN_A_ROW = 4;
    const TAP_RADIUS_PX = 20;
    const HIDDEN_DISTANCE_M = 400;  // 画面上の地面がこれより離れていれば、干場は山の陰

    let libraryPromise = null;
    let view = null;  // { map, onExit, sources, ... } 表示中または読み込み中のもの
    let lastCamera = null;

    // ---- ライブラリ ----
    function addTag(tag, attrs) {
        return new Promise((resolve, reject) => {
            const el = Object.assign(document.createElement(tag), attrs, { crossOrigin: 'anonymous' });
            const timer = setTimeout(() => fail('時間切れ'), STALL_MS);
            const fail = why => { clearTimeout(timer); el.remove(); reject(new Error(`MapLibre: ${why}`)); };
            el.onload = () => { clearTimeout(timer); resolve(); };
            el.onerror = () => fail('読み込み失敗');
            document.head.appendChild(el);
        });
    }

    function loadLibrary() {
        if (!libraryPromise) {
            libraryPromise = Promise.all([
                window.maplibregl ? null : addTag('script', { src: `${LIB}.js`, integrity: LIB_JS_SRI }),
                addTag('link', { rel: 'stylesheet', href: `${LIB}.css`, integrity: LIB_CSS_SRI }),
            ]).then(() => {
                maplibregl.addProtocol('gsi-photo', photoTile);
                maplibregl.addProtocol('gsi-dem', demTile);
            });
            libraryPromise.catch(() => { libraryPromise = null; });  // 次に押したときにやり直す
        }
        return libraryPromise;
    }

    function webglAvailable() {
        try {
            const gl = document.createElement('canvas').getContext('webgl2');
            gl?.getExtension('WEBGL_lose_context')?.loseContext();
            return !!gl;
        } catch {
            return false;
        }
    }

    // ---- タイル ----
    // 戻り値: Blob、またはタイルが存在しない場所（沖合）なら null。通信の失敗は例外
    async function fetchTile(name, url, ext, signal) {
        const current = view;
        const path = url.split('://')[1];
        const timeout = new AbortController();
        const timer = setTimeout(() => timeout.abort(), STALL_MS);
        const cancel = () => timeout.abort();
        signal.addEventListener('abort', cancel);
        try {
            const response = await fetch(`${GSI}/${name}/${path}.${ext}`, { signal: timeout.signal });
            if (!response.ok && response.status !== 404) throw new Error(`HTTP ${response.status}`);
            const blob = response.ok ? await response.blob() : null;
            if (blob && !blob.type.startsWith('image/')) throw new Error(`画像ではない応答: ${blob.type}`);
            if (current) {
                const source = current.sources[name];
                source.failures = 0;
                if (blob) source.received = true;
                current.progress();
            }
            return blob;
        } catch (error) {
            // 視点を動かして不要になったタイルの取り消しは、失敗に数えない
            if (!signal.aborted && current && ++current.sources[name].failures >= MAX_FAILURES_IN_A_ROW) {
                current.fail('地図の画像を取得できないため、平面地図に戻しました。', error);
            }
            throw error;
        } finally {
            clearTimeout(timer);
            signal.removeEventListener('abort', cancel);
        }
    }

    function solidTile(r, g, b) {
        const pixels = new ImageData(256, 256);
        new Uint32Array(pixels.data.buffer).fill((255 << 24 | b << 16 | g << 8 | r) >>> 0);
        return createImageBitmap(pixels);
    }

    async function photoTile({ url }, { signal }) {
        const blob = await fetchTile('seamlessphoto', url, 'jpg', signal);
        if (!blob) return { data: await solidTile(...SEA_COLOR) };
        if (Number(url.split('/')[2]) < 14) return { data: await blob.arrayBuffer() };
        // 航空写真（ズーム14以上）は、沖合の撮影していない部分が真っ黒になっている
        const pixels = await readPixels(blob);
        fillBlack(pixels.data);
        return { data: await createImageBitmap(pixels) };
    }

    // 利尻島の写真では、山の影でもここまで暗い画素はない（2027-01に山頂付近16枚で確認）
    function fillBlack(d) {
        for (let i = 0; i < d.length; i += 4) {
            if (d[i] + d[i + 1] + d[i + 2] <= 45) d.set(SEA_COLOR, i);
        }
    }

    async function readPixels(blob) {
        const bitmap = await createImageBitmap(blob, { colorSpaceConversion: 'none', premultiplyAlpha: 'none' });
        const canvas = Object.assign(document.createElement('canvas'), { width: bitmap.width, height: bitmap.height });
        const ctx = canvas.getContext('2d', { willReadFrequently: true });
        ctx.drawImage(bitmap, 0, 0);
        bitmap.close();
        return ctx.getImageData(0, 0, canvas.width, canvas.height);
    }

    // 地理院の標高PNG（0.01m単位、(128,0,0)は無効値）をMapLibreが読めるterrarium形式に直す。
    // MapLibreの独自係数では無効値が約8万mの壁になるため、0m（海面）に置き換える。
    async function demTile({ url }, { signal }) {
        const blob = await fetchTile('dem_png', url, 'png', signal);
        if (!blob) return { data: await solidTile(128, 0, 0) };  // terrariumの0m
        const pixels = await readPixels(blob);
        gsiToTerrarium(pixels.data);
        return { data: await createImageBitmap(pixels, { colorSpaceConversion: 'none', premultiplyAlpha: 'none' }) };
    }

    function gsiToTerrarium(d) {
        for (let i = 0; i < d.length; i += 4) {
            let x = d[i] * 65536 + d[i + 1] * 256 + d[i + 2];
            if (x === 8388608) x = 0;
            else if (x > 8388608) x -= 16777216;
            const h = x * 0.01 + 32768;
            d[i] = h >> 8;
            d[i + 1] = h & 255;
            d[i + 2] = (h % 1) * 256;
            d[i + 3] = 255;
        }
    }

    // ---- 干場 ----
    function visibleMarkers() {
        return allMarkers.filter(m => m.visible);
    }

    function spotsGeoJSON() {
        return {
            type: 'FeatureCollection',
            features: visibleMarkers().map(({ marker, spot }) => {
                const { radius, fillColor, color, weight, opacity, fillOpacity } = marker.options;
                return {
                    type: 'Feature',
                    geometry: { type: 'Point', coordinates: [spot.lon, spot.lat] },
                    properties: { radius, fillColor, color, weight, opacity, fillOpacity },
                };
            }),
        };
    }

    // 干場が山の陰にあるか。画面上のその位置に見えている地面との距離で判断する
    function isHidden(map, spot, point) {
        return map.unproject(point).distanceTo(new maplibregl.LngLat(spot.lon, spot.lat)) > HIDDEN_DISTANCE_M;
    }

    function spotsNear(map, point) {
        // 画面上の位置は、次に描画されるまで変わらないので使い回す
        view.projected ??= visibleMarkers().map(m => ({ ...m, at: map.project([m.spot.lon, m.spot.lat]) }));
        return view.projected
            .map(m => ({ ...m, distance: Math.hypot(m.at.x - point.x, m.at.y - point.y) }))
            .filter(m => m.distance <= TAP_RADIUS_PX)
            .sort((a, b) => a.distance - b.distance);
    }

    function spotAt(map, point) {
        return spotsNear(map, point).find(m => !isHidden(map, m.spot, m.at));
    }

    // 吹き出しが画面からはみ出すときは地図をずらす（平面地図と同じ）。
    // 傾いた視点では1回で収まらないことがあるので、3回まで続ける
    function showWholePopup(map, popup, tries = 3) {
        if (!tries || !popup.isOpen()) return;
        const box = popup.getElement().getBoundingClientRect();
        const area = map.getContainer().getBoundingClientRect();
        const shift = (low, high, min, max) => (low < min ? low - min : high > max ? high - max : 0);
        const x = shift(box.left, box.right, area.left + 10, area.right - 10);
        const y = shift(box.top, box.bottom, area.top + 64, area.bottom - 30);  // 上は切り替えボタンの分
        if (!x && !y) return;
        const started = performance.now();
        map.once('moveend', () => {
            // 早く終わったときは利用者が動かし始めたので、引き戻さない
            if (performance.now() - started >= 380) showWholePopup(map, popup, tries - 1);
        });
        map.panBy([x, y], { duration: 400 });
    }

    // 平面地図のマーカーを押したときと同じ: ポップアップを出して selectSpot()
    function onClick(event) {
        const hit = spotAt(view.map, event.point);
        if (!hit) return;
        view.popup?.remove();
        view.popup = new maplibregl.Popup({ maxWidth: '300px', offset: 14, anchor: 'bottom' })
            .setLngLat([hit.spot.lon, hit.spot.lat])
            .setHTML(hit.marker.getPopup().getContent())
            .addTo(view.map);
        // selectSpot() が予報パネルを開くと地図の幅が変わるので、それが済んでから合わせる
        const { map, popup } = view;
        setTimeout(() => { if (view?.map === map) showWholePopup(map, popup); }, 200);
        window.selectSpot(hit.index);
    }

    // 南南西の海上から利尻山を見る向き。島の幅が画面に収まる縮尺にする
    function initialView(container) {
        const zoom = 11.4 + Math.log2(Math.min(container.clientWidth, 1000) / 1000);
        return { center: [141.236, 45.178], zoom: Math.max(zoom, 9.6), pitch: 70, bearing: 30 };
    }

    function style() {
        return {
            version: 8,
            sources: {
                photo: {
                    type: 'raster', tiles: ['gsi-photo://{z}/{x}/{y}'], tileSize: 256,
                    minzoom: 9, maxzoom: 18, bounds: PHOTO_BOUNDS,
                },
                dem: {
                    type: 'raster-dem', tiles: ['gsi-dem://{z}/{x}/{y}'], tileSize: 256,
                    minzoom: 9, maxzoom: 14, bounds: DEM_BOUNDS, encoding: 'terrarium',
                },
                spots: { type: 'geojson', data: spotsGeoJSON() },
            },
            terrain: { source: 'dem', exaggeration: EXAGGERATION },
            sky: {
                'sky-color': '#7fb4e0', 'horizon-color': '#dcebf5', 'fog-color': '#dcebf5',
                'sky-horizon-blend': 0.6, 'horizon-fog-blend': 0.6, 'fog-ground-blend': 0.9,
            },
            layers: [
                { id: 'sea', type: 'background', paint: { 'background-color': '#0c1f5a' } },
                { id: 'photo', type: 'raster', source: 'photo' },
                {
                    id: 'spots', type: 'circle', source: 'spots',
                    layout: { 'circle-sort-key': ['get', 'radius'] },  // 選択中（大きい丸）を手前に
                    paint: {
                        // 島全体を見るときは重なりすぎないように小さくする
                        'circle-radius': ['interpolate', ['linear'], ['zoom'],
                            10, ['*', 0.55, ['get', 'radius']], 13, ['get', 'radius']],
                        'circle-color': ['get', 'fillColor'],
                        'circle-opacity': ['get', 'fillOpacity'],
                        'circle-stroke-color': ['get', 'color'],
                        'circle-stroke-width': ['get', 'weight'],
                        'circle-stroke-opacity': ['get', 'opacity'],
                    },
                },
            ],
        };
    }

    // ---- 公開する操作 ----
    // 表示できたら解決する。できなければ onExit(理由) を1回だけ呼び、falseで解決する
    async function open(container, onExit) {
        close();
        let finish;
        const ready = new Promise(resolve => { finish = resolve; });
        let stall;
        const me = view = {
            map: null, popup: null, projected: null, syncQueued: false,
            sources: { seamlessphoto: { failures: 0, received: false }, dem_png: { failures: 0, received: false } },
            progress() {
                clearTimeout(stall);
                if (!me.shown) stall = setTimeout(() => me.fail('立体地図の読み込みに時間がかかるため、平面地図に戻しました。'), STALL_MS);
            },
            stop() {
                clearTimeout(stall);
                finish(false);
                window.removeEventListener('offline', me.offline);
                // 描画の途中で呼ばれることがあるので、片付けは後で行う
                const map = me.map;
                if (map) setTimeout(() => { try { map.remove(); } catch (e) { console.warn('map3d: remove', e); } });
            },
            fail(message, error) {
                if (view !== me) return;
                console.warn('map3d:', message, error || '');
                view = null;
                me.stop();
                onExit(message);
            },
            offline() { me.fail('オフラインになったため、平面地図に戻しました。'); },
        };
        window.addEventListener('offline', me.offline);

        try {
            if (!webglAvailable()) {
                me.fail('この端末では立体地図を表示できません。平面地図をお使いください。');
                return ready;
            }
            await loadLibrary();
            if (view !== me) return ready;  // 読み込み中に平面へ戻した

            const map = me.map = new maplibregl.Map({
                container, style: style(), ...(lastCamera || initialView(container)),
                minZoom: 9.5, maxZoom: 18, maxPitch: 75,
                maxBounds: [[140.85, 44.95], [141.63, 45.4]],
                pixelRatio: Math.min(window.devicePixelRatio || 1, 2),
                attributionControl: false,
                locale: {
                    'NavigationControl.ZoomIn': '拡大', 'NavigationControl.ZoomOut': '縮小',
                    'NavigationControl.ResetBearing': '北を上に戻す', 'Popup.Close': '閉じる', 'Map.Title': '立体地図',
                },
            });
            map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), 'top-left');
            // 右下はチャットボタンと重なるので、出典は左下に常に表示する
            map.addControl(new maplibregl.AttributionControl({ compact: false, customAttribution: ATTRIBUTION }), 'bottom-left');
            me.progress();
            map.on('error', e => console.warn('map3d:', e.error?.message || e));
            map.on('webglcontextlost', () => me.fail('立体地図の描画が止まったため、平面地図に戻しました。'));
            map.on('render', () => { me.projected = null; });
            map.on('click', onClick);
            // 頻繁に呼ばれるので、山の陰かどうか（GPUの読み戻しが要る）は調べない
            map.on('mousemove', e => {
                if (!map.isMoving()) map.getCanvas().style.cursor = spotsNear(map, e.point).length ? 'pointer' : '';
            });
            if (Object.values(currentFilters).some(Boolean)) fit(visibleMarkers().map(m => m.spot), false);

            map.once('load', () => {
                if (view !== me) return;
                if (!Object.values(me.sources).every(s => s.received)) {
                    me.fail('地図の画像を取得できないため、平面地図に戻しました。');
                    return;
                }
                me.shown = true;
                clearTimeout(stall);
                sync();
                finish(true);
            });
        } catch (error) {
            me.fail('立体地図を読み込めないため、平面地図に戻しました。', error);
        }
        return ready;
    }

    function close() {
        if (!view) return;
        const { map, shown, stop } = view;
        if (map && shown) {
            lastCamera = { center: map.getCenter(), zoom: map.getZoom(), pitch: map.getPitch(), bearing: map.getBearing() };
        }
        view = null;
        stop();
    }

    // 平面地図側で干場の表示・色が変わったら呼ばれる（続けて呼ばれても1回にまとめる）
    function sync() {
        const me = view;
        if (!me?.shown || me.syncQueued) return;
        me.syncQueued = true;
        requestAnimationFrame(() => {
            me.syncQueued = false;
            me.projected = null;
            if (view === me) me.map.getSource('spots').setData(spotsGeoJSON());
        });
    }

    // 絞り込んだ干場が入るように動かす
    function fit(spots, animate = true) {
        if (!view?.map || !spots.length) return;
        const bounds = new maplibregl.LngLatBounds();
        spots.forEach(s => bounds.extend([s.lon, s.lat]));
        view.popup?.remove();
        view.map.fitBounds(bounds, {
            padding: 50, maxZoom: 15, pitch: 50, bearing: view.map.getBearing(), animate,
        });
    }

    function resetView() {
        lastCamera = null;
        view?.popup?.remove();
        if (view?.map) view.map.easeTo(initialView(view.map.getContainer()));
    }

    return {
        open, close, sync, fit, resetView,
        // scripts/test_map3d.mjs 用
        _test: { gsiToTerrarium, fillBlack, spotAt: point => spotAt(view.map, point), map: () => view?.map },
    };
})();
