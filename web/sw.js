// 只快取介面檔案（沒網路時備用）；資料 API 一律走網路（避免顯示過期名單）
const CACHE = "tw-screener-v5";
const SHELL = ["./", "index.html", "manifest.webmanifest", "icon-192.png", "icon-512.png", "apple-touch-icon.png"];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL.map(u => new Request(u, {cache: "reload"})))));
  self.skipWaiting();
});
self.addEventListener("activate", e => {
  e.waitUntil((async () => {
    const old = (await caches.keys()).filter(k => k.startsWith("tw-screener-") && k !== CACHE);
    await Promise.all(old.map(k => caches.delete(k)));
    await self.clients.claim();
    // 從舊版升級：開著的可能還是舊頁，直接換成新版（第一次安裝不需要）
    if (old.length) for (const c of await self.clients.matchAll({type: "window"})) c.navigate(c.url).catch(() => {});
  })());
});
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.pathname.includes("/api/") || u.pathname.includes("/data/")) return;
  // 開啟頁面時跳過瀏覽器暫存（GitHub Pages 會讓舊頁留 10 分鐘），每次都拿最新版
  const net = e.request.mode === "navigate"
    ? fetch(e.request.url, {cache: "no-store"}).then(r => r.redirected ? Response.redirect(r.url) : r)
    : fetch(e.request);
  e.respondWith(net.then(r => {
    if (r.ok) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); }
    return r;
  }).catch(() => caches.match(e.request)));
});
