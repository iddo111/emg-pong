/* Muscle Pong service worker -- offline-capable shell so the game runs
   standalone after first load. The /emg SSE stream is always network-only. */
var CACHE = "muscle-pong-v1";
var ASSETS = [
  "./",
  "./muscle-pong.html",
  "./manifest.json",
  "./icon-192.png",
  "./icon-512.png"
];

self.addEventListener("install", function(e){
  self.skipWaiting();
  e.waitUntil(
    caches.open(CACHE).then(function(c){
      // Best-effort: don't fail install if one asset 404s.
      return Promise.all(ASSETS.map(function(u){
        return c.add(u).catch(function(){});
      }));
    })
  );
});

self.addEventListener("activate", function(e){
  e.waitUntil(
    caches.keys().then(function(keys){
      return Promise.all(keys.map(function(k){
        if(k !== CACHE) return caches.delete(k);
      }));
    }).then(function(){ return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function(e){
  var url = new URL(e.request.url);
  // Never cache the live stream or status; always go to network.
  if(url.pathname === "/emg" || url.pathname === "/status"){
    return; // default network handling
  }
  if(e.request.method !== "GET") return;
  // Cache-first for the app shell, fall back to network, update cache.
  e.respondWith(
    caches.match(e.request).then(function(hit){
      if(hit) return hit;
      return fetch(e.request).then(function(res){
        if(res && res.status === 200 && res.type === "basic"){
          var copy = res.clone();
          caches.open(CACHE).then(function(c){ c.put(e.request, copy); });
        }
        return res;
      }).catch(function(){ return caches.match("./muscle-pong.html"); });
    })
  );
});
