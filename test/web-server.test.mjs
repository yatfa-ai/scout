// Pins the HTTP contract of web/server.mjs. Runner is the built-in node:test, zero new
// dependencies.
//
// DB-free by design: the server starts as a child process with a dummy DATABASE_URL
// on an ephemeral port, and any route that reaches Postgres deterministically
// answers 500 JSON in all three worlds: no database, a database without the schema, and an intact
// database (pg rejects a non-integer bigint bind).

import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const serverPath = path.join(testDir, '..', 'web', 'server.mjs');
const UNKNOWN_ROUTE_ENVELOPE = { error: 'no such route' };

let child;
let baseUrl;

// Wait for the startup line "scout: http://127.0.0.1:<port>"; fail if the process
// died earlier (e.g. EADDRINUSE), in which case the caller retries once.
function boot(port) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [serverPath], {
      env: { ...process.env, PORT: String(port), DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let out = '';
    let settled = false;
    const fail = err => {
      if (settled) return;
      settled = true;
      c.kill();
      reject(err);
    };
    const timer = setTimeout(
      () => fail(new Error(`web/server.mjs did not print the startup line within 10s:\n${out}`)),
      10_000,
    );
    c.stdout.on('data', d => {
      out += d;
      if (settled) return;
      if (out.includes(`http://127.0.0.1:${port}`)) {
        settled = true;
        clearTimeout(timer);
        resolve(c);
      }
    });
    c.stderr.on('data', d => { out += d; });
    c.on('exit', (code, signal) =>
      fail(new Error(`web/server.mjs exited before the startup line (code=${code}, signal=${signal}):\n${out}`)));
  });
}

before(async () => {
  let port = 40000 + Math.floor(Math.random() * 20000);
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      child = await boot(port);
      break;
    } catch (e) {
      child = undefined;
      if (attempt === 2 || !String(e.message).includes('EADDRINUSE')) throw e;
      port += 1; // one retry on EADDRINUSE
    }
  }
  baseUrl = `http://127.0.0.1:${port}`;
});

after(() => { child?.kill(); });

