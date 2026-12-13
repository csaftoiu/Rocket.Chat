import { DurableObject } from "cloudflare:workers";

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

const startupStages = new Map([
  [20, "runtime-config"], [21, "access-launch"], [22, "mongo-timeout"],
  [23, "mongo-preflight"], [24, "mongo-topology"], [25, "access-exit"],
  [26, "child-launch"], [27, "rocket-exit"], [28, "reader-exit"],
  [29, "proxy-exit"], [30, "adapter-exit"], [31, "connections-exit"],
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
const imageRelease = "rocket-8.9.2+osai-guest.1";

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

  async fetch(request) {
    const container = this.ctx.container;
    if (this.env.OSAI_ROCKET_MAINTENANCE === "1") {
      const state = container.running ? (this.stopFailed ? "stop-failed" : "running") : "stopped";
      void this.hold(); // also clears a leftover renewal alarm when already stopped
      return held(state, "Rocket.Chat is paused for maintenance");
    }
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
    const token = env.OSAI_ROCKET_BOOTSTRAP_TOKEN;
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
    const forwarded = new Request(request);
    forwarded.headers.delete(bootstrapHeader);
    forwarded.headers.set("X-Forwarded-Host", origin);
    forwarded.headers.delete("X-Forwarded-For");
    const client = request.headers.get("CF-Connecting-IP");
    if (client) forwarded.headers.set("X-Forwarded-For", client);
    return env.ROCKET.getByName("workspace").fetch(forwarded);
  },
};
