/**
 * Regression tests for the interaction tools (click, hover, type, key_press,
 * scroll, element screenshots). Stub based and hermetic.
 */

const assert = require('node:assert/strict');
const fs = require('node:fs');
const test = require('node:test');

const { isolateState, createStubCDP, createStubContext } = require('./helpers');

const stateRoot = isolateState('ae-browser-interaction-');
const wrapper = require('../cdp-router-wrapper');
const humanBehavior = require('../human-behavior');
const { boxBounds } = require('../tools/dom-utils');
const { buildKeyEvents, describeKey } = require('../tools/keys');
const { generateScrollSteps } = require('../human-behavior/scroll-markov');
const { TOOLS } = require('../index');

test.after(() => fs.rmSync(stateRoot, { recursive: true, force: true }));

// A 100x50 element at (300, 200); CDP box model quads are flat [x1,y1,...,x4,y4].
const QUAD = [300, 200, 400, 200, 400, 250, 300, 250];

let counter = 0;
function stubSession(overrides = {}) {
  const sessionId = `interaction-${++counter}`;
  const context = createStubContext({
    cdpFactory: () => createStubCDP({
      'Runtime.evaluate': () => ({ result: { type: 'object', objectId: 'OBJ' } }),
      'DOM.scrollIntoViewIfNeeded': () => ({}),
      'DOM.getBoxModel': () => ({ model: { content: QUAD, border: QUAD } }),
      'DOM.focus': () => ({}),
      'Input.dispatchMouseEvent': () => ({}),
      'Input.dispatchKeyEvent': () => ({}),
      'Input.insertText': () => ({}),
      'Page.getLayoutMetrics': () => ({ cssVisualViewport: { pageX: 0, pageY: 1000 } }),
      'Page.captureScreenshot': () => ({ data: 'AAAA' }),
      'Emulation.setDefaultBackgroundColorOverride': () => ({}),
      ...overrides
    })
  });
  wrapper.getCDPRouter().registerSession(sessionId, {
    browser: context, context, defaultPage: context.pageList[0], emulationConfig: null
  });
  return { sessionId, context };
}

function callsOf(context, method) {
  return context.cdpSessions.flatMap((cdp) => cdp.calls).filter((c) => c.method === method).map((c) => c.params);
}

test('the human-behavior index exports what the interaction tools import', () => {
  for (const name of ['calculateTargetPoint', 'humanMove', 'humanClick', 'humanHover', 'humanDragDrop', 'humanScroll']) {
    assert.equal(typeof humanBehavior[name], 'function', name);
  }
});

test('boxBounds reads CDP quads (flat number arrays)', () => {
  assert.deepEqual(boxBounds({ content: QUAD }), { x: 300, y: 200, width: 100, height: 50 });
  assert.deepEqual(boxBounds({ border: QUAD }), { x: 300, y: 200, width: 100, height: 50 });
  assert.throws(() => boxBounds({ content: [] }), /usable layout box/);
  assert.throws(() => boxBounds({ content: [{ x: 1, y: 2 }] }), /usable layout box/);
});

test('named keys carry the virtual key code Chromium needs, shortcuts carry an editing command', () => {
  const enter = buildKeyEvents('Enter');
  assert.equal(enter.down.windowsVirtualKeyCode, 13);
  assert.equal(enter.down.type, 'keyDown');
  assert.equal(enter.down.text, '\r');
  assert.equal(enter.up.type, 'keyUp');

  const backspace = buildKeyEvents('Backspace');
  assert.equal(backspace.down.windowsVirtualKeyCode, 8);
  assert.equal(backspace.down.type, 'rawKeyDown');
  assert.equal(backspace.down.text, undefined);

  const selectAll = buildKeyEvents('a', { modifiers: ['Control'] });
  assert.deepEqual(selectAll.down.commands, ['selectAll']);
  assert.equal(selectAll.down.text, undefined);
  assert.equal(selectAll.down.modifiers, 2);

  const letter = buildKeyEvents('q');
  assert.equal(letter.down.text, 'q');
  assert.equal(letter.down.code, 'KeyQ');
  assert.equal(describeKey('Esc').key, 'Escape');
});

test('scroll steps move in the requested direction', () => {
  const sum = (direction, axis) => generateScrollSteps({ direction, distance: 400 })
    .reduce((acc, step) => acc + step[axis], 0);
  assert.ok(sum('down', 'dy') > 0);
  assert.ok(sum('up', 'dy') < 0);
  assert.ok(sum('right', 'dx') > 0);
  assert.ok(sum('left', 'dx') < 0);
  assert.equal(sum('down', 'dx'), 0);
  assert.equal(sum('left', 'dy'), 0);
});

test('humanMove always ends exactly on the target', async () => {
  const persona = { mouse: { fittsA: 1, fittsB: 1, overshootChance: 1 } };
  for (let i = 0; i < 5; i += 1) {
    const cdp = createStubCDP({ 'Input.dispatchMouseEvent': () => ({}) });
    const target = { x: 640 + i, y: 300 };
    const result = await humanBehavior.humanMove(cdp, target, { persona, currentPos: { x: 960, y: 540 } });
    assert.deepEqual(result.finalPos, target);
    const moves = cdp.calls.filter((c) => c.method === 'Input.dispatchMouseEvent');
    assert.deepEqual({ x: moves[moves.length - 1].params.x, y: moves[moves.length - 1].params.y }, target);
  }
});

