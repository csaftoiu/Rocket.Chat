// The Worker and its Durable Object with stand-ins (no container): node --test osai/tests/worker.test.mjs
import assert from "node:assert/strict";
import { readFile, writeFile, mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

// worker.js imports the Workers runtime; a stub base class is enough for its default fetch handler.
const source = (await readFile(new URL("../cloudflare/worker.js", import.meta.url), "utf8"))
  .replace('import { DurableObject } from "cloudflare:workers";',
    "class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }")
  .replace('"../public-reader/handoff.js"', JSON.stringify(new URL("../public-reader/handoff.js", import.meta.url).href))
  .replace('"./boot.js"', JSON.stringify(new URL("../cloudflare/boot.js", import.meta.url).href));
const file = join(await mkdtemp(join(tmpdir(), "osai-worker-")), "worker.mjs");
await writeFile(file, source);
globalThis.scheduler = { wait: ms => new Promise(done => setTimeout(done, ms)) };
const { default: worker, Rocket } = await import(file);

async function call(path, { headers = {}, env = {} } = {}) {
  const reached = [];
  const ROCKET = { getByName: () => ({ fetch: async request => { reached.push(request); return new Response("rocket"); } }) };
  const response = await worker.fetch(new Request("https://chat.osaid.io" + path, { headers }), { ROCKET, OSAI_ROCKET_MEMBER_ACCESS: "open", ...env });
  return { response, reached: reached.length };
}

test("an anonymous bare root goes to the public reader without the container", async () => {
  const { response, reached } = await call("/", { headers: { Cookie: "osai_s=; other=1" } });
  assert.equal(response.status, 302);
  assert.equal(response.headers.get("Location"), "/public/");
  assert.equal(reached, 0);
});

test("sign-in state, queries, upgrades and other paths still reach Rocket.Chat", async () => {
  for (const cookie of ["osai_s=h1", "__Host-osai_gate=k", "__Host-osai_pending=s", "rc_token=t", "rc_uid=u"]) {
    assert.equal((await call("/", { headers: { Cookie: cookie } })).reached, 1, cookie);
  }
  assert.equal((await call("/?return=x")).reached, 1);
  assert.equal((await call("/", { headers: { Upgrade: "websocket" } })).reached, 1);
  assert.equal((await call("/channel/general")).reached, 1);
  assert.equal((await call("/public/")).reached, 1);
});

test("bootstrap and guest-only modes keep their own answers", async () => {
  const bootstrap = await call("/", { env: { OSAI_ROCKET_BOOTSTRAP_TOKEN: "t".repeat(32) } });
  assert.deepEqual([bootstrap.response.status, bootstrap.reached], [404, 0]);
  const guest = await call("/", { headers: { Cookie: "osai_s=h1" }, env: { OSAI_ROCKET_GUEST_ONLY: "true" } });
  assert.deepEqual([guest.response.status, guest.reached], [302, 0]);
});

test("members mode adds the reader handoff to the reader's page script only", async () => {
  const script = async (env, path = "/public/return.js", init = {}) => {
    const sent = [];
    const ROCKET = { getByName: () => ({ fetch: async request => { sent.push(request); return new Response("served();", init); } }) };
    const response = await worker.fetch(new Request("https://chat.osaid.io" + path, { headers: { "Accept-Encoding": "gzip" } }),
      { ROCKET, OSAI_ROCKET_MEMBER_ACCESS: "open", ...env });
    return { body: await response.text(), encoding: sent[0]?.headers.get("Accept-Encoding") };
  };
  const members = await script({});
  assert.ok(members.body.startsWith("served();\n(function () {\nvar __name = function (target) { return target; };\n(function readerHandoff() {"));
  assert.ok(members.body.endsWith("})();\n})();\n"));
  assert.equal(members.encoding, "identity");
  assert.deepEqual(await script({ OSAI_ROCKET_GUEST_ONLY: "true" }), { body: "served();", encoding: "gzip" });
  assert.equal((await script({}, "/public/reader.css")).body, "served();");
  assert.equal((await script({}, "/public/return.js", { status: 404 })).body, "served();");
});

async function served(path, { headers = {}, env = {}, body = "", type = "text/html; charset=utf-8" } = {}) {
  const sent = [];
  const ROCKET = { getByName: () => ({ fetch: async request => {
    sent.push(request);
    return new Response(body, { headers: { "Content-Type": type, "Content-Length": String(body.length) } });
  } }) };
  const response = await worker.fetch(new Request("https://chat.osaid.io" + path, { headers }),
    { ROCKET, OSAI_ROCKET_MEMBER_ACCESS: "open", ...env });
  return { response, text: await response.text(), sent: sent[0] };
}

test("members mode puts the start-up watch first in native pages, and serves it without the workspace", async () => {
  const page = "<!DOCTYPE html><html><head><title>Rocket</title><script src=\"/a.js?meteor_js_resource=true\"></script></head><body></body></html>";
  const native = await served("/home?loginCode=c", { headers: { "Sec-Fetch-Dest": "document", "Accept-Encoding": "gzip" }, body: page });
  const watch = '<script src="/osai-boot.js" referrerpolicy="no-referrer"></script>';
  const [head, body] = native.text.split("<body>");
  assert.equal(head, page.split("<body>")[0].replace("<head>",
    `<head><meta name="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">${watch}`));
  assert.match(body, /^<noscript><p [^>]+>Rocket\.Chat needs JavaScript[^<]+<a href="\/public\/"[^>]*>Read public channels<\/a><\/p><\/noscript><\/body>/);
  assert.equal(native.sent.headers.get("Accept-Encoding"), "identity");
  assert.equal(native.response.headers.get("Content-Length"), null);
  const withViewport = page.replace("<title>", '<meta name="viewport" content="width=device-width"><title>');
  assert.ok((await served("/channel/general", { headers: { Accept: "text/html" }, body: withViewport })).text
    .startsWith(withViewport.split("<body>")[0].replace("<head>", `<head>${watch}`)));
  for (const [path, options] of [
    ["/home", { headers: { "Sec-Fetch-Dest": "script" } }],
    ["/api/info", { headers: { "Sec-Fetch-Dest": "document" } }],
    ["/public/", { headers: { "Sec-Fetch-Dest": "document" } }],
    ["/home", { headers: { "Sec-Fetch-Dest": "document" }, type: "application/json" }],
    ["/home", { headers: { "Sec-Fetch-Dest": "document" }, env: { OSAI_ROCKET_BOOTSTRAP_TOKEN: "t".repeat(32) } }],
  ]) {
    const { text, response } = await served(path, { ...options, body: page });
    if (response.status === 200) assert.equal(text, page, path);
  }
  const boot = await served("/osai-boot.js");
  assert.equal(boot.sent, undefined);
  assert.ok(boot.text.includes("\n(function osaiBoot() {"));
  assert.equal(boot.response.headers.get("Content-Type"), "text/javascript; charset=utf-8");
  assert.equal((await served("/osai-boot.js", { env: { OSAI_ROCKET_GUEST_ONLY: "true" } })).response.status, 404);
});

test("the silent sign-in page shows a neutral status and no Sign in link", async () => {
  const page = '<title>Signing in</title><style>a{}</style><body><nav class="osai-bar"><a data-osai="signin">Sign in</a></nav>'
    + '<p id="osai-wait" role="status">Signing in…</p>';
  const { text } = await served("/auth/osai/login?return=x", { body: page });
  assert.equal(text, '<title>Opening Rocket.Chat</title><style>a{}.osai-bar a[data-osai="signin"]{visibility:hidden}</style>'
    + '<body><nav class="osai-bar"><a data-osai="signin">Sign in</a></nav><p id="osai-wait" role="status">Opening Rocket.Chat…</p>');
});

test("sign-in and sign-out never carry a login code or credential in their return page", async () => {
  const forwarded = async path => new URL((await served(path, { body: "" })).sent.url);
  const dirty = "https://chat.osaid.io/home?loginCode=c&x=1&rc_token=t#resumeToken=r";
  for (const route of ["/auth/osai/login", "/auth/osai/signin", "/auth/osai/signout"]) {
    const url = await forwarded(`${route}?${new URLSearchParams({ return: dirty, fragment: "browser" })}`);
    assert.equal(url.searchParams.get("return"), "https://chat.osaid.io/home?x=1", route);
    assert.equal(url.searchParams.get("fragment"), "browser");
  }
  const clean = "/auth/osai/signout?return=https%3A%2F%2Fchat.osaid.io%2Fchannel%2Fgeneral%3Fmsg%3Dm%23top";
  assert.equal((await forwarded(clean)).href, "https://chat.osaid.io" + clean);
  assert.equal((await forwarded("/channel/general?loginCode=c")).search, "?loginCode=c"); // only the sign-in routes
});

crypto.subtle.timingSafeEqual ??= (a, b) => a.length === b.length && a.every((byte, i) => byte === b[i]); // Workers-only
const sha = async value => Buffer.from(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value))).toString("hex");

