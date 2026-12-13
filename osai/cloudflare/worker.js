import { DurableObject } from "cloudflare:workers";
import { readerHandoff } from "../public-reader/handoff.js";
import { osaiBoot } from "./boot.js";

const port = 8080;
const origin = "chat.osaid.io";
const required = [
  "MONGO_URL", "OSAI_READER_MONGO_URL",
  "OSAI_UPLOAD_BUCKET", "OSAI_UPLOAD_ENDPOINT", "OSAI_UPLOAD_REGION",
  "OSAI_UPLOAD_ACCESS_KEY", "OSAI_UPLOAD_SECRET_KEY",
  "OSAI_READER_UPLOAD_ACCESS_KEY", "OSAI_READER_UPLOAD_SECRET_KEY",
  "OSAI_MONGO_TLS_CA_PEM", "OSAI_ROCKET_MONGO_TLS_CLIENT_PEM",
  "OSAI_READER_MONGO_TLS_CLIENT_PEM",
  "OSAI_MONGO_ACCESS_HOSTNAME", "OSAI_MONGO_ACCESS_CLIENT_ID", "OSAI_MONGO_ACCESS_CLIENT_SECRET",
];

const identityBindings = ["OSAI_SSO_CLIENT_ID", "OSAI_SSO_CLIENT_SECRET"];

const readerChannel = /^\/public\/channels\/[A-Za-z0-9_.-]+(?:\/threads\/[A-Za-z0-9_.-]+|\/files\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)?$/;

const guestPaths = new Set([
  "/public", "/public/", "/public/reader.css", "/public/return.js",
  "/osai-theme/public-sans-latin-wght-normal.woff2", "/osai-theme/source-serif-4-latin-opsz-normal.woff2",
]);

function guestAllowed(request, pathname) {
  return ["GET", "HEAD"].includes(request.method) && !request.headers.has("Upgrade")
    && (guestPaths.has(pathname) || readerChannel.test(pathname));
}

function bareRoot(request, url) {
  return url.pathname === "/" && !url.search && ["GET", "HEAD"].includes(request.method)
    && !request.headers.has("Upgrade");
}

// A browser with any sign-in state: the shared hint, a provider gate or a pending sign-in trip, or a Rocket.Chat
// session. Only a browser with none of them is an anonymous visitor.
const signInCookies = new Set(["osai_s", "__Host-osai_gate", "__Host-osai_pending", "rc_token", "rc_uid"]);

function signInState(request) {
  return (request.headers.get("Cookie") ?? "").split(";").some(part => {
    const [name, ...value] = part.trim().split("=");
    return signInCookies.has(name) && value.join("=") !== "";
  });
}

const bootstrapHeader = "X-OSAI-Rocket-Bootstrap";
const bootstrapPaths = new Set([
  "GET /api/info",
  "POST /api/v1/login", "POST /api/v1/logout",
  "GET /api/v1/users.info", "POST /api/v1/users.create", "POST /api/v1/users.update",
  "GET /api/v1/roles.getUsersInRole",
  "GET /api/v1/permissions.listAll", "POST /api/v1/permissions.update",
]);

async function bootstrapAllowed(request, pathname, token) {
  const submitted = request.headers.get(bootstrapHeader);
  if (!submitted || token.length < 32 || !bootstrapPaths.has(request.method + " " + pathname)) return false;
  const encoder = new TextEncoder();
  const [expected, received] = await Promise.all(
    [token, submitted].map(value => crypto.subtle.digest("SHA-256", encoder.encode(value)))
  );
  return crypto.subtle.timingSafeEqual(expected, received);
}

// Members mode states its access explicitly (README "Private acceptance"): OSAI_ROCKET_MEMBER_ACCESS is "open" for
// the release, or "acceptance <sha256 hex>@<expiry, unix seconds>[,…]" for operator-only acceptance: then every
// request needs exactly one __Host-osai_accept cookie whose SHA-256 is a listed, unexpired digest. Missing, malformed
// or duplicated configuration admits nobody.
const acceptCookie = "__Host-osai_accept";
const acceptanceEntry = /^([0-9a-f]{64})@([0-9]{10})$/;
const acceptanceMaxLife = 24 * 60 * 60;

function memberAccess(value, now = Date.now() / 1000) {
  if (value === "open") return "open";
  const [kind, list, ...rest] = (value ?? "").split(" ");
  if (kind !== "acceptance" || !list || rest.length) return null;
  const digests = [];
  for (const entry of list.split(",")) {
    const [, digest, expiry] = entry.match(acceptanceEntry) ?? [];
    if (!digest || digests.some(d => d.digest === digest) || +expiry > now + acceptanceMaxLife) return null;
    digests.push({ digest, expiry: +expiry });
  }
  return digests;
}

