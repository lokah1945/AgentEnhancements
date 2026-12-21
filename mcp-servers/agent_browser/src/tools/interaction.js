/**
 * interaction.js - Human-like interaction MCP tools
 */

const { getCDPRouter } = require('../cdp-router-wrapper');
const {
  humanMove,
  humanClick,
  humanHover,
  humanDragDrop,
  humanScroll,
  humanDwell,
  calculateTargetPoint
} = require('../human-behavior');
const { findElement: findElementBase, boxBounds } = require('./dom-utils');
const { pressKey, modifierValue } = require('./keys');

const DEFAULT_VIEWPORT = { width: 1920, height: 1080 };
const MAX_CLICK_COUNT = 10;
const MAX_HOVER_MS = 60000;
const MAX_TYPE_MS = Number(process.env.AGENT_BROWSER_TYPE_MAX_MS) || 100000;

/** The emulated viewport of a session (the mouse must stay inside it). */
function viewportOf(router, sessionId) {
  try {
    const metrics = router.getSession(sessionId).emulationConfig.deviceMetrics;
    if (metrics && metrics.width > 0 && metrics.height > 0) {
      return { width: metrics.width, height: metrics.height };
    }
  } catch (e) {
    // fall through to the default
  }
  return { ...DEFAULT_VIEWPORT };
}

const sleepMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** A caller-supplied {x, y} must hold finite numbers (NaN would reach CDP as null). */
function checkPosition(position) {
  if (position === undefined || position === null) return undefined;
  if (!Number.isFinite(position.x) || !Number.isFinite(position.y)) {
    throw new Error('position requires finite numeric x and y');
  }
  return { x: position.x, y: position.y };
}

/** Random point inside the element addressed by selector/xpath. */
async function pickPoint(cdp, selector, xpath) {
  const { box } = await findElement(cdp, selector, xpath);
  return calculateTargetPoint(boxBounds(box));
}

/** Find an element and its box model. */
function findElement(cdp, selector, xpath) {
  return findElementBase(cdp, selector, xpath, { withBox: true });
}

/**
 * Click element with human-like movement
 */
async function click(args, context) {
  const {
    sessionId,
    selector,
    xpath,
    position,
    button,
    clickCount,
    modifiers,
    humanize
  } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  let targetPos = checkPosition(position);

  const count = clickCount === undefined ? 1 : clickCount;
  if (!Number.isInteger(count) || count < 1 || count > MAX_CLICK_COUNT) {
    throw new Error(`clickCount must be an integer between 1 and ${MAX_CLICK_COUNT}`);
  }
  const viewport = viewportOf(router, sessionId);

  if (!targetPos) {
    targetPos = await pickPoint(cdp, selector, xpath);
  }

  // Human-like approach
  let currentPos = { x: Math.round(viewport.width / 2), y: Math.round(viewport.height / 2) };
  if (humanize !== false) {
    const moveResult = await humanMove(cdp, targetPos, { persona: args.persona, currentPos, viewportSize: viewport });
    currentPos = moveResult.finalPos;
  } else {
    // Direct move
    await cdp.send('Input.dispatchMouseEvent', {
      type: 'mouseMoved',
      x: targetPos.x,
      y: targetPos.y,
      modifiers: 0,
      button: 'none',
      clickCount: 0
    });
    currentPos = targetPos;
  }

  // Click
  const modValue = modifierValue(modifiers);
  const buttonMap = { 'left': 'left', 'right': 'right', 'middle': 'middle' };

  for (let i = 0; i < count; i++) {
    await cdp.send('Input.dispatchMouseEvent', {
      type: 'mousePressed',
      x: currentPos.x,
      y: currentPos.y,
      modifiers: modValue,
      button: buttonMap[button] || 'left',
      clickCount: i + 1
    });

    await new Promise(r => setTimeout(r, 50 + Math.random() * 50));

    await cdp.send('Input.dispatchMouseEvent', {
      type: 'mouseReleased',
      x: currentPos.x,
      y: currentPos.y,
      modifiers: modValue,
      button: buttonMap[button] || 'left',
      clickCount: i + 1
    });

    if (i < count - 1) {
      await new Promise(r => setTimeout(r, 80 + Math.random() * 70));
    }
  }

  return { success: true, target: targetPos };
}

/**
 * Type text with human-like keystrokes
 */
async function type(args, context) {
  const { sessionId, selector, xpath, text, clearFirst, typingSpeed, errorRate, humanize } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  // Code points, not UTF-16 units: a surrogate pair must reach the page whole.
  const chars = Array.from(text);
  const human = humanize !== false;
  const baseDelay = human ? (typingSpeed === 'slow' ? 200 : typingSpeed === 'fast' ? 60 : 120) : 0;
  if (baseDelay * chars.length > MAX_TYPE_MS) {
    throw new Error(`Text too long for humanized typing (${chars.length} characters would take about ` +
      `${Math.round(baseDelay * chars.length / 1000)} s, limit ${Math.round(MAX_TYPE_MS / 1000)} s): ` +
      'split it into several calls or pass humanize: false');
  }

  // Focus element
  if (selector || xpath) {
    const { objectId } = await findElement(cdp, selector, xpath);
    await cdp.send('DOM.focus', { objectId });
  }

  // Clear if requested
  if (clearFirst) {
    await pressKey(cdp, 'a', { modifiers: ['Control'] });
    await pressKey(cdp, 'Backspace');
    await sleepMs(50);
  }

  const errRate = Number.isFinite(errorRate) ? Math.min(Math.max(errorRate, 0), 1) : 0.02;

  const signal = context && context.signal;
  for (let i = 0; i < chars.length; i++) {
    // The call timed out: stop typing into the page behind the caller's back.
    if (signal && signal.aborted) throw new Error('Typing aborted: the tool call timed out');
    const char = chars[i];

    // Random typo, immediately corrected
    if (human && Math.random() < errRate && i < chars.length - 1) {
      const wrongChar = String.fromCharCode(97 + Math.floor(Math.random() * 26));
      await pressKey(cdp, wrongChar);
      await sleepMs(80 + Math.random() * 100);
      await pressKey(cdp, 'Backspace');
      await sleepMs(80 + Math.random() * 100);
    }

    // Correct character
    if (char === '\n' || char === '\r') {
      await pressKey(cdp, 'Enter');
    } else if (char === '\t') {
      await pressKey(cdp, 'Tab');
    } else if (char.codePointAt(0) > 126 || char.codePointAt(0) < 32) {
      // Non-ASCII (including astral) characters have no key events.
      await cdp.send('Input.insertText', { text: char });
    } else {
      await pressKey(cdp, char);
    }

    // Variable delay
    if (baseDelay > 0) {
      const delay = baseDelay + (Math.random() - 0.5) * baseDelay * 0.5;
      await sleepMs(Math.max(20, delay));
    }
  }

  return { success: true, length: text.length };
}

