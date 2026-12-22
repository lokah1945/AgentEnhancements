/**
 * Regression tests for the browser audit (session store, cleanup safety,
 * snapshot/restore, tab leaks, capture shapes, extraction errors, per-call
 * timeouts). Stub based and hermetic; the Chromium checks at the end run only
 * with AGENT_BROWSER_E2E=1 and visit a loopback server started here.
 */

const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const { isolateState, createStubCDP, createStubContext, createStubPage } = require('./helpers');

const stateRoot = isolateState('ae-browser-audit-');
const wrapper = require('../cdp-router-wrapper');
const { SessionManager, validateSessionConfig } = require('../session-manager');
const { CDPRouter } = require('../cdp-router');
const { handleRequest, TOOLS } = require('../index');

test.after(() => fs.rmSync(stateRoot, { recursive: true, force: true }));

const refuseLaunch = { launchPersistentContext: async () => { throw new Error('unexpected browser launch'); } };
wrapper.setBrowserLauncher(refuseLaunch);
test.afterEach(() => { wrapper.setBrowserLauncher(refuseLaunch); });

function freshRoot(name) {
  return fs.mkdtempSync(path.join(stateRoot, `${name}-`));
}

function call(name, args) {
  return handleRequest({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name, arguments: args } });
}

let counter = 0;
/** Register a stub-backed session in the shared router and return its id and CDP stub. */
function stubSession(overrides = {}) {
  const sessionId = `audit-${++counter}`;
  const context = createStubContext({ cdpFactory: () => createStubCDP(overrides) });
  wrapper.getCDPRouter().registerSession(sessionId, {
    browser: context, context, defaultPage: context.pageList[0], emulationConfig: null
  });
  return { sessionId, context };
}

// ---------------------------------------------------------------- browser-9

test('session ids that match Object.prototype members are ordinary ids', async () => {
  const manager = new SessionManager({ profileRoot: freshRoot('proto') });
  for (const id of ['constructor', 'toString', 'hasOwnProperty', '__proto__']) {
    await assert.rejects(manager.getSession(id), /not found/i, id);
    assert.equal(manager.getSessionMetadata(id), null, id);
    await assert.rejects(manager.deleteSession(id), /not found/i, id);
  }
  manager.markSessionActive('constructor');
  assert.equal(Object.prototype.constructor.status, undefined);
  assert.equal(Object.constructor.status, undefined);

  const created = await manager.createSession({ sessionId: 'constructor' });
  assert.equal(created.sessionId, 'constructor');
  assert.equal((await manager.getSession('constructor')).sessionId, 'constructor');
  const reloaded = new SessionManager({ profileRoot: manager.profileRoot });
  assert.ok(reloaded.getSessionMetadata('constructor'));
  assert.equal(reloaded.getSessionMetadata('valueOf'), null);
});

test('a browser tool for a prototype-named session fails instead of launching', async () => {
  const response = await call('get_current_url', { sessionId: 'constructor' });
  assert.equal(response.result.isError, true);
  assert.match(response.result.content[0].text, /not found/i);
});

// --------------------------------------------------------------- browser-13

test('session settings that could never launch are rejected at create time', async () => {
  for (const bad of [{ timezone: 'Foo/Bar' }, { locale: 'zz_@@' }, { viewport: { width: -5, height: 10 } },
    { viewport: { width: 'x' } }, { viewport: { width: 1e9, height: 10 } }, { viewport: { deviceScaleFactor: 0 } }]) {
    assert.throws(() => validateSessionConfig(bad), /invalid/i, JSON.stringify(bad));
    const response = await call('session_create', { sessionId: 'never-created', ...bad });
    assert.equal(response.result.isError, true, JSON.stringify(bad));
  }
  assert.equal((await wrapper.getSessionManagerInstance().listSessions()).some((s) => s.sessionId === 'never-created'), false);
  assert.doesNotThrow(() => validateSessionConfig({ timezone: 'Europe/Berlin', locale: 'de-DE', viewport: { width: 1280, height: 720, deviceScaleFactor: 2 } }));
});

test('launch failures do not leak the Playwright call log', async () => {
  wrapper.setBrowserLauncher({ launchPersistentContext: async () => {
    throw new Error('browserType.launchPersistentContext: Target closed\nCall log:\n  - <launching> chrome --proxy-server=http://user:secret@proxy:1\n');
  } });
  await TOOLS.session_create({ sessionId: 'launch-fails' }, {});
  const response = await call('get_current_url', { sessionId: 'launch-fails' });
  assert.equal(response.result.isError, true);
  const text = response.result.content[0].text;
  assert.match(text, /Target closed/);
  assert.doesNotMatch(text, /Call log|secret|proxy-server/);
});

