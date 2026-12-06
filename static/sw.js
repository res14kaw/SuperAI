const CACHE_PREFIX = 'superai-public-shell-';
const CACHE_NAME = `${CACHE_PREFIX}1`;
const FAST_ASSETS = new Map([
  ['/static/styles.css', ['text/css']],
  ['/static/vendor/tailwind.min.css', ['text/css']],
  ['/static/logo.svg', ['image/svg+xml']],
  ['/static/icons/superai-180.png', ['image/png']],
  ['/static/icons/superai-192.png', ['image/png']],
  ['/static/icons/superai-512.png', ['image/png']]
]);
const SCRIPT_TYPES = ['text/javascript', 'application/javascript'];
const SHELL_ASSETS = new Map([
  ...FAST_ASSETS,
  ['/static/manifest.json', ['application/json', 'application/manifest+json']],
  ...[
    'app', 'artifacts', 'command-palette', 'connections', 'custom-agents', 'live-voice',
    'remote-phone', 'session', 'streaming-reply', 'studio', 'unlock', 'upgrade-scout',
    'voice', 'workbench', 'workbench-3d', 'vendor/highlight.min', 'vendor/marked',
    'vendor/mermaid.min', 'vendor/purify.min', 'vendor/three.module.min'
  ].map((script) => [`/static/${script}.js`, SCRIPT_TYPES])
]);

async function refreshAsset(cache, url, types) {
  const response = await fetch(url, {
    mode: 'same-origin', credentials: 'omit', cache: 'no-cache', redirect: 'error'
  });
  const type = response.headers.get('Content-Type')?.split(';', 1)[0].trim().toLowerCase();
  const cacheControl = response.headers.get('Cache-Control') || '';
  if (cache && response.ok && response.url === url && !response.redirected && types.includes(type)
      && !/\b(?:no-store|private)\b/i.test(cacheControl)) {
    // A full cache should not block legitimate network responses.
    await cache.put(url, response.clone()).catch(() => {});
  }
  return response;
}

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME).catch(() => null);
    if (cache) {
      await Promise.allSettled([...FAST_ASSETS].map(([path, types]) =>
        refreshAsset(cache, new URL(path, self.location.origin).href, types)));
    }
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys().catch(() => []);
    await Promise.allSettled(names.filter((name) => name.startsWith(CACHE_PREFIX) && name !== CACHE_NAME)
      .map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET' || request.mode === 'navigate' || request.headers.has('Range')) return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.search || !SHELL_ASSETS.has(url.pathname)) return;

  const cache = caches.open(CACHE_NAME).catch(() => null);
  const latest = cache.then((storage) => refreshAsset(storage, url.href, SHELL_ASSETS.get(url.pathname)))
    .catch(() => null);
  event.waitUntil(latest);
  event.respondWith((async () => {
    const storage = await cache;
    const stored = await storage?.match(url.href).catch(() => null);
    // Revalidate JavaScript before use so online clients get current session and UI logic.
    if (stored && FAST_ASSETS.has(url.pathname)) return stored;
    return (await latest) ?? stored ?? Response.error();
  })());
});