const request = async (method, urlPath, body) => {
  const res = await fetch(`${baseUrl}${urlPath}`, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return {
    status: res.status,
    contentType: res.headers.get('content-type') || '',
    cacheControl: res.headers.get('cache-control') || '',
    text: await res.text(),
  };
};
const isJson = r => r.contentType.startsWith('application/json');

test('GET / serves the UI page (200, text/html)', async () => {
  const r = await request('GET', '/');
  assert.equal(r.status, 200);
  assert.ok(r.contentType.startsWith('text/html'), `content-type: ${r.contentType}`);
  assert.ok(r.text.length > 0, 'page is not empty');
});

test('an unknown route answers a 404 envelope { error: "no such route" } with Cache-Control: no-store', async () => {
  const r = await request('GET', '/definitely-not-a-route');
  assert.equal(r.status, 404);
  assert.ok(isJson(r), `content-type: ${r.contentType}`);
  assert.deepEqual(JSON.parse(r.text), UNKNOWN_ROUTE_ENVELOPE);
  // no-store keeps draft texts and approval state out of intermediate caches.
  assert.equal(r.cacheControl, 'no-store');
});

// The parity surface is exactly seven API endpoints plus GET / (invariant 6, knowledge
// scout-2), so a path outside it must answer the unknown-route 404 envelope.
// /chart.png is a probe path for image serving: the pin keeps it out of the route
// table so that file serving (let alone from a directory outside the repository) does not
// appear silently and diverge from the Django v2 version.
test('GET /chart.png is not served: the unknown-route 404 envelope, not an image', async () => {
  const r = await request('GET', '/chart.png');
  assert.equal(r.status, 404);
  assert.ok(isJson(r), `content-type: ${r.contentType}`);
  assert.deepEqual(JSON.parse(r.text), UNKNOWN_ROUTE_ENVELOPE);
  assert.ok(!r.contentType.startsWith('image/'), `content-type: ${r.contentType}`);
});

test('the seven API endpoints are registered: each answers JSON and never the unknown-route 404 envelope', async () => {
  const probes = [
    ['GET', '/api/state', undefined],
    ['POST', '/api/approve', { id: 1 }],
    ['POST', '/api/unapprove', { id: 1 }],
    ['POST', '/api/edit', { id: 1, body: 'probe' }],
    ['POST', '/api/skip', { id: 1, reason: 'probe' }],
    ['POST', '/api/template-approve', { id: 1 }],
    ['POST', '/api/template-unapprove', { id: 1 }],
  ];
  for (const [method, url, body] of probes) {
    const r = await request(method, url, body);
    assert.ok(isJson(r), `${method} ${url}: content-type ${r.contentType}`);
    assert.notEqual(r.status, 404, `${method} ${url}: hit the unknown-route 404`);
    assert.notDeepEqual(safeJson(r.text), UNKNOWN_ROUTE_ENVELOPE, `${method} ${url}`);
  }
});

test('a failing request returns a 500 JSON envelope and does not crash the server', async () => {
  // Valid JSON with a non-integer id: pg rejects it deterministically
  // (no database: ECONNREFUSED; with a database: invalid input syntax for bigint).
  const r = await request('POST', '/api/approve', { id: 'not-a-number' });
  assert.equal(r.status, 500);
  assert.ok(isJson(r), `content-type: ${r.contentType}`);
  const body = safeJson(r.text);
  assert.ok(typeof body.error === 'string' && body.error.length > 0, `body: ${r.text}`);
  // The server survived the request: the next request gets a real HTTP response.
  const next = await request('GET', '/definitely-not-a-route');
  assert.equal(next.status, 404);
  assert.deepEqual(JSON.parse(next.text), UNKNOWN_ROUTE_ENVELOPE);
});

function safeJson(text) {
  try { return JSON.parse(text); } catch { return null; }
}

// Body-parsing contract (readBody in web/server.mjs). All six POST routes
// take their body from the same readBody, so the pin covers the whole set rather than
// one route: a parse error must REJECT the promise so the route's outer catch
// sees it; otherwise the process either crashes or hangs forever.
const POST_ROUTES = ['/api/approve', '/api/unapprove', '/api/edit', '/api/skip',
  '/api/template-approve', '/api/template-unapprove'];
const BODY_NOT_JSON_ENVELOPE = { error: 'request body is not JSON' };

// Raw body: request() always sends JSON.stringify, but here non-JSON is exactly what is needed.
// AbortSignal keeps the test finite: if readBody swallows the parse error without
// rejecting the promise, no response ever arrives, and then the test fails instead of hanging the suite.
const postRaw = async (urlPath, raw) => {
  const res = await fetch(`${baseUrl}${urlPath}`, {
    method: 'POST',
    body: raw,
    signal: AbortSignal.timeout(5_000),
  });
  return { status: res.status, contentType: res.headers.get('content-type') || '', text: await res.text() };
};

test('every POST route answers a non-JSON body with a 500 envelope "request body is not JSON" and does not crash the server', async () => {
  for (const urlPath of POST_ROUTES) {
    for (const raw of ['garbage-not-json', '{"id":1,']) { // garbage and truncated JSON
      const r = await postRaw(urlPath, raw);
      assert.equal(r.status, 500, `${urlPath} (${raw}): status`);
      assert.ok(isJson(r), `${urlPath} (${raw}): content-type ${r.contentType}`);
      assert.deepEqual(safeJson(r.text), BODY_NOT_JSON_ENVELOPE, `${urlPath} (${raw})`);
    }
  }
  // The process survived all eight requests: the next request gets a real response.
  assert.equal((await request('GET', '/')).status, 200, 'the server must keep answering');
});

test('an empty body parses as {}: the error comes from the database, not from readBody', async () => {
  const r = await postRaw('/api/approve', '');
  assert.equal(r.status, 500);
  assert.ok(isJson(r), `content-type: ${r.contentType}`);
  // Routes destructure { id } from the readBody result, so an empty body
  // must parse to {} and reach the database query; the error is then not about parsing.
  assert.notDeepEqual(safeJson(r.text), BODY_NOT_JSON_ENVELOPE, `body: ${r.text}`);
});

test('valid JSON right after a non-JSON body reaches the route', async () => {
  assert.deepEqual(
    safeJson((await postRaw('/api/approve', 'garbage-not-json')).text),
    BODY_NOT_JSON_ENVELOPE,
    'the first request must be rejected by parsing',
  );
  const r = await request('POST', '/api/approve', { id: 1 });
  assert.equal(r.status, 500);
  assert.ok(isJson(r), `content-type: ${r.contentType}`);
  // Passed readBody and failed only at the database: parsing did not get stuck after the previous body.
  assert.notDeepEqual(safeJson(r.text), BODY_NOT_JSON_ENVELOPE, `body: ${r.text}`);
});
