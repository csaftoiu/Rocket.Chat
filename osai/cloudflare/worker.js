import { DurableObject } from "cloudflare:workers";

const port = 8080;
const origin = "chat.osaid.io";
const required = [
  "MONGO_URL", "OSAI_READER_MONGO_URL", "OSAI_ADAPTER_MONGO_URL",
  "OSAI_ROCKET_CLIENT_ID", "OSAI_ROCKET_CLIENT_SECRET", "OSAI_SSO_CLIENT_ID", "OSAI_SSO_CLIENT_SECRET",
  "OSAI_ROCKET_SYNC_USER", "OSAI_ROCKET_SYNC_PASSWORD",
  "OSAI_UPLOAD_BUCKET", "OSAI_UPLOAD_ENDPOINT", "OSAI_UPLOAD_REGION",
  "OSAI_UPLOAD_ACCESS_KEY", "OSAI_UPLOAD_SECRET_KEY",
  "OSAI_READER_UPLOAD_ACCESS_KEY", "OSAI_READER_UPLOAD_SECRET_KEY",
];

export class Rocket extends DurableObject {
  async ready() {
    const container = this.ctx.container;
    if (!container.running) {
      const env = {};
      for (const key of required) {
        const value = this.env[key];
        if (typeof value !== "string" || !value) throw new Error("Missing Rocket service binding");
        env[key] = value;
      }
      container.start({ image: container.images.base, instance: "standard-1", env, enableInternet: true });
    }
    await container.setInactivityTimeout(15 * 60 * 1000);
    const edge = container.getTcpPort(port);
    for (let attempt = 0; attempt < 110; attempt++) {
      try {
        const ready = await edge.fetch("http://container/api/info", { headers: { "X-Forwarded-Host": origin }, signal: AbortSignal.timeout(1000) });
        await ready.body?.cancel();
        if (ready.ok) return;
      } catch {
        // Only the readiness request is retried.
      }
      await scheduler.wait(500);
    }
    throw new Error("Rocket startup timeout");
  }

  async fetch(request) {
    try {
      if (!this.ctx.container.running || this.starting) {
        this.starting ??= this.ready().finally(() => { this.starting = undefined; });
        await this.starting;
      }
      const url = new URL(request.url);
      url.protocol = "http:";
      url.host = "container";
      const forwarded = new Request(url, request);
      forwarded.headers.delete("host");
      return await this.ctx.container.getTcpPort(port).fetch(forwarded);
    } catch {
      return new Response("Rocket.Chat is unavailable", { status: 503, headers: { "Cache-Control": "no-store" } });
    }
  }
}

export default {
  fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== origin) return new Response(null, { status: 404 });
    const forwarded = new Request(request);
    forwarded.headers.set("X-Forwarded-Host", origin);
    forwarded.headers.delete("X-Forwarded-For");
    const client = request.headers.get("CF-Connecting-IP");
    if (client) forwarded.headers.set("X-Forwarded-For", client);
    return env.ROCKET.getByName("workspace").fetch(forwarded);
  },
};
