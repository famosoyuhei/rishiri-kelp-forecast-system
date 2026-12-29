// Service Worker for Rishiri Kelp Forecast System - Offline Functionality
// Version 2.6.15 - 伝統風名廃止: windDisplay(矢印+英略語)に統一

// Production configuration
// ★ v2.6.15: JMA降水ナウキャスト(hrpns) /api/nowcast/precip エンドポイント追加
// ★ v2.6.15: scoreColor JS→Python _score_color() に同期 (#1f9d55/#c9a500/#d64545)
// ★ v2.6.15: 伝統風名(アイ/シモ/クダリ等)廃止 → windDisplay() 矢印+英略語に統一
const CACHE_NAME = 'rishiri-kelp-v2-6-82';
const STATIC_CACHE_NAME = 'rishiri-kelp-static-v2-6-82';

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

// Save one file. Throws unless the server returned it successfully.
async function precache(cache, url) {
    // CORS mode, because the status of a no-cors response from another site
    // cannot be read. 'reload' skips the HTTP cache for our own files.
    const ownFile = url.startsWith('/');
    const response = await fetch(url, { cache: ownFile ? 'reload' : 'default' });
    if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
    }
    // A response that went through a redirect cannot answer a page load, so
    // store a plain copy of it.
    const saved = response.redirected
        ? new Response(await response.blob(), { status: response.status, headers: response.headers })
        : response;
    await cache.put(url, saved);
}

// Waits before trying a file again: one dropped request on a weak signal should
// not cost the whole install.
const RETRY_DELAYS_MS = [1000, 3000];

async function precacheWithRetry(cache, url) {
    for (const delay of RETRY_DELAYS_MS) {
        try {
            return await precache(cache, url);
        } catch (error) {
            console.log('Service Worker: Trying again', url, error);
            await new Promise(resolve => setTimeout(resolve, delay));
        }
    }
    return precache(cache, url);
}

// Save every file on its own, so that one failure does not lose the others.
async function precacheAll() {
    const cache = await caches.open(STATIC_CACHE_NAME);
    const urls = [...REQUIRED_RESOURCES, ...OPTIONAL_RESOURCES];
    const results = await Promise.allSettled(urls.map(url => precacheWithRetry(cache, url)));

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
    
    // Handle static resources
    if (request.destination === 'document' || 
        request.destination === 'script' || 
        request.destination === 'style' ||
        request.destination === 'image') {
        event.respondWith(handleStaticRequest(request));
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

// Handle static resource requests
async function handleStaticRequest(request) {
    if (request.destination === 'document') {
        try {
            const response = await fetch(request, { cache: 'no-store' });
            if (response.ok) {
                const cache = await caches.open(STATIC_CACHE_NAME);
                cache.put(request, response.clone());
            }
            return response;
        } catch (error) {
            console.log('Service Worker: Failed to fetch document, trying cache', request.url);
            const cachedResponse = await caches.match(request);
            if (cachedResponse) {
                return cachedResponse;
            }
            // e.g. /?spot=... or /map, which are all the same page
            if (MAP_PATHS.includes(new URL(request.url).pathname)) {
                const mapResponse = await caches.match('/');
                if (mapResponse) {
                    return mapResponse;
                }
            }
            const offlineResponse = await caches.match('/offline.html');
            if (offlineResponse) {
                return offlineResponse;
            }
            throw error;
        }
    }

    // Try cache first for static resources
    const cachedResponse = await caches.match(request);
    if (cachedResponse) {
        return cachedResponse;
    }
    
    try {
        // Try network
        const response = await fetch(request);
        
        if (response.ok) {
            // Cache successful responses
            const cache = await caches.open(STATIC_CACHE_NAME);
            cache.put(request, response.clone());
        }
        
        return response;
        
    } catch (error) {
        console.log('Service Worker: Failed to fetch static resource', request.url);
        
        // Return offline page for document requests
        if (request.destination === 'document') {
            const offlineResponse = await caches.match('/offline.html');
            if (offlineResponse) {
                return offlineResponse;
            }
        }
        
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
