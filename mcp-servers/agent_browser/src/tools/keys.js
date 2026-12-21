/**
 * keys.js - Key descriptors for Input.dispatchKeyEvent.
 *
 * Chromium only acts on named keys (Enter, Backspace, Tab, arrows, ...) and on
 * editing shortcuts (Ctrl+A, ...) when the event carries the virtual key code,
 * and shortcuts additionally need an explicit editing command, because CDP
 * events bypass the browser-side key bindings. A bare `{ key: 'Enter',
 * text: 'Enter' }` event does nothing.
 */

const NAMED_KEYS = {
  Enter: { code: 'Enter', vk: 13, text: '\r' },
  Backspace: { code: 'Backspace', vk: 8 },
  Tab: { code: 'Tab', vk: 9 },
  Escape: { code: 'Escape', vk: 27 },
  Delete: { code: 'Delete', vk: 46 },
  Insert: { code: 'Insert', vk: 45 },
  Home: { code: 'Home', vk: 36 },
  End: { code: 'End', vk: 35 },
  PageUp: { code: 'PageUp', vk: 33 },
  PageDown: { code: 'PageDown', vk: 34 },
  ArrowLeft: { code: 'ArrowLeft', vk: 37 },
  ArrowUp: { code: 'ArrowUp', vk: 38 },
  ArrowRight: { code: 'ArrowRight', vk: 39 },
  ArrowDown: { code: 'ArrowDown', vk: 40 },
  Shift: { code: 'ShiftLeft', vk: 16 },
  Control: { code: 'ControlLeft', vk: 17 },
  Alt: { code: 'AltLeft', vk: 18 },
  Meta: { code: 'MetaLeft', vk: 91 },
  ' ': { code: 'Space', vk: 32, text: ' ' }
};

const KEY_ALIASES = {
  Return: 'Enter',
  Esc: 'Escape',
  Del: 'Delete',
  Space: ' ',
  Spacebar: ' ',
  Up: 'ArrowUp',
  Down: 'ArrowDown',
  Left: 'ArrowLeft',
  Right: 'ArrowRight',
  Ctrl: 'Control',
  Cmd: 'Meta'
};

for (let n = 1; n <= 12; n += 1) {
  NAMED_KEYS[`F${n}`] = { code: `F${n}`, vk: 111 + n };
}

const MODIFIER_BITS = { Alt: 1, Control: 2, Meta: 4, Shift: 8 };

/** Editing commands Chromium runs for Ctrl/Meta shortcuts (CDP skips key bindings). */
const SHORTCUT_COMMANDS = {
  a: ['selectAll'],
  c: ['copy'],
  x: ['cut'],
  v: ['paste'],
  z: ['undo'],
  y: ['redo']
};

function modifierValue(modifiers) {
  return (Array.isArray(modifiers) ? modifiers : []).reduce((acc, m) => acc | (MODIFIER_BITS[m] || 0), 0);
}

/** Describe one key name or single character for Input.dispatchKeyEvent. */
function describeKey(rawKey) {
  const key = Object.prototype.hasOwnProperty.call(KEY_ALIASES, rawKey) ? KEY_ALIASES[rawKey] : rawKey;
  if (Object.prototype.hasOwnProperty.call(NAMED_KEYS, key)) {
    const named = NAMED_KEYS[key];
    return { key, code: named.code, vk: named.vk, text: named.text };
  }
  if (typeof key === 'string' && /^[a-zA-Z]$/.test(key)) {
    return { key, code: `Key${key.toUpperCase()}`, vk: key.toUpperCase().charCodeAt(0), text: key };
  }
  if (typeof key === 'string' && /^[0-9]$/.test(key)) {
    return { key, code: `Digit${key}`, vk: key.charCodeAt(0), text: key };
  }
  // Other single characters (punctuation, symbols) are typed as text.
  return { key, code: undefined, vk: undefined, text: Array.from(String(key)).length === 1 ? key : undefined };
}

/** The keyDown/keyUp parameter pair for a key press. */
function buildKeyEvents(rawKey, { modifiers, text } = {}) {
  const mods = modifierValue(modifiers);
  const d = describeKey(rawKey);
  const shortcut = (mods & (MODIFIER_BITS.Control | MODIFIER_BITS.Meta)) !== 0 ||
    (mods & MODIFIER_BITS.Alt) !== 0;
  let typed = text !== undefined && text !== null ? String(text) : d.text;
  if (typed !== undefined && (mods & MODIFIER_BITS.Shift) && /^[a-z]$/.test(typed) && text === undefined) {
    typed = typed.toUpperCase();
  }
  if (shortcut && (text === undefined || text === null)) typed = undefined;

  const base = { key: d.key, modifiers: mods };
  if (d.code) base.code = d.code;
  if (d.vk) {
    base.windowsVirtualKeyCode = d.vk;
    base.nativeVirtualKeyCode = d.vk;
  }
  const down = { ...base, type: typed ? 'keyDown' : 'rawKeyDown' };
  if (typed) {
    down.text = typed;
    down.unmodifiedText = typed;
  }
  if (mods & (MODIFIER_BITS.Control | MODIFIER_BITS.Meta) && /^[a-zA-Z]$/.test(String(d.key))) {
    const lower = String(d.key).toLowerCase();
    const commands = lower === 'z' && (mods & MODIFIER_BITS.Shift) ? ['redo'] : SHORTCUT_COMMANDS[lower];
    if (commands) down.commands = commands;
  }
  const up = { ...base, type: 'keyUp' };
  return { down, up };
}

/** Send a full key press (down, optional hold, up). */
async function pressKey(cdp, rawKey, { modifiers, text, holdMs = 0 } = {}) {
  const { down, up } = buildKeyEvents(rawKey, { modifiers, text });
  await cdp.send('Input.dispatchKeyEvent', down);
  if (holdMs > 0) await new Promise((resolve) => setTimeout(resolve, holdMs));
  await cdp.send('Input.dispatchKeyEvent', up);
}

module.exports = { describeKey, buildKeyEvents, pressKey, modifierValue, MODIFIER_BITS };