// The Cookie header without the acceptance cookie, and that cookie's values.
function splitAcceptCookie(header) {
  const values = [];
  const rest = (header ?? "").split(";").filter(part => {
    const [name, ...value] = part.trim().split("=");
    if (name !== acceptCookie) return true;
    values.push(value.join("="));
    return false;
  });
  return { values, rest: rest.map(part => part.trim()).filter(Boolean).join("; ") };
}

async function accepted(values, digests, now = Date.now() / 1000) {
  if (values.length !== 1 || !values[0]) return false;
  const hex = [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(values[0])))]
    .map(byte => byte.toString(16).padStart(2, "0")).join("");
  const encoder = new TextEncoder();
  let match = false;
  for (const { digest, expiry } of digests) {
    match = crypto.subtle.timingSafeEqual(encoder.encode(hex), encoder.encode(digest)) && expiry > now || match;
  }
  return match;
}

const startupStages = new Map([
  [20, "runtime-config"], [21, "access-launch"], [22, "mongo-timeout"],
  [23, "mongo-preflight"], [24, "mongo-topology"], [25, "access-exit"],
  [26, "child-launch"], [27, "rocket-exit"], [28, "reader-exit"],
  [29, "proxy-exit"], [30, "adapter-exit"], [31, "connections-exit"],
  [32, "admin-preflight"],
]);

// Reader pages need only the reader; Rocket.Chat's own routes need Rocket.Chat and, with sign-in on, its first
// profile feed read (the adapter's gate can then end sessions). A cold guest read therefore never waits for
// Rocket.Chat's own startup.
function probesFor(pathname, guestOnly) {
  if (pathname === "/public" || pathname.startsWith("/public/") || pathname.startsWith("/osai-theme/")) {
    return ["/public/reader.css"];
  }
  return guestOnly ? ["/api/info"] : ["/api/info", "/auth/osai/ready"];
}

// The one workspace stays warm: a running container stops 15 minutes after its Durable Object goes inactive, and
// the object's own alarm wakes it every 10 minutes while the workspace runs in the mode and release this Worker
// serves. The private bootstrap is never renewed. OSAI_ROCKET_MAINTENANCE=1 holds it (README "Maintenance hold").
const inactivityTimeout = 15 * 60 * 1000;
const renewEvery = 10 * 60 * 1000;
// Change whenever the container image changes (Rocket.Chat, the osai/ layer or the Dockerfile).
const imageRelease = "rocket-8.9.2+osai-sso.3";

function modeOf(env) {
  if (env.OSAI_ROCKET_GUEST_ONLY === "true") return "guest";
  return env.OSAI_ROCKET_BOOTSTRAP_TOKEN !== undefined ? "bootstrap" : "members";
}

const runAs = env => `${modeOf(env)} ${imageRelease}`;

function held(state, why) {
  return new Response(why, {
    status: 503,
    headers: { "Cache-Control": "no-store", "Retry-After": "30", ...(state ? { "X-OSAI-Container": state } : {}) },
  });
}

export class Rocket extends DurableObject {
  inflight = 0;
  signalled = false;
  stopFailed = false;

  // The mode and release the running workspace was started as (only this object writes it; read once per object).
  async started() {
    if (!("startedAs" in this)) this.startedAs = await this.ctx.storage.get("started");
    return this.startedAs;
  }

  // Maintenance: admit nothing, start nothing, renew nothing; once this object's forwards have their response
  // headers, ask the workspace once to exit (SIGTERM: the launcher stops its children). Never killed or destroyed.
  hold() {
    this.stopping ??= (async () => {
      try {
        this.stopFailed = false;
        await this.ctx.storage.deleteAlarm();
        while (this.inflight > 0) await scheduler.wait(100);
        const container = this.ctx.container;
        if (this.signalled || !container.running) return;
        container.signal(15);
        this.signalled = true;
        console.log("Rocket.Chat workspace asked to exit (SIGTERM)");
      } catch (error) {
        this.stopFailed = true;
        console.error("Rocket.Chat hold could not signal the workspace", String(error));
      }
    })().finally(() => { this.stopping = undefined; });
    return this.stopping;
  }