test('a missing Playwright browser names the install command', async () => {
  // Observed at runtime: a Playwright upgrade or fresh checkout without the
  // matching browser revision failed every navigation with a bare path.
  wrapper.setBrowserLauncher({ launchPersistentContext: async () => {
    throw new Error("browserType.launchPersistentContext: Executable doesn't exist at /x/chromium_headless_shell-1255/chrome-headless-shell\n" +
      '╔════╗\n║ Looks like Playwright was just installed or updated. ║\n║ Please run: npx playwright install ║\n╚════╝');
  } });
  await TOOLS.session_create({ sessionId: 'browser-missing' }, {});
  const response = await call('get_current_url', { sessionId: 'browser-missing' });
  assert.equal(response.result.isError, true);
  const text = response.result.content[0].text;
  assert.match(text, /not installed/);
  assert.match(text, /npm --prefix mcp-servers\/agent_browser run install-browsers/);
  assert.doesNotMatch(text, /╔|║/);
});

// --------------------------------------------------------------- browser-12

test('orphan cleanup refuses to run when the sessions index is unreadable', async () => {
  const root = freshRoot('cleanup-corrupt');
  const manager = new SessionManager({ profileRoot: root });
  await manager.createSession({ sessionId: 'keep-me' });
  fs.writeFileSync(path.join(root, 'sessions.json'), '{ not json');
  const profile = path.join(root, 'keep-me');
  fs.utimesSync(profile, new Date(0), new Date(0));
  const again = new SessionManager({ profileRoot: root });
  assert.throws(() => again.cleanupOrphanedProfiles({ minAgeMs: 0 }), /refusing/i);
  assert.ok(fs.existsSync(profile), 'the profile survives');
});

test('orphan cleanup removes only old orphan directories', async () => {
  const root = freshRoot('cleanup-safe');
  const manager = new SessionManager({ profileRoot: root });
  await manager.createSession({ sessionId: 'live-session' });
  const oldOrphan = path.join(root, 'old-orphan');
  const youngOrphan = path.join(root, 'young-orphan');
  const temp = path.join(root, '.sessions-deadbeef');
  const loose = path.join(root, 'loose-file');
  fs.mkdirSync(oldOrphan);
  fs.mkdirSync(youngOrphan);
  fs.writeFileSync(temp, '{}');
  fs.writeFileSync(loose, 'x');
  for (const entry of [oldOrphan, path.join(root, 'live-session')]) fs.utimesSync(entry, new Date(0), new Date(0));

  assert.deepEqual(manager.cleanupOrphanedProfiles(), { cleaned: 1 });
  assert.equal(fs.existsSync(oldOrphan), false);
  assert.ok(fs.existsSync(youngOrphan), 'a directory another process may be creating is kept');
  assert.ok(fs.existsSync(temp), 'another process\'s index temp file is kept');
  assert.ok(fs.existsSync(loose), 'plain files are never removed');
  assert.ok(fs.existsSync(path.join(root, 'live-session')));
});

// --------------------------------------------------------- browser-11 / 13

test('snapshot reads every cookie of the context and the DOM storage of open origins', async () => {
  const cookie = { name: 'c', value: '1', domain: 'example.test' };
  const { sessionId, context } = stubSession({
    'Storage.getCookies': () => ({ cookies: [cookie] }),
    'DOMStorage.enable': () => ({}),
    'DOMStorage.getDOMStorageItems': ({ storageId }) => ({
      entries: storageId.isLocalStorage ? [['k', 'v']] : [['s', 't']]
    })
  });
  context.pageList[0].url = () => 'https://example.test/page';
  const router = wrapper.getCDPRouter();
  const manager = new SessionManager({ profileRoot: freshRoot('snapshot') });
  await manager.createSession({ sessionId });
  const snapshot = await manager.snapshotSession(sessionId, {}, router);
  assert.deepEqual(snapshot.cookies, { cookies: [cookie], count: 1 });
  assert.deepEqual(snapshot.storage.localStorage, { 'https://example.test': { k: 'v' } });
  assert.deepEqual(snapshot.storage.sessionStorage, { 'https://example.test': { s: 't' } });
  assert.deepEqual(snapshot.storage.origins, ['https://example.test']);
});