test("members mode admits nobody without an explicit access setting, and only the acceptance cookie during acceptance", async () => {
  const soon = Math.floor(Date.now() / 1000) + 3600;
  const good = `acceptance ${await sha("tok-1")}@${soon},${await sha("tok-2")}@${soon}`;
  const forwarded = [];
  const ROCKET = { getByName: () => ({ fetch: async request => { forwarded.push(request); return new Response("rocket"); } }) };
  const ask = (access, cookie, extra = {}) => worker.fetch(new Request("https://chat.osaid.io/channel/general",
    { headers: { ...(cookie ? { Cookie: cookie } : {}), ...extra } }), { ROCKET, OSAI_ROCKET_MEMBER_ACCESS: access });
  const cases = [
    [undefined, "__Host-osai_accept=tok-1", 503], ["", "__Host-osai_accept=tok-1", 503], ["closed", "", 503],
    [`acceptance ${await sha("tok-1")}@${soon},${await sha("tok-1")}@${soon}`, "__Host-osai_accept=tok-1", 503],
    [`acceptance ${(await sha("tok-1")).toUpperCase()}@${soon}`, "__Host-osai_accept=tok-1", 503],
    [`acceptance ${await sha("tok-1")}@${soon + 2 * 86400}`, "__Host-osai_accept=tok-1", 503],
    [`acceptance ${await sha("tok-1")}@${soon - 7200}`, "__Host-osai_accept=tok-1", 503],
    [good, "", 503], [good, "__Host-osai_accept=nope", 503], [good, "__Host-osai_accept=", 503],
    [good, "__Host-osai_accept=tok-1; __Host-osai_accept=tok-1", 503],
    [good, "osai_accept=tok-1", 503], [good, "a=1; __Host-osai_accept=tok-2; rc_uid=u", 200],
    ["open", "", 200],
  ];
  for (const [access, cookie, status] of cases) {
    const response = await ask(access, cookie);
    assert.equal(response.status, status, `${access} / ${cookie}`);
    if (status === 503) assert.equal(response.headers.get("Cache-Control"), "no-store");
  }
  assert.equal((await ask(good, "", { Upgrade: "websocket" })).status, 503, "WebSockets too");
  assert.equal(forwarded.length, 2);
  assert.equal(forwarded[0].headers.get("Cookie"), "a=1; rc_uid=u", "stripped before forwarding");
  const only = await ask(good, "__Host-osai_accept=tok-1");
  assert.equal([only.status, forwarded[2].headers.has("Cookie")].join(), "200,false");
  assert.equal((await call("/public/", { env: { OSAI_ROCKET_GUEST_ONLY: "true" } })).reached, 1);
});