/**
 * Hover element
 */
async function hover(args, context) {
  const { sessionId, selector, xpath, position, duration, humanize } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  let targetPos = checkPosition(position);
  if (!targetPos) {
    targetPos = await pickPoint(cdp, selector, xpath);
  }
  const viewport = viewportOf(router, sessionId);
  const holdMs = Number.isFinite(duration) ? Math.min(Math.max(duration, 0), MAX_HOVER_MS) : 0;

  let currentPos = { x: Math.round(viewport.width / 2), y: Math.round(viewport.height / 2) };
  if (humanize !== false) {
    const hoverResult = await humanHover(cdp, targetPos, {
      persona: args.persona,
      duration: holdMs || undefined,
      currentPos,
      viewportSize: viewport
    });
    currentPos = hoverResult.finalPos;
  } else {
    await cdp.send('Input.dispatchMouseEvent', {
      type: 'mouseMoved',
      x: targetPos.x,
      y: targetPos.y,
      modifiers: 0,
      button: 'none',
      clickCount: 0
    });
    currentPos = targetPos;
  }

  // Hold hover
  if (holdMs) {
    await sleepMs(holdMs);
  }

  return { success: true, target: targetPos };
}

/**
 * Scroll with human-like behavior
 */
async function scroll(args, context) {
  const { sessionId, direction, distance, selector, humanize } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  // Get viewport from session config
  const session = router.getSession(sessionId);
  const viewport = session?.emulationConfig?.deviceMetrics || { width: 1920, height: 1080 };

  const scrollConfig = {
    direction: direction || 'down',
    viewportSize: { width: viewport.width, height: viewport.height },
    persona: args.persona
  };
  const dir = scrollConfig.direction;

  if (distance) {
    scrollConfig.distance = distance;
  }

  if (selector) {
    scrollConfig.selector = selector;
  }

  if (humanize !== false) {
    const result = await humanScroll(cdp, scrollConfig);
    return { success: true, ...result };
  } else {
    // Direct scroll via wheel
    const amount = Math.abs(distance || 300);
    const sign = dir === 'up' || dir === 'left' ? -1 : 1;
    const horizontal = dir === 'left' || dir === 'right';
    await cdp.send('Input.dispatchMouseEvent', {
      type: 'mouseWheel',
      x: viewport.width / 2,
      y: viewport.height / 2,
      deltaX: horizontal ? sign * amount : 0,
      deltaY: horizontal ? 0 : sign * amount,
      modifiers: 0,
      pointerType: 'mouse'
    });
    return { success: true, distance: amount };
  }
}

/**
 * Drag and drop
 */
async function dragDrop(args, context) {
  const { sessionId, sourceSelector, sourceXpath, targetSelector, targetXpath, humanize } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  const viewport = viewportOf(router, sessionId);
  const sourcePos = await pickPoint(cdp, sourceSelector, sourceXpath);
  const targetPos = await pickPoint(cdp, targetSelector, targetXpath);

  let currentPos = { x: Math.round(viewport.width / 2), y: Math.round(viewport.height / 2) };
  if (humanize !== false) {
    const dragResult = await humanDragDrop(cdp, sourcePos, targetPos, { persona: args.persona, currentPos, viewportSize: viewport });
    currentPos = dragResult.finalPos;
  } else {
    // Direct drag
    await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: sourcePos.x, y: sourcePos.y, modifiers: 0, button: 'none', clickCount: 0 });
    await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: sourcePos.x, y: sourcePos.y, modifiers: 0, button: 'left', clickCount: 1 });
    await sleepMs(100);
    await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: targetPos.x, y: targetPos.y, modifiers: 0, button: 'left', clickCount: 1 });
    await sleepMs(100);
    await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: targetPos.x, y: targetPos.y, modifiers: 0, button: 'left', clickCount: 1 });
    currentPos = targetPos;
  }

  return { success: true, source: sourcePos, target: targetPos };
}

/**
 * Key press
 */
async function keyPress(args, context) {
  const { sessionId, key, modifiers, text } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  if (typeof key !== 'string' || !key) {
    throw new Error('key is required');
  }
  await pressKey(cdp, key, { modifiers, text, holdMs: 30 + Math.random() * 50 });

  return { success: true };
}

module.exports = {
  click,
  type,
  hover,
  scroll,
  dragDrop,
  keyPress
};