test('restore keeps the proxy, validates the settings and says what it did not restore', async () => {
  const manager = wrapper.getSessionManagerInstance();
  await manager.createSession({ sessionId: 'proxied', proxy: { server: 'http://proxy.invalid:8080' } });
  const snapshot = await manager.snapshotSession('proxied', { includeCookies: false, includeStorage: false });
  const restored = await TOOLS.session_restore({ snapshot: { ...snapshot, cookies: { cookies: [{}] } }, newSessionId: 'proxied-copy' }, {});
  assert.equal(restored.success, true);
  assert.deepEqual(restored.metadata.proxy, { server: 'http://proxy.invalid:8080' });
  assert.match(restored.note, /not applied/);

  await assert.rejects(manager.restoreSession({ sessionId: 'x', metadata: { timezone: 'Nope/Nope' } }, 'bad-restore'), /invalid timezone/i);
  await assert.rejects(manager.restoreSession(null, 'bad-restore-2'), /snapshot must be an object/);
});

// --------------------------------------------------------------- browser-10

test('a tab whose navigation fails is closed and forgotten', async () => {
  const { sessionId, context } = stubSession();
  context.newPage = async () => {
    const page = createStubPage();
    page.goto = async () => { throw new Error('page.goto: invalid URL\nCall log:\n  - navigating'); };
    context.pageList.push(page);
    return page;
  };
  const router = wrapper.getCDPRouter();
  await assert.rejects(router.createPage(sessionId, 'notaurl'), (error) => {
    assert.equal(error.message, 'page.goto: invalid URL');
    return true;
  });
  assert.equal(context.pages().length, 1, 'only the original tab remains');
  assert.equal(context.pageList[1].closed, true);
  assert.equal(router.getSession(sessionId).pages.size, 0);
  assert.equal(context.cdpSessions[context.cdpSessions.length - 1].detached, true);
});

// ---------------------------------------------------------------- browser-7

test('console capture records the arguments of Runtime.consoleAPICalled', async () => {
  const { sessionId, context } = stubSession();
  const capture = await TOOLS.cdp_console_capture({ sessionId }, {});
  const cdp = context.cdpSessions[0];
  cdp.emit('Runtime.consoleAPICalled', {
    type: 'log', timestamp: 1,
    args: [{ type: 'string', value: 'hi' }, { type: 'object', description: 'Object' }, { type: 'number', value: 3 },
      { type: 'bigint', unserializableValue: '10n', description: '10n' }]
  });
  cdp.emit('Runtime.consoleAPICalled', { type: 'error', timestamp: 2, args: [{ type: 'string', value: 'bad' }] });
  // The legacy event has a different shape and must not produce empty rows.
  cdp.emit('Console.messageAdded', { message: { level: 'log', text: 'ignored' } });
  const stopped = await TOOLS.cdp_capture_stop({ captureId: capture.captureId }, {});
  assert.equal(stopped.count, 2);
  assert.equal(stopped.entries[0].type, 'log');
  assert.equal(stopped.entries[0].text, 'hi Object 3 10n');
  assert.equal(stopped.entries[1].type, 'error');
  assert.equal(stopped.entries[1].text, 'bad');
  assert.equal(cdp.listenerCount('Runtime.consoleAPICalled'), 0, 'stop removes the listener');
});

// --------------------------------------------------------------- browser-15