test("during the hold the Worker forwards nothing and reports state only from the hold's own RPC", { timeout: 5000 }, async () => {
  const requests = [
    new Request("https://chat.osaid.io/"), new Request("https://chat.osaid.io/public/"),
    new Request("https://chat.osaid.io/api/v1/login", { method: "POST", body: "{}" }),
    new Request("https://chat.osaid.io/websocket", { headers: { Upgrade: "websocket" } }),
  ];
  const stub = extra => {
    const seen = [];
    return { seen, ROCKET: { getByName: () => ({ fetch: async r => { seen.push(r); return new Response("forwarded"); }, ...extra }) } };
  };
  // A stand-in timer: pending until the hanging case, which expires it at once (no real 10 s timers left behind).
  const real = globalThis.scheduler, waits = [];
  let expire = false;
  globalThis.scheduler = { wait: ms => { waits.push(ms); return expire ? Promise.resolve() : new Promise(() => {}); } };
  try {
    for (const [name, extra, want] of [
      ["current hold object", { maintenanceStatus: async () => "stopped" }, "stopped"],
      ["running", { maintenanceStatus: async () => "running" }, "running"],
      ["earlier Worker version without the RPC", {}, "unavailable"],
      ["object still on the open or accepting version", { maintenanceStatus: async () => "unavailable" }, "unavailable"],
      ["RPC failure", { maintenanceStatus: async () => { throw new Error("gone"); } }, "unavailable"],
      ["unexpected answer", { maintenanceStatus: async () => "ok" }, "unavailable"],
    ]) {
      for (const mode of [{ OSAI_ROCKET_GUEST_ONLY: "true" }, { OSAI_ROCKET_MEMBER_ACCESS: "open" }]) {
        const { seen, ROCKET } = stub(extra);
        for (const request of requests) {
          const response = await worker.fetch(request.clone(), { ROCKET, OSAI_ROCKET_MAINTENANCE: "1", ...mode });
          assert.deepEqual([response.status, response.headers.get("Cache-Control"), response.headers.get("X-OSAI-Container")],
            [503, "no-store", want], `${name} ${request.method} ${new URL(request.url).pathname}`);
        }
        assert.equal(seen.length, 0, `${name}: nothing forwarded`);
      }
    }
    expire = true;
    const { seen, ROCKET } = stub({ maintenanceStatus: () => new Promise(() => {}) });
    const response = await worker.fetch(requests[1].clone(), { ROCKET, OSAI_ROCKET_MAINTENANCE: "1", OSAI_ROCKET_MEMBER_ACCESS: "open" });
    assert.deepEqual([response.status, response.headers.get("X-OSAI-Container"), seen.length], [503, "unavailable", 0], "RPC that never answers");
    assert.deepEqual(new Set(waits), new Set([10_000]), "bounded by 10 s");
  } finally { globalThis.scheduler = real; }
});