  // Renewal only: never a path that can start a container. A stopped workspace (idle, exit, hold) is started, with
  // its renewal, by the next request.
  async alarm() {
    if (this.env.OSAI_ROCKET_MAINTENANCE === "1") return this.hold();
    const container = this.ctx.container;
    if (!container.running) return;
    if (modeOf(this.env) === "bootstrap" || (await this.started()) !== runAs(this.env)) return;
    if (!container.running) return;
    // After a restart (deploy, eviction) the object has no exit watch, and Cloudflare dropped its inactivity timeout.
    if (!this.run) this.watch(this.newRun());
    await container.setInactivityTimeout(inactivityTimeout);
    await this.ctx.storage.setAlarm(Date.now() + renewEvery);
  }

  newRun() {
    this.run = { stage: "runtime-config", exited: false, ready: new Map(), guestOnly: modeOf(this.env) === "guest" };
    return this.run;
  }

  launch() {
    const container = this.ctx.container;
    const run = this.newRun();
    const guestOnly = run.guestOnly;
    if (!container.running) {
      const env = {};
      if (guestOnly) env.OSAI_ROCKET_GUEST_ONLY = "true";
      for (const key of (guestOnly ? required : [...required, ...identityBindings])) {
        const value = this.env[key];
        if (typeof value !== "string" || !value) throw new Error("Missing Rocket service binding");
        env[key] = value;
      }
      if (!guestOnly && this.env.OSAI_ROCKET_BOOTSTRAP_TOKEN !== undefined) {
        for (const key of ["ADMIN_USERNAME", "ADMIN_NAME", "ADMIN_PASS"]) {
          const value = this.env[key];
          if (typeof value !== "string" || !value) throw new Error("Missing Rocket bootstrap binding");
          env[key] = value;
        }
        env.OSAI_ROCKET_PRIVATE_BOOTSTRAP = "true";
      }
      run.stage = "container-launch";
      // Recorded before the start (the object's output waits for the write); renewal begins with the workspace.
      this.startedAs = runAs(this.env);
      void this.ctx.storage.put("started", this.startedAs);
      if (modeOf(this.env) !== "bootstrap") void this.ctx.storage.setAlarm(Date.now() + renewEvery);
      this.signalled = false;
      container.start({ image: container.images.base, instance: "standard-1", env, enableInternet: true });
    }
    return this.watch(run);
  }

  // The exit watch and inactivity timeout of the running workspace (starts nothing).
  watch(run) {
    const container = this.ctx.container;
    run.stage = "readiness-timeout";
    const exited = stage => {
      run.exited = true;
      run.stage = stage;
      if (this.run === run) this.run = undefined;
    };
    void container.monitor().then(
      () => exited("container-exit"),
      error => exited(startupStages.get(error?.exitCode) ?? "container-exit"),
    );
    run.timeout = container.setInactivityTimeout(inactivityTimeout);
    return run;
  }

  async probe(run, paths) {
    await run.timeout;
    const edge = this.ctx.container.getTcpPort(port);
    const deadline = Date.now() + 90_000;
    const pending = new Set(paths);
    while (!run.exited) {
      const remaining = deadline - Date.now();
      if (remaining <= 0) break;
      for (const path of pending) {
        try {
          const ready = await edge.fetch("http://container" + path, {
            headers: { "X-Forwarded-Host": origin },
            signal: AbortSignal.timeout(Math.min(1000, remaining)),
          });
          void ready.body?.cancel().catch(() => {});
          if (ready.ok) pending.delete(path);
        } catch {
          // Only the readiness request is retried.
        }
      }
      if (!pending.size) return;
      const pause = Math.min(500, deadline - Date.now());
      if (!run.exited && pause > 0) await scheduler.wait(pause);
    }
    throw new Error("Rocket startup timeout");
  }

  // The hold's only entry from the Worker (RPC, no arguments, no client request): this object applies the hold only
  // under its own maintenance setting, so an object still running an earlier Worker version proves nothing.
  async maintenanceStatus() {
    if (this.env.OSAI_ROCKET_MAINTENANCE !== "1") return "unavailable";
    const container = this.ctx.container;
    const state = container.running ? (this.stopFailed ? "stop-failed" : "running") : "stopped";
    void this.hold(); // also clears a leftover renewal alarm when already stopped
    return state;
  }

