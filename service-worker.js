// Service Worker for Rishiri Kelp Forecast System - Offline Functionality
// Version 2.6.15 - 伝統風名廃止: windDisplay(矢印+英略語)に統一

// Production configuration
// ★ v2.6.15: JMA降水ナウキャスト(hrpns) /api/nowcast/precip エンドポイント追加
// ★ v2.6.15: scoreColor JS→Python _score_color() に同期 (#1f9d55/#c9a500/#d64545)
// ★ v2.6.15: 伝統風名(アイ/シモ/クダリ等)廃止 → windDisplay() 矢印+英略語に統一
const CACHE_NAME = 'rishiri-kelp-v2-6-89';
const STATIC_CACHE_NAME = 'rishiri-kelp-static-v2-6-89';

// Determine base URL based on environment
const BASE_URL = self.location.origin;
const API_BASE = BASE_URL;

// Files saved at install so the map opens without a connection.
// REQUIRED: the map cannot be shown without these. If one cannot be saved, the
// install fails: the previous worker stays in charge and the browser tries
// again on the next visit.
// The URLs must match what kelp_drying_map.html requests, query string
// included (check_consistency.py compares them).
const REQUIRED_RESOURCES = [
    '/',
    '/offline.html',
    '/all_spots_array.js?v=20251010',
    'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css',
    'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js'
];

// OPTIONAL: the map works without these, so a failure is only logged.
const OPTIONAL_RESOURCES = [
    'https://cdn.jsdelivr.net/npm/chart.js',
    '/manifest.json',
    '/app_icon.png',
    '/favicon.svg',
    '/static/icons/icon.svg',
    '/static/icons/icon-192x192.png'
];

// Paths that all serve the map (see drying_map() in start.py). Cloudflare Pages
// redirects them to /kelp_drying_map.
const MAP_PATHS = ['/', '/map', '/drying-map', '/mobile', '/kelp_drying_map'];

// The 3D map (static/js/map3d.js) needs a connection, and the page goes back to
// the flat map without one. Nothing of it is saved here: not its tiles, which
// would fill the storage, and not MapLibre (about 1 MB).
const NOT_SAVED = [
    'https://cyberjapandata.gsi.go.jp/',
    'https://unpkg.com/maplibre-gl@',
    `${BASE_URL}/static/js/map3d.js`
];

