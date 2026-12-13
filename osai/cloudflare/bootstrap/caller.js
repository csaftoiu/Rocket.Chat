export default {
  async fetch(request, env) {
    const source = new URL(request.url);
    if (source.hostname !== "127.0.0.1" || !["GET", "POST"].includes(request.method)) {
      return new Response(null, { status: 404 });
    }
    const headers = new Headers();
    for (const name of ["Content-Type", "X-OSAI-Rocket-Bootstrap", "X-User-Id", "X-Auth-Token", "X-2FA-Method", "X-2FA-Code"]) {
      const value = request.headers.get(name);
      if (value) headers.set(name, value);
    }
    if (!headers.has("X-OSAI-Rocket-Bootstrap")) return new Response(null, { status: 404 });
    const target = new URL("https://chat.osaid.io");
    target.pathname = source.pathname;
    target.search = source.search;
    return env.ROCKET_SERVICE.fetch(new Request(target, { method: request.method, body: request.body, duplex: "half", headers, redirect: "manual" }));
  },
};
