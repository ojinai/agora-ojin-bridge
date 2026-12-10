// Runs demo/index.html's inline script in a Node vm with a fake DOM and a fake Agora SDK, against a real local server.
// usage: node page_harness.js <index.html> <base_url>; prints one JSON line with what the page did.
const fs = require("fs"), vm = require("vm");
// Optional third argument "worker-fails": the avatar never appears; prints what the page shows after its status poll.
const [html, base, scenario] = process.argv.slice(2);
const src = fs.readFileSync(html, "utf8").split("<script>")[1].split("</script>")[0];
const log = { subscribed: [], played: [], joined: null, published: 0, left: false, stopCalls: 0, fetches: [] };
const els = {};
const el = (id) => (els[id] ||= { id, style: {}, textContent: "", innerHTML: "", disabled: false, listeners: {},
  addEventListener(n, f) { this.listeners[n] = f; } });
let handlers = {};
const track = (kind, uid) => ({ kind, uid, play(target) { log.played.push({ kind, uid, target: target && target.id }); },
  on(n, f) { this.cb = f; }, getStats: () => ({ receiveFrames: 50, receiveFrameRate: 25 }), stop() {}, close() {} });
const client = {
  remoteUsers: [], on(n, f) { handlers[n] = f; },
  async join(app, ch, tok, uid) { log.joined = { app, ch, uid }; },
  async publish() { log.published++; }, async leave() { log.left = true; },
  async subscribe(user, type) { log.subscribed.push({ uid: String(user.uid), type });
    if (type === "video") user.videoTrack = track("video", user.uid); else user.audioTrack = track("audio", user.uid); },
};
const ctx = {
  console, setInterval, clearInterval, performance: { now: () => Date.now() }, Date,
  navigator: { sendBeacon() {} }, encodeURIComponent,
  document: { getElementById: el },
  window: { addEventListener() {} },
  AgoraRTC: { createClient: () => client, createMicrophoneAudioTrack: async () => track("mic", 100) },
  fetch: async (url, opts) => {
    const r = await fetch(base + url, opts); log.fetches.push({ url, method: (opts || {}).method, status: r.status });
    if (url.endsWith("/stop")) log.stopCalls++;
    return r;
  },
};
vm.createContext(ctx); vm.runInContext(src, ctx);
(async () => {
  await el("start").listeners.click();
  if (scenario === "worker-fails" || scenario === "session-reaped") {
    if (scenario === "session-reaped") await fetch(base + "/api/health");   // another client reaps the dead worker first
    await new Promise((r) => setTimeout(r, 2600));   // one status poll (every 2 s)
    console.log(JSON.stringify({ session: els.sessionStatus.textContent, error: els.error.textContent,
      waking: els.waking.style.display, stopCalls: log.stopCalls, left: log.left, startEnabled: !els.start.disabled }));
    process.exit(0);
  }
  const u1 = { uid: 1 }, u2 = { uid: 2 };
  handlers["user-joined"](u1); handlers["user-joined"](u2);
  await handlers["user-published"](u1, "audio");
  await handlers["user-published"](u1, "video");
  await handlers["user-published"](u2, "video");
  await handlers["user-published"](u2, "audio");
  await new Promise((r) => setTimeout(r, 1200));   // let one stats poll run
  const live = { waking: els.waking.style.display, session: els.sessionStatus.textContent, debug: els.debug.textContent,
    stopEnabled: !els.stop.disabled };
  await el("stop").listeners.click();
  console.log(JSON.stringify({ ...log, live, error: els.error.textContent, avatarHtml: els.avatar.innerHTML }));
  process.exit(0);
})();
