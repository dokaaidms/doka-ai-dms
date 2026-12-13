// Bump this whenever the shell strategy changes so clients discard the old
// cache on their next visit.  The prior cache-first shell could serve an old
// index.html after a Vercel deploy, pointing at JavaScript chunks that no
// longer matched the deployment and leaving the SPA blank.
const CACHE_NAME = 'dms-v4';
const APP_SHELL = [
  '/',
  '/index.html',
  '/manifest.json',
];

function isCacheableStaticRequest(request) {
  if (request.method !== 'GET' || request.headers.has('Authorization')) return false;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.search) return false;

  // Never cache API/authenticated data, document content, or signed URLs.
  if (
    url.pathname === '/api' ||
    url.pathname.startsWith('/api/') ||
    url.pathname === '/auth' ||
    url.pathname.startsWith('/auth/')
  ) return false;

  // Cache only the explicit app shell and build-generated static assets.
  return APP_SHELL.includes(url.pathname) || url.pathname.startsWith('/assets/');
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (!isCacheableStaticRequest(request)) return;

  const url = new URL(request.url);

  // HTML/navigation must prefer the network.  Build assets are content-hashed
  // and can safely be cache-first, but serving a stale SPA shell across a
  // deployment can make the browser request an incompatible asset graph.
  if (request.mode === 'navigate' || url.pathname === '/' || url.pathname === '/index.html') {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response.ok && response.type === 'basic') {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
          }
          return response;
        })
        .catch(async () => (await caches.match(request)) || (await caches.match('/index.html')))
    );
    return;
  }

  event.respondWith(
    caches.match(request).then((cached) => {
      if (cached) return cached;
      return fetch(request).then((response) => {
        if (response.ok && response.type === 'basic') {
          const copy = response.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, copy));
        }
        return response;
      });
    })
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((cacheNames) =>
      Promise.all(
        cacheNames
          .filter((cacheName) => cacheName !== CACHE_NAME)
          .map((cacheName) => caches.delete(cacheName))
      )
    )
  );
  event.waitUntil(self.clients.claim());
});