  async fetch(request) {
    if (this.env.OSAI_ROCKET_MAINTENANCE === "1") {
      return held(await this.maintenanceStatus(), "Rocket.Chat is paused for maintenance");
    }
    const container = this.ctx.container;
    // A workspace started in another mode or release (or before they were recorded) is neither served nor renewed:
    // it needs a hold first, so a private bootstrap or an older image never carries over.
    if (container.running && (await this.started()) !== runAs(this.env)) {
      console.error("Rocket.Chat mismatch: hold required", { started: this.startedAs ?? null, worker: runAs(this.env) });
      return held(null, "Rocket.Chat is unavailable");
    }
    let run = this.run;
    this.inflight++; // admitted: a hold signals only once these have their response headers
    try {
      if (!run || !container.running) run = this.launch();
      const paths = probesFor(new URL(request.url).pathname, run.guestOnly);
      const key = paths.join(" ");
      if (!run.ready.has(key)) {
        run.ready.set(key, this.probe(run, paths).catch(error => { run.ready.delete(key); throw error; }));
      }
      await run.ready.get(key);
      const url = new URL(request.url);
      url.protocol = "http:";
      url.host = "container";
      const forwarded = new Request(url, request);
      forwarded.headers.delete("host");
      return await container.getTcpPort(port).fetch(forwarded);
    } catch {
      return new Response("Rocket.Chat is unavailable", {
        status: 503,
        headers: {
          "Cache-Control": "no-store",
          "X-OSAI-Rocket-Startup": run?.stage ?? "proxy-request",
        },
      });
    } finally {
      this.inflight--;
    }
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== origin) return new Response(null, { status: 404 });
    if (env.OSAI_ROCKET_MAINTENANCE === "1") {
      // No client request is ever forwarded during a hold (an object may still run the previous Worker version for
      // minutes after a deploy). Its state comes only from the hold's own RPC; anything else is "unavailable".
      let state = "unavailable";
      try {
        const reply = await Promise.race([env.ROCKET.getByName("workspace").maintenanceStatus(), scheduler.wait(10_000)]);
        if (["running", "stopped", "stop-failed"].includes(reply)) state = reply;
      } catch (error) {
        console.error("Rocket.Chat hold status unavailable", String(error));
      }
      return held(state, "Rocket.Chat is paused for maintenance");
    }
    const token = env.OSAI_ROCKET_BOOTSTRAP_TOKEN;
    const cookies = splitAcceptCookie(request.headers.get("Cookie"));
    if (modeOf(env) === "members") {
      // Before anything reaches the workspace, WebSockets included.
      const access = memberAccess(env.OSAI_ROCKET_MEMBER_ACCESS);
      if (access === null) console.error("Rocket.Chat member access misconfigured: admitting nobody");
      if (access !== "open" && !(access && await accepted(cookies.values, access))) {
        return held(null, "Rocket.Chat is paused for maintenance");
      }
    }
    if (env.OSAI_ROCKET_GUEST_ONLY === "true") {
      if (bareRoot(request, url)) return Response.redirect(new URL("/public/", url), 302);
      if (!guestAllowed(request, url.pathname)) return new Response(null, { status: 404 });
    } else if (token !== undefined) {
      if (!await bootstrapAllowed(request, url.pathname, token)) {
        return new Response(null, { status: 404, headers: { "Cache-Control": "no-store" } });
      }
    } else if (bareRoot(request, url) && !signInState(request)) {
      // The anonymous visitor's "Rocket.Chat" link: the public reader, as the gate would answer, without waiting
      // for Rocket.Chat's own cold start.
      return new Response(null, { status: 302, headers: { "Location": "/public/", "Cache-Control": "no-store" } });
    }
    const members = modeOf(env) === "members";
    if (members && url.pathname === bootPath && ["GET", "HEAD"].includes(request.method)) {
      return new Response(request.method === "GET" ? bootScript : null, { headers: {
        "Content-Type": "text/javascript; charset=utf-8", "Cache-Control": "public, max-age=300",
        "X-Content-Type-Options": "nosniff",
      } });
    }
    const forwarded = new Request(members ? withoutCredentialReturn(url) : url, request);
    forwarded.headers.delete(bootstrapHeader);
    if (cookies.values.length) {
      if (cookies.rest) forwarded.headers.set("Cookie", cookies.rest);
      else forwarded.headers.delete("Cookie");
    }
    forwarded.headers.set("X-Forwarded-Host", origin);
    forwarded.headers.delete("X-Forwarded-For");
    const client = request.headers.get("CF-Connecting-IP");
    if (client) forwarded.headers.set("X-Forwarded-For", client);
    const kind = members ? pageKind(request, url) : null;
    if (kind) forwarded.headers.set("Accept-Encoding", "identity");
    const response = await env.ROCKET.getByName("workspace").fetch(forwarded);
    const html = (response.headers.get("Content-Type") ?? "").startsWith("text/html");
    if (!kind || response.status !== 200 || (kind !== "reader") !== html) return response;
    const headers = new Headers(response.headers);
    // A changed body: the image's validators would describe the original.
    for (const name of ["Content-Length", "Content-Encoding", "ETag", "Last-Modified"]) headers.delete(name);
    return new Response(rewrites[kind](await response.text()), { status: 200, headers });
  },
};

