/* 렉스몬드 흠집상품 PWA Service Worker (v8: 특이사항 상단 '추가됨' 시각 한 줄 · v7: 기본 정렬 최근 할인순 · v6: 사이즈 칩 최소 폭 확대 — 삼성 인터넷 강제 다크모드 S·L 반전 수정 · color-scheme 메타 · v5: 품절(내려감) 접기·사이즈 칩)
 * - data.json : network-first (최신 데이터 우선, 오프라인일 때 캐시)
 * - 페이지/정적 파일 : network-first for navigation, cache-first for others
 * - 외부 이미지(okimg.okmall.com 등)는 그대로 통과
 */
var CACHE_NAME = 'rexmonde-pwa-v8';
var APP_SHELL = [
  './',
  './index.html',
  './manifest.json',
  './icon-192.png',
  './icon-512.png',
  './data.json'
];

self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return cache.addAll(APP_SHELL);
    }).then(function () {
      return self.skipWaiting();
    })
  );
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k !== CACHE_NAME; })
        .map(function (k) { return caches.delete(k); }));
    }).then(function () {
      return self.clients.claim();
    })
  );
});

function stripQuery(url) {
  var u = new URL(url);
  u.search = '';
  u.hash = '';
  return u.href;
}

function networkFirst(request, cacheKey) {
  var key = cacheKey || stripQuery(request.url);
  return fetch(request, { cache: 'no-store' }).then(function (response) {
    if (response && response.ok) {
      var copy = response.clone();
      caches.open(CACHE_NAME).then(function (cache) { cache.put(key, copy); });
    }
    return response;
  }).catch(function () {
    return caches.match(key).then(function (cached) {
      return cached || caches.match('./index.html');
    });
  });
}

function cacheFirst(request) {
  return caches.match(request).then(function (cached) {
    if (cached) return cached;
    return fetch(request).then(function (response) {
      if (response && response.ok && response.type === 'basic') {
        var copy = response.clone();
        caches.open(CACHE_NAME).then(function (cache) { cache.put(request, copy); });
      }
      return response;
    });
  });
}

self.addEventListener('fetch', function (event) {
  var request = event.request;
  if (request.method !== 'GET') return;

  var url;
  try { url = new URL(request.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return; // 외부 이미지/CDN은 브라우저에 그대로 맡김

  var isData = /\/data\.json$/.test(url.pathname) || url.pathname === '/data.json';
  if (isData) {
    event.respondWith(networkFirst(request));
    return;
  }

  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request, new URL('./index.html', self.location.href).href));
    return;
  }

  event.respondWith(cacheFirst(request));
});