// What a required file must look like before it is saved. A server can answer
// "200 OK" with a maintenance page, and saving that would replace a working copy
// or leave the map without spots. Own files are listed by path. Every required
// file needs an entry (check_consistency.py checks this).
const FILE_CHECKS = {
    '/': { type: 'html', has: [/id="map"/, /all_spots_array\.js/, /<\/html>\s*$/] },
    '/offline.html': { type: 'html', has: [/id="connection-status"/, /<\/html>\s*$/] },
    '/all_spots_array.js': { type: 'javascript', has: [/\bhoshibaSpots\s*=\s*\[/, /"H_\d{4}_\d{4}/, /\];\s*$/] },
    'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css': { type: 'css', has: [/\.leaflet-container/] },
    'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js': { type: 'javascript', has: [/leaflet-container/] }
};

// Returns why this response must not be saved, or null if it is fine.
async function findProblem(url, response, isPage) {
    if (!response.ok) {
        return `HTTP ${response.status}`;
    }
    const { origin, pathname, href } = new URL(url, BASE_URL);
    const check = FILE_CHECKS[origin === BASE_URL ? pathname : href];
    const type = (response.headers.get('content-type') || '').toLowerCase();
    if (!check) {
        return !isPage && type.includes('html') ? 'a web page came back instead of the file' : null;
    }
    if (!type.includes(check.type)) {
        return `unexpected type "${type}"`;
    }
    const text = await response.clone().text();
    const missing = check.has.find(pattern => !pattern.test(text));
    return missing ? `unexpected content, ${missing} not found` : null;
}

// Save one file. Throws if the response is not the file it should be. Everything
// that is saved goes through here, at install and during ordinary visits.
async function save(url, response, isPage = false) {
    const problem = await findProblem(url, response, isPage);
    if (problem) {
        throw new Error(problem);
    }
    // A response that went through a redirect cannot answer a page load, so
    // store a plain copy of it.
    const copy = response.redirected
        ? new Response(await response.blob(), { status: response.status, headers: response.headers })
        : response;
    const cache = await caches.open(STATIC_CACHE_NAME);
    await cache.put(url, copy);
}

// Save a copy of a response that is also being shown. If it cannot be saved,
// the copy from before stays.
function saveInBackground(event, url, response, isPage) {
    event.waitUntil(save(url, response, isPage).catch(error => {
        console.warn('Service Worker: Not saved', url, error);
    }));
}

async function precache(url) {
    // CORS mode, because the status of a no-cors response from another site
    // cannot be read. 'reload' skips the HTTP cache for our own files.
    const ownFile = url.startsWith('/');
    await save(url, await fetch(url, { cache: ownFile ? 'reload' : 'default' }));
}

// Waits before trying a file again: one dropped request on a weak signal should
// not cost the whole install.
const RETRY_DELAYS_MS = [1000, 3000];

async function precacheWithRetry(url) {
    for (const delay of RETRY_DELAYS_MS) {
        try {
            return await precache(url);
        } catch (error) {
            console.log('Service Worker: Trying again', url, error);
            await new Promise(resolve => setTimeout(resolve, delay));
        }
    }
    return precache(url);
}

// Save every file on its own, so that one failure does not lose the others.
async function precacheAll() {
    const urls = [...REQUIRED_RESOURCES, ...OPTIONAL_RESOURCES];
    const results = await Promise.allSettled(urls.map(url => precacheWithRetry(url)));

    const failed = urls.filter((url, i) => results[i].status === 'rejected');
    results.forEach((result, i) => {
        if (result.status === 'rejected') {
            console.warn('Service Worker: Could not save', urls[i], result.reason);
        }
    });
    console.log(`Service Worker: Saved ${urls.length - failed.length} of ${urls.length} files for offline use`);

    const missing = failed.filter(url => REQUIRED_RESOURCES.includes(url));
    if (missing.length > 0) {
        throw new Error(`Required offline files could not be saved: ${missing.join(', ')}`);
    }
}

// Install event - Save the files needed offline
self.addEventListener('install', event => {
    console.log('Service Worker: Installing...');

    event.waitUntil(
        precacheAll().then(() => {
            console.log('Service Worker: Installation complete');
            return self.skipWaiting();
        }).catch(error => {
            console.error('Service Worker: Installation failed', error);
            throw error;
        })
    );
});

// Activate event - Clean up old caches
self.addEventListener('activate', event => {
    console.log('Service Worker: Activating...');
    
    event.waitUntil(
        caches.keys().then(cacheNames => {
            return Promise.all(
                cacheNames.map(cacheName => {
                    if (cacheName !== STATIC_CACHE_NAME &&
                        cacheName !== CACHE_NAME) {
                        console.log('Service Worker: Deleting old cache', cacheName);
                        return caches.delete(cacheName);
                    }
                })
            );
        }).then(() => {
            console.log('Service Worker: Activation complete');
            return self.clients.claim();
        })
    );
});

// Fetch event - Handle offline requests
self.addEventListener('fetch', event => {
    const { request } = event;
    const url = new URL(request.url);

    if (NOT_SAVED.some(prefix => request.url.startsWith(prefix))) {
        return; // the browser handles it as if there were no worker
    }

    // Handle page loads
    if (request.destination === 'document') {
        event.respondWith(handlePageRequest(event));
        return;
    }

    // Handle static resources
    if (request.destination === 'script' || 
        request.destination === 'style' ||
        request.destination === 'image') {
        event.respondWith(handleStaticRequest(event));
        return;
    }
    
    // Handle map tile requests
    if (url.hostname.includes('openstreetmap') || 
        url.hostname.includes('tile.openstreetmap')) {
        event.respondWith(handleMapTileRequest(request));
        return;
    }
    
    // Default: network first, cache fallback
    event.respondWith(
        fetch(request).catch(() => {
            return caches.match(request);
        })
    );
});

// Handle page loads: network first, saved copy as fallback
async function handlePageRequest(event) {
    const { request } = event;
    const { origin, pathname } = new URL(request.url);
    // /map, /?spot=... and so on are all the same page, so one copy serves them.
    const isMap = origin === BASE_URL && MAP_PATHS.includes(pathname);

    let response;
    try {
        response = await fetch(request, { cache: 'no-store' });
    } catch (error) {
        console.log('Service Worker: Failed to fetch document, trying cache', request.url);
        const saved = await caches.match(isMap ? '/' : request) || await caches.match('/offline.html');
        if (saved) {
            return saved;
        }
        throw error;
    }

    if (isMap && response.status >= 500) {
        const savedMap = await caches.match('/');
        if (savedMap) {
            console.warn('Service Worker: Server error, showing the saved map', response.status);
            return savedMap;
        }
    }
    if (response.ok) {
        saveInBackground(event, isMap ? '/' : request.url, response.clone(), true);
    }
    return response;
}

// Handle scripts, styles and images: saved copy first
async function handleStaticRequest(event) {
    const { request } = event;
    const cachedResponse = await caches.match(request);
    if (cachedResponse) {
        return cachedResponse;
    }
    try {
        const response = await fetch(request);
        if (response.ok) {
            saveInBackground(event, request.url, response.clone(), false);
        }
        return response;
    } catch (error) {
        console.log('Service Worker: Failed to fetch static resource', request.url);
        throw error;
    }
}

// Handle map tile requests with limited caching
async function handleMapTileRequest(request) {
    const cache = await caches.open('map-tiles-cache');
    
    // Try cache first for map tiles
    const cachedResponse = await cache.match(request);
    if (cachedResponse) {
        return cachedResponse;
    }
    
    try {
        const response = await fetch(request);
        
        if (response.ok) {
            // Cache map tiles with size limit (store only essential tiles)
            const cacheKeys = await cache.keys();
            if (cacheKeys.length < 100) { // Limit to 100 tiles
                cache.put(request, response.clone());
            }
        }
        
        return response;
        
    } catch (error) {
        console.log('Service Worker: Map tile unavailable offline', request.url);
        
        // Return placeholder tile or cached fallback
        return new Response('', {
            status: 404,
            statusText: 'Map tile unavailable offline'
        });
    }
}

// Push notification handling for alerts
self.addEventListener('push', event => {
    console.log('Service Worker: Push notification received');
    
    if (event.data) {
        const data = event.data.json();
        
        event.waitUntil(
            self.registration.showNotification(data.title || '利尻昆布予報', {
                body: data.body || '新しい予報情報があります',
                icon: '/static/icons/icon-192x192.png',
                badge: '/static/icons/badge-72x72.png',
                tag: 'weather-alert',
                requireInteraction: data.urgent || false,
                actions: [
                    {
                        action: 'view',
                        title: '詳細を見る'
                    },
                    {
                        action: 'dismiss',
                        title: '閉じる'
                    }
                ]
            })
        );
    }
});

// Handle notification clicks
self.addEventListener('notificationclick', event => {
    console.log('Service Worker: Notification clicked');
    
    event.notification.close();
    
    if (event.action === 'view') {
        event.waitUntil(
            clients.openWindow('/')
        );
    }
});

console.log('Service Worker: Script loaded successfully');