function networkEvents(cdp, id, { method = 'GET', type = 'XHR', url = 'https://a.test/x', mime = 'application/json' } = {}) {
  cdp.emit('Network.requestWillBeSent', { requestId: id, type, timestamp: 1, request: { url, method, headers: {}, resourceType: type } });
  cdp.emit('Network.responseReceived', { requestId: id, type, timestamp: 2, response: { url, status: 200, statusText: 'OK', headers: {}, mimeType: mime } });
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

test('network capture applies the method filter to responses and never exceeds maxEntries', async () => {
  const { sessionId, context } = stubSession({
    'Network.getResponseBody': async () => { await settle(); return { body: 'ok', base64Encoded: false }; }
  });
  const filtered = await TOOLS.cdp_network_capture({ sessionId, filter: { method: 'POST' } }, {});
  const capped = await TOOLS.cdp_network_capture({ sessionId, maxEntries: 3 }, {});
  const cdp = context.cdpSessions[0];
  networkEvents(cdp, 'g1', { method: 'GET' });
  networkEvents(cdp, 'p1', { method: 'POST' });
  for (let i = 0; i < 10; i++) networkEvents(cdp, `m${i}`);
  await new Promise((resolve) => setTimeout(resolve, 150));

  const onlyPost = (await TOOLS.cdp_capture_get({ captureId: filtered.captureId }, {})).entries;
  assert.deepEqual(onlyPost.map((e) => `${e.type}:${e.requestId}`), ['request:p1', 'response:p1']);
  const all = (await TOOLS.cdp_capture_get({ captureId: capped.captureId }, {})).entries;
  assert.equal(all.length, 3, 'concurrent responses cannot overshoot maxEntries');
});

test('network capture skips binary bodies and truncates huge ones', async () => {
  const huge = 'x'.repeat(2 * 1024 * 1024);
  const { sessionId, context } = stubSession({
    'Network.getResponseBody': async ({ requestId }) => ({ body: requestId === 'big' ? huge : 'AAAA', base64Encoded: false })
  });
  const capture = await TOOLS.cdp_network_capture({ sessionId }, {});
  const cdp = context.cdpSessions[0];
  cdp.emit('Network.responseReceived', { requestId: 'img', type: 'Image', timestamp: 1, response: { url: 'https://a.test/i.png', status: 200, headers: {}, mimeType: 'image/png' } });
  cdp.emit('Network.responseReceived', { requestId: 'big', type: 'XHR', timestamp: 1, response: { url: 'https://a.test/b', status: 200, headers: {}, mimeType: 'text/plain' } });
  await new Promise((resolve) => setTimeout(resolve, 50));
  const { entries } = await TOOLS.cdp_capture_get({ captureId: capture.captureId }, {});
  const byId = Object.fromEntries(entries.map((e) => [e.requestId, e]));
  assert.equal(byId.img.body, null);
  assert.match(byId.img.bodyNote, /binary/);
  assert.equal(byId.big.body.length, 1024 * 1024);
  assert.match(byId.big.bodyNote, /truncated/);
});

test('the number of active captures is bounded', async () => {
  const { sessionId } = stubSession();
  const ids = [];
  await assert.rejects(async () => {
    for (let i = 0; i < 100; i++) ids.push((await TOOLS.cdp_console_capture({ sessionId }, {})).captureId);
  }, /too many active captures/i);
  for (const captureId of ids) await TOOLS.cdp_capture_stop({ captureId }, {});
});

// ---------------------------------------------------------------- browser-8

test('extract reports page exceptions and returns primitive results', async () => {
  const results = [];
  const { sessionId } = stubSession({
    // Only the extraction call is scripted; session setup evaluates other expressions first.
    'Runtime.evaluate': (params) => (params.objectGroup === 'agent_browser_extract' ? results.shift() : { result: { type: 'undefined' } })
  });

  results.push({ exceptionDetails: { text: 'Uncaught', exception: { description: 'SyntaxError: bad selector' } } });
  await assert.rejects(TOOLS.extract({ sessionId, selector: '###' }, {}), /SyntaxError: bad selector/);

  results.push({ result: { type: 'string', value: 'My title' } });
  assert.deepEqual(await TOOLS.extract({ sessionId, script: 'document.title' }, {}), { success: true, data: 'My title', format: 'text' });

  results.push({ result: { type: 'number', value: 7 } });
  assert.equal((await TOOLS.extract({ sessionId, script: '7', format: 'json' }, {})).data, 7);

  results.push({ result: { type: 'object', subtype: 'null', value: null } });
  assert.equal((await TOOLS.extract({ sessionId, script: 'null' }, {})).data, null);
});

test('extract reads arrays of primitives and of elements, then releases the remote objects', async () => {
  const released = [];
  const { sessionId } = stubSession({
    'Runtime.evaluate': () => ({ result: { type: 'object', subtype: 'array', objectId: 'arr' } }),
    'Runtime.getProperties': () => ({ result: [
      { name: '0', value: { type: 'string', value: 'plain' } },
      { name: '1', value: { type: 'object', subtype: 'node', objectId: 'el' } },
      { name: 'length', value: { type: 'number', value: 2 } }
    ] }),
    'Runtime.callFunctionOn': ({ objectId }) => ({ result: { value: { tagName: 'P', textContent: ' hello ', outerHTML: '<p> hello </p>' } } }),
    'Runtime.releaseObjectGroup': (params) => { released.push(params.objectGroup); return {}; }
  });
  assert.equal((await TOOLS.extract({ sessionId, script: '["plain", el]' }, {})).data, 'plain\nhello');
  assert.equal((await TOOLS.extract({ sessionId, script: 'x', format: 'html' }, {})).data, 'plain\n<p> hello </p>');
  assert.equal(released.length, 2);
  const structured = await TOOLS.extract({ sessionId, script: 'x', format: 'structured' }, {});
  assert.equal(structured.data.objectId, 'arr');
  assert.equal(released.length, 2, 'structured results keep their object id alive');
});

// ---------------------------------------------------------------- browser-6

test('a call that never returns is cut off, the page is interrupted and later calls still work', async () => {
  let release;
  let terminated = 0;
  wrapper.setBrowserLauncher({ launchPersistentContext: async () => createStubContext({
    cdpFactory: () => createStubCDP({
      'Runtime.evaluate': ({ expression }) => {
        if (expression === 'hang') return new Promise((resolve) => { release = () => resolve({ result: { type: 'number', value: 0 } }); });
        return { result: { type: 'number', value: 2 } };
      },
      'Runtime.terminateExecution': () => { terminated += 1; if (release) release(); return {}; }
    })
  }) });
  await TOOLS.session_create({ sessionId: 'hangs' }, {});
  process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS = '150';
  try {
    const started = Date.now();
    const stuck = await call('cdp_evaluate', { sessionId: 'hangs', expression: 'hang' });
    assert.equal(stuck.result.isError, true);
    assert.match(stuck.result.content[0].text, /timed out after 150 ms/);
    assert.ok(Date.now() - started < 5000);
    assert.equal(terminated, 1, 'the running script is terminated');
    const next = await call('cdp_evaluate', { sessionId: 'hangs', expression: '1+1' });
    assert.notEqual(next.result.isError, true, JSON.stringify(next));
  } finally {
    delete process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS;
    await wrapper.closeBrowser('hangs');
  }
});

test('an explicit navigation timeout is honoured beyond the default call limit', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'index.js'), 'utf8');
  assert.match(source, /args\.timeout \+ 10000/);
});

