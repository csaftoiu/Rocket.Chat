'use strict';
// Rocket.Chat's long-lived connections (WebSocket and SockJS streams), after nginx's gate check, through the standard
// http-proxy library. Each connection is filed under the provider login (gate) it was opened with, so that when the
// adapter reports a login ended only that login's connections close; no connection outlives a login's maximum life.
// Nothing inside a connection is read.
const crypto = require('node:crypto');
const http = require('node:http');
const httpProxy = require('http-proxy');

const target = process.env.OSAI_ROCKET_BACKEND_URL || 'http://127.0.0.1:3000';
const MAX_LIFE_MS = 24 * 3600 * 1000; // a gate's maximum life (oauth_adapter.GATE_SECONDS)
const byGate = new Map(); // sha256(gate cookie) -> Set of client sockets

const gateOf = (request) => {
  const match = /(?:^|;\s*)__Host-osai_gate=([^;\s]+)/.exec(request.headers.cookie || '');
  return match && crypto.createHash('sha256').update(match[1]).digest('hex');
};

function track(request, socket) {
  const gate = gateOf(request);
  if (!gate) return false;
  let open = byGate.get(gate);
  if (!open) byGate.set(gate, (open = new Set()));
  open.add(socket);
  const timer = setTimeout(() => socket.destroy(), MAX_LIFE_MS);
  socket.once('close', () => {
    clearTimeout(timer);
    open.delete(socket);
    if (!open.size && byGate.get(gate) === open) byGate.delete(gate);
  });
  return true;
}

const proxy = httpProxy.createProxyServer({ target, ws: true });
proxy.on('error', (_error, _request, outgoing) => outgoing?.destroy?.());

const front = http.createServer((request, response) => {
  if (!track(request, request.socket)) {
    response.writeHead(401, { 'Cache-Control': 'no-store' }).end();
    return;
  }
  proxy.web(request, response);
});
front.on('upgrade', (request, socket, head) => {
  if (track(request, socket)) proxy.ws(request, socket, head);
  else socket.destroy();
});
front.listen(Number(process.env.OSAI_ROCKET_WSPROXY_PORT), '127.0.0.1');

// Loopback only and never routed by nginx: the adapter's notice that these logins ended.
const control = http.createServer((request, response) => {
  if (request.method !== 'POST' || request.url !== '/close') {
    response.writeHead(404).end();
    return;
  }
  let body = '';
  request.setEncoding('utf8');
  request.on('data', (chunk) => { body += chunk; if (body.length > 1 << 20) request.destroy(); });
  request.on('end', () => {
    let closed = 0;
    try {
      for (const gate of JSON.parse(body)) {
        for (const socket of byGate.get(gate) || []) {
          socket.destroy();
          closed += 1;
        }
      }
    } catch {
      response.writeHead(400).end();
      return;
    }
    response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ closed }));
  });
});
control.listen(Number(process.env.OSAI_ROCKET_WSPROXY_CONTROL_PORT), '127.0.0.1');
