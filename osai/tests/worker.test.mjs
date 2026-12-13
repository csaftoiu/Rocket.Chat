// The Worker and its Durable Object with stand-ins (no container): node --test osai/tests/worker.test.mjs
import assert from "node:assert/strict";
import { readFile, writeFile, mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

// worker.js imports the Workers runtime; a stub base class is enough for its default fetch handler.
const source = (await readFile(new URL("../cloudflare/worker.js", import.meta.url), "utf8"))
  .replace('import { DurableObject } from "cloudflare:workers";',
    "class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }");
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
  // The hold's answer stays reachable; guest-only and bootstrap modes keep their own gates.
  const maintenance = await worker.fetch(new Request("https://chat.osaid.io/public/"), { ROCKET, OSAI_ROCKET_MAINTENANCE: "1" });
  assert.equal([maintenance.status, forwarded.length].join(), "200,4");
  assert.equal((await call("/public/", { env: { OSAI_ROCKET_GUEST_ONLY: "true" } })).reached, 1);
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