// ------------------------------------------------------- real Chromium (opt-in)

const live = process.env.AGENT_BROWSER_E2E === '1';

test('real Chromium: tab leak, console capture, extract errors, cookies and hang recovery', { skip: !live && 'set AGENT_BROWSER_E2E=1 to run', timeout: 120000 }, async () => {
  const site = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/html' });
    res.end('<!doctype html><title>Live</title><p id="p">hello</p><script>localStorage.setItem("k","v");document.cookie="c=1"</script>');
  });
  await new Promise((resolve) => site.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${site.address().port}`;
  wrapper.setBrowserLauncher(null);
  process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS = '4000';
  const payloadOf = (response) => {
    assert.ok(response.result, JSON.stringify(response));
    return response.result.isError ? { isError: true, text: response.result.content[0].text } : JSON.parse(response.result.content[0].text);
  };
  const run = async (name, args) => payloadOf(await call(name, args));
  try {
    await run('session_create', { sessionId: 'live' });
    await run('navigate', { sessionId: 'live', url: `${base}/`, waitUntil: 'load' });

    assert.equal((await run('tab_new', { sessionId: 'live', url: 'notaurl' })).isError, true);
    assert.equal((await run('tab_list', { sessionId: 'live' })).count, 1, 'the failed tab was closed');

    const capture = await run('cdp_console_capture', { sessionId: 'live' });
    await run('cdp_evaluate', { sessionId: 'live', expression: "console.log('hi', 3)" });
    const stopped = await run('cdp_capture_stop', { captureId: capture.captureId });
    assert.equal(stopped.entries[0].text, 'hi 3');

    assert.equal((await run('extract', { sessionId: 'live', selector: '###' })).isError, true);
    assert.equal((await run('extract', { sessionId: 'live', script: 'document.title' })).data, 'Live');

    const snapshot = await run('session_snapshot', { sessionId: 'live' });
    assert.equal(snapshot.snapshot.cookies.count, 1);
    assert.equal(Object.values(snapshot.snapshot.storage.localStorage)[0].k, 'v');

    const stuck = await run('cdp_evaluate', { sessionId: 'live', expression: 'while(true){}' });
    assert.match(stuck.text, /timed out/);
    assert.equal((await run('cdp_evaluate', { sessionId: 'live', expression: '1+1' })).value, 2);
  } finally {
    delete process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS;
    await wrapper.closeBrowser('live');
    await new Promise((resolve) => site.close(resolve));
  }
});

test('tool timeout is capped so huge caller timeouts cannot overflow setTimeout', () => {
  const { toolTimeoutMs } = require('../index');
  const limit = toolTimeoutMs({ timeout: 2 ** 40 });
  assert.ok(limit > 0 && limit <= 30 * 60 * 1000, `limit ${limit}`);
  assert.ok(toolTimeoutMs({ timeout: 60000 }) >= 70000);
  assert.equal(toolTimeoutMs({ timeout: 200000 }), 5 * 60 * 1000);
  const saved = process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS;
  process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS = '5000';
  try {
    assert.equal(toolTimeoutMs({}), 5000);
  } finally {
    if (saved === undefined) delete process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS;
    else process.env.AGENT_BROWSER_TOOL_TIMEOUT_MS = saved;
  }
});