test('click by selector presses inside the element', async () => {
  const { sessionId, context } = stubSession();
  for (const humanize of [false, true]) {
    const result = await TOOLS.click({ sessionId, selector: '#go', humanize, persona: { mouse: { fittsA: 1, fittsB: 1 } } }, {});
    assert.equal(result.success, true);
    const pressed = callsOf(context, 'Input.dispatchMouseEvent').filter((p) => p.type === 'mousePressed').pop();
    assert.ok(pressed.x >= 300 && pressed.x <= 400, `x=${pressed.x}`);
    assert.ok(pressed.y >= 200 && pressed.y <= 250, `y=${pressed.y}`);
  }
  assert.ok(callsOf(context, 'DOM.scrollIntoViewIfNeeded').length >= 2, 'the element is scrolled into view first');
});

test('click and hover reject unusable counts and positions', async () => {
  const { sessionId } = stubSession();
  await assert.rejects(TOOLS.click({ sessionId, selector: '#go', clickCount: 1e9 }, {}), /clickCount/);
  await assert.rejects(TOOLS.click({ sessionId, selector: '#go', clickCount: 0 }, {}), /clickCount/);
  await assert.rejects(TOOLS.click({ sessionId, position: { x: 5 } }, {}), /finite numeric/);
  await assert.rejects(TOOLS.hover({ sessionId, position: { x: 'a', y: 1 }, humanize: false }, {}), /finite numeric/);
});

test('type: Enter, Backspace and select-all are real key events; astral characters are inserted whole', async () => {
  const { sessionId, context } = stubSession();
  await TOOLS.type({ sessionId, selector: '#q', text: 'a\u{1F600}\n', clearFirst: true, humanize: false }, {});
  const keys = callsOf(context, 'Input.dispatchKeyEvent');
  const selectAll = keys.find((k) => k.commands && k.commands.includes('selectAll'));
  assert.ok(selectAll, 'clearFirst selects all with the editing command');
  assert.ok(keys.some((k) => k.key === 'Backspace' && k.windowsVirtualKeyCode === 8));
  assert.ok(keys.some((k) => k.key === 'Enter' && k.windowsVirtualKeyCode === 13 && k.type === 'keyDown'));
  assert.deepEqual(callsOf(context, 'Input.insertText'), [{ text: '\u{1F600}' }]);
});

test('type refuses a text that would outlive the tool call timeout when humanized', async () => {
  const { sessionId, context } = stubSession();
  await assert.rejects(TOOLS.type({ sessionId, text: 'x'.repeat(100000) }, {}), /too long for humanized typing/);
  assert.equal(callsOf(context, 'Input.dispatchKeyEvent').length, 0);
});

test('type stops when the tool call was aborted', async () => {
  const { sessionId, context } = stubSession();
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(TOOLS.type({ sessionId, text: 'abc', humanize: false }, { signal: controller.signal }), /aborted/);
  assert.equal(callsOf(context, 'Input.dispatchKeyEvent').length, 0);
});

test('key_press sends the named key with its virtual key code', async () => {
  const { sessionId, context } = stubSession();
  await TOOLS.key_press({ sessionId, key: 'Enter' }, {});
  const keys = callsOf(context, 'Input.dispatchKeyEvent');
  assert.deepEqual(keys.map((k) => k.type), ['keyDown', 'keyUp']);
  assert.ok(keys.every((k) => k.windowsVirtualKeyCode === 13));
});

test('an element screenshot clips in page coordinates and reports the real format', async () => {
  const { sessionId, context } = stubSession();
  const shot = await TOOLS.screenshot({ sessionId, selector: '#go' }, {});
  assert.equal(shot.success, true);
  const [params] = callsOf(context, 'Page.captureScreenshot');
  assert.deepEqual(params.clip, { x: 300, y: 1200, width: 100, height: 50, scale: 1 });
  assert.equal(params.captureBeyondViewport, true);

  const transparent = await TOOLS.screenshot({ sessionId, omitBackground: true, format: 'jpeg' }, {});
  assert.equal(transparent.format, 'png');
  assert.equal(transparent.mimeType, 'image/png');
});

test('direct scroll honours up, left and right', async () => {
  const { sessionId, context } = stubSession();
  for (const direction of ['up', 'left', 'right']) {
    await TOOLS.scroll({ sessionId, direction, distance: 200, humanize: false }, {});
  }
  const wheels = callsOf(context, 'Input.dispatchMouseEvent').filter((p) => p.type === 'mouseWheel');
  assert.deepEqual(wheels.map((w) => [w.deltaX, w.deltaY]), [[0, -200], [-200, 0], [200, 0]]);
});

test('closing the last tab does not strand the session', async () => {
  const { sessionId, context } = stubSession();
  const [page] = context.pageList;
  await page.close();
  const cdp = await wrapper.getCDPRouter().getPageCDP(sessionId, 'default');
  assert.ok(cdp);
  assert.equal(context.pages().length, 1);
});
