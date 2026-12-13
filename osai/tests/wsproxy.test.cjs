'use strict';
// Run inside the built image: node --test /opt/osai/tests/wsproxy.test.cjs (needs /opt/osai/wsproxy/node_modules).
const assert = require('node:assert');
const crypto = require('node:crypto');
const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const test = require('node:test');

const listen = (server) => new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve(server.address().port)));
const free = async () => { const s = net.createServer(); const port = await listen(s); s.close(); return port; };

function upgrade(port, gate) {
  return new Promise((resolve, reject) => {
    const socket = net.connect(port, '127.0.0.1', () => socket.write(
      'GET /websocket HTTP/1.1\r\nHost: chat.osaid.test\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n'
      + `Cookie: __Host-osai_gate=${gate}\r\n\r\n`));
    socket.once('data', (data) => (data.toString().startsWith('HTTP/1.1 101') ? resolve(socket) : reject(new Error(String(data)))));
    socket.once('error', reject);
  });
}

test('an ended login closes only its own connections', async () => {
  const rocket = http.createServer();
  rocket.on('upgrade', (_request, socket) => socket.write('HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n'));
  const backend = await listen(rocket);
  const [front, control] = [await free(), await free()];
  Object.assign(process.env, {
    OSAI_ROCKET_BACKEND_URL: `http://127.0.0.1:${backend}`,
    OSAI_ROCKET_WSPROXY_PORT: String(front), OSAI_ROCKET_WSPROXY_CONTROL_PORT: String(control),
  });
  require(path.join(process.env.OSAI_WSPROXY_DIR || '/opt/osai/wsproxy', 'proxy.cjs'));
  await new Promise((resolve) => setTimeout(resolve, 200));

  const ended = await upgrade(front, 'gate-a');
  const other = await upgrade(front, 'gate-b');
  const closed = new Promise((resolve) => ended.once('close', resolve));
  const digest = crypto.createHash('sha256').update('gate-a').digest('hex');
  const response = await fetch(`http://127.0.0.1:${control}/close`, { method: 'POST', body: JSON.stringify([digest]) });
  assert.deepStrictEqual(await response.json(), { closed: 1 });
  await closed;
  assert.strictEqual(other.destroyed, false);
  other.destroy();
  process.exit(0);
});