test("the hold's RPC holds only under the object's own maintenance setting", async () => {
  const open = workspace({ running: true, mode: "guest" });
  assert.equal(await open.restart().maintenanceStatus(), "unavailable");
  assert.deepEqual(open.calls, [], "no hold, start or signal from an object without the hold");
  const hold = workspace({ running: true, mode: "guest", env: { OSAI_ROCKET_GUEST_ONLY: "true", OSAI_ROCKET_MAINTENANCE: "1" } });
  const object = hold.restart();
  assert.equal(await object.maintenanceStatus(), "running");
  await object.stopping;
  hold.container.running = false;
  assert.equal(await object.maintenanceStatus(), "stopped");
  assert.deepEqual(hold.calls, ["signal 15"], "one graceful signal, nothing started");
});

// The Durable Object with a stand-in container and storage (one object per `restart`, sharing both).
function workspace({ running = false, mode, env = { OSAI_ROCKET_GUEST_ONLY: "true" }, failSignals = 0 } = {}) {
  const calls = [];
  const storage = new Map(mode ? [["started", mode.includes(" ") ? mode : `${mode} ${release_}`]] : []);
  let alarm = null;
  let release;
  const container = {
    running,
    images: { base: "image" },
    start: () => { calls.push("start"); container.running = true; },
    signal: n => { calls.push(`signal ${n}`); if (failSignals-- > 0) throw new Error("refused"); },
    destroy: () => calls.push("destroy"),
    monitor: () => new Promise(() => {}),
    setInactivityTimeout: async ms => { calls.push(`timeout ${ms / 60000}m`); },
    getTcpPort: () => ({ fetch: async request => {
      if (new URL(request.url ?? request).pathname === "/slow") await new Promise(done => { release = done; });
      return new Response("ok");
    } }),
  };
  const ctx = {
    container,
    storage: {
      get: async key => storage.get(key),
      put: async (key, value) => { storage.set(key, value); },
      setAlarm: async at => { alarm = at; },
      deleteAlarm: async () => { alarm = null; },
    },
  };
  const values = { ...env, ...Object.fromEntries(required.map(key => [key, "x"])) };
  const restart = () => new Rocket(ctx, values);
  const ask = (object, path = "/public/") => object.fetch(new Request("http://chat.osaid.io" + path));
  return { calls, storage, container, values, restart, ask, alarm: () => alarm, release: () => release?.() };
}
const release_ = source.match(/const imageRelease = "([^"]+)"/)[1];
const bindings = name => source.match(new RegExp(`const ${name} = \\[([^\\]]*)\\]`))[1].match(/"[A-Z_]+"/g).map(JSON.parse);
const required = [...bindings("required"), ...bindings("identityBindings")];

test("a started workspace records its mode and is renewed inside the 15-minute timeout, also after a restart", async () => {
  const w = workspace();
  assert.equal((await w.ask(w.restart())).status, 200);
  assert.equal(w.storage.get("started"), `guest ${release_}`);
  assert.ok(w.alarm() - Date.now() > 9 * 60000 && w.alarm() - Date.now() <= 10 * 60000);
  const object = w.restart();
  await object.alarm(); // a new object (deploy or eviction) answering the alarm: exit watch restored, then renewed
  assert.ok(object.run, "exit watch restored");
  await object.alarm(); // and the same object again: renewed explicitly each time
  assert.deepEqual(w.calls, ["start", "timeout 15m", "timeout 15m", "timeout 15m", "timeout 15m"], "nothing started");
  assert.ok(w.alarm() > Date.now());
});