// Members mode, without a new workspace image: what the Worker adds to the image's own answers.
// - Every native page: the start-up watch (boot.js) first in <head>, a mobile viewport (Rocket.Chat's own, which its
//   app adds only once started) where the page has none, and a visible notice when JavaScript is off.
// - The adapter's silent sign-in page: a neutral status and no Sign in link while it passes.
// - The public reader's page script: the handoff into the signed-in app (public-reader/handoff.js).
// - The sign-in, sign-out and silent sign-in routes: never a credential in the page they return to (below).
// Browser code is written as functions and served as their source. The bundler may wrap inner functions in its
// __name() helper (keep_names), which exists only in the Worker: each served copy brings a no-op one.
const served = fn => `(function () {\nvar __name = function (target) { return target; };\n(${fn})();\n})();\n`;
const bootPath = "/osai-boot.js";
const bootScript = served(osaiBoot);
const viewport = '<meta name="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">';
const noscript = '<noscript><p style="position:fixed;z-index:20;left:0;right:0;top:calc(var(--osai-bar-h, 45px) + 1.5rem);'
  + 'margin:0 auto;width:min(28rem,calc(100vw - 2rem));padding:1rem 1.25rem;box-sizing:border-box;background:#fff;'
  + 'color:#14213d;border:1px solid rgba(0,0,0,.15);border-radius:8px;font:400 .9rem/1.5 system-ui,sans-serif">'
  + 'Rocket.Chat needs JavaScript, which is turned off in this browser. '
  + '<a href="/public/" style="color:inherit;font-weight:600">Read public channels</a></p></noscript>';
const notNative = /^\/(?:auth|oauth|_oauth|api|sockjs|websocket|__meteor__|file-upload|avatar|public|osai-theme)(?:[/?#]|$)/i;

function pageKind(request, url) {
  if (request.method !== "GET" || request.headers.has("Upgrade")) return null;
  if (url.pathname === "/public/return.js") return "reader";
  if (url.pathname === "/auth/osai/login") return "signin";
  const dest = request.headers.get("Sec-Fetch-Dest");
  const page = dest ? dest === "document" : (request.headers.get("Accept") ?? "").includes("text/html");
  return page && !notNative.test(url.pathname) ? "native" : null;
}

const rewrites = {
  native(html) {
    const head = /<head(?:\s[^>]*)?>/i.exec(html);
    const body = /<body(?:\s[^>]*)?>/i.exec(html);
    if (!head || !body || body.index < head.index) return html;
    const atHead = head.index + head[0].length;
    const atBody = body.index + body[0].length;
    const added = (/<meta[^>]+name=["']?viewport/i.test(html) ? "" : viewport)
      + `<script src="${bootPath}" referrerpolicy="no-referrer"></script>`;
    return html.slice(0, atHead) + added + html.slice(atHead, atBody) + noscript + html.slice(atBody);
  },
  signin: html => html
    .replace("<title>Signing in</title>", "<title>Opening Rocket.Chat</title>")
    .replace('role="status">Signing in…</p>', 'role="status">Opening Rocket.Chat…</p>')
    .replace("</style>", '.osai-bar a[data-osai="signin"]{visibility:hidden}</style>'),
  reader: script => `${script}\n${served(readerHandoff)}`,
};

// The page a sign-in or sign-out returns to travels on to the shared sign-in (another origin) and into this tab's
// storage: a login code or session credential in it (a page left from Rocket.Chat's OAuth landing) is dropped here.
const returnRoutes = new Set(["/auth/osai/login", "/auth/osai/signin", "/auth/osai/signout"]);
const credentialName = /^(?:loginCode|loginClient|resumeToken|rc_token|rc_uid)$/i;
const credentialFragment = /[#&?](?:loginCode|loginClient|resumeToken|rc_token|rc_uid)=/i;

function withoutCredentialReturn(url) {
  if (!returnRoutes.has(url.pathname) || !url.searchParams.has("return")) return url;
  let target;
  try {
    target = new URL(url.searchParams.get("return"));
  } catch {
    return url; // not an absolute address: the adapter refuses it
  }
  const names = [...target.searchParams.keys()].filter(name => credentialName.test(name));
  const fragment = credentialFragment.test(target.hash);
  if (!names.length && !fragment) return url;
  names.forEach(name => target.searchParams.delete(name));
  if (fragment) target.hash = "";
  const clean = new URL(url);
  clean.searchParams.set("return", target.href);
  return clean;
}