test("an alarm never starts a workspace that stops while it checks", async () => {
  const w = workspace({ running: true, mode: "guest" });
  const object = w.restart();
  const get = object.ctx.storage.get;
  object.ctx.storage.get = async key => { w.container.running = false; return get(key); };
  await object.alarm();
  assert.deepEqual([w.calls, w.alarm(), object.run], [[], null, undefined]);
});

test("the hold clears a leftover renewal alarm when the workspace is already stopped", async () => {
  for (const via of ["alarm", "fetch"]) {
    const w = workspace({ mode: "guest", env: { OSAI_ROCKET_GUEST_ONLY: "true", OSAI_ROCKET_MAINTENANCE: "1" } });
    const object = w.restart();
    await object.ctx.storage.setAlarm(Date.now() + 1000);
    if (via === "alarm") await object.alarm();
    else assert.equal((await w.ask(object)).headers.get("X-OSAI-Container"), "stopped");
    await object.stopping;
    assert.deepEqual([w.alarm(), w.calls], [null, []], via);
  }
});

test("no renewal for a stopped workspace, a private bootstrap or another mode", async () => {
  const stopped = workspace({ mode: "guest" });
  await stopped.restart().alarm();
  assert.deepEqual([stopped.calls, stopped.alarm()], [[], null], "the next request starts it");
  const bootstrap = workspace({ env: { OSAI_ROCKET_BOOTSTRAP_TOKEN: "t".repeat(32), ADMIN_USERNAME: "a", ADMIN_NAME: "a", ADMIN_PASS: "p" } });
  await bootstrap.ask(bootstrap.restart(), "/api/info").catch(() => {});
  assert.equal(bootstrap.storage.get("started"), `bootstrap ${release_}`);
  assert.equal(bootstrap.alarm(), null, "never armed");
  await bootstrap.restart().alarm();
  assert.equal(bootstrap.alarm(), null);
  for (const mode of [undefined, "bootstrap", "members", "guest older-image"]) {
    const other = workspace({ running: true, mode });
    await other.restart().alarm();
    assert.equal(other.alarm(), null, String(mode));
    const response = await other.ask(other.restart());
    assert.deepEqual([response.status, response.headers.get("Cache-Control"), other.calls], [503, "no-store", []]);
  }
});

test("the maintenance hold starts and renews nothing and drains with one graceful signal", async () => {
  const w = workspace();
  const object = w.restart();
  const slow = w.ask(object, "/slow");
  await scheduler.wait(20);
  w.values.OSAI_ROCKET_MAINTENANCE = "1";
  const states = await Promise.all([w.ask(object), w.ask(object)]);
  assert.deepEqual(states.map(r => [r.status, r.headers.get("X-OSAI-Container"), r.headers.get("Retry-After")]),
    [[503, "running", "30"], [503, "running", "30"]]);
  await scheduler.wait(150);
  assert.ok(!w.calls.includes("signal 15"), "waits for the forward in flight");
  assert.equal(w.alarm(), null, "renewal stopped");
  w.release();
  assert.equal((await slow).status, 200);
  await object.stopping;
  await w.ask(object);
  await object.stopping;
  await object.alarm();
  assert.deepEqual(w.calls.filter(c => c.startsWith("signal")), ["signal 15"], "one signal, never repeated");
  w.container.running = false;
  assert.equal((await w.ask(object)).headers.get("X-OSAI-Container"), "stopped");
  assert.ok(!w.calls.includes("destroy") && w.calls.filter(c => c === "start").length === 1, "nothing started or forced");
});

test("a failed hold signal is reported and retried", async () => {
  const w = workspace({ running: true, mode: "guest", env: { OSAI_ROCKET_GUEST_ONLY: "true", OSAI_ROCKET_MAINTENANCE: "1" }, failSignals: 1 });
  const object = w.restart();
  await w.ask(object);
  await object.stopping;
  assert.equal((await w.ask(object)).headers.get("X-OSAI-Container"), "stop-failed");
  await object.stopping;
  assert.deepEqual(w.calls, ["signal 15", "signal 15"]);
});
