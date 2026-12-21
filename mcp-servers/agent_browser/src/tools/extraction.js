/**
 * extraction.js - Data extraction MCP tools
 */

const { getCDPRouter } = require('../cdp-router-wrapper');
const {
  findElement,
  querySelectorExpression,
  querySelectorAllExpression,
  xpathExpression,
  xpathAllExpression
} = require('./dom-utils');

/**
 * Extract data from page
 */
async function extract(args, context) {
  const { sessionId, selector, xpath, attribute, script, multiple, format } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  let expression;

  if (script) {
    // Custom extraction script
    expression = script;
  } else if (xpath) {
    // Always an array so single and multiple results are read the same way.
    expression = multiple ? xpathAllExpression(xpath) : `[${xpathExpression(xpath)}].filter(Boolean)`;
  } else if (selector) {
    expression = multiple
      ? querySelectorAllExpression(selector)
      : `[${querySelectorExpression(selector)}].filter(Boolean)`;
  } else {
    throw new Error('Either selector, xpath, or script must be provided');
  }

  const OBJECT_GROUP = 'agent_browser_extract';
  const result = await cdp.send('Runtime.evaluate', {
    expression,
    returnByValue: false,
    awaitPromise: true,
    objectGroup: OBJECT_GROUP
  });

  if (result.exceptionDetails) {
    const detail = result.exceptionDetails.exception && result.exceptionDetails.exception.description;
    throw new Error(`Extraction failed: ${detail || result.exceptionDetails.text}`);
  }

  const fmt = format || 'text';
  const remote = result.result || {};

  // Primitive results (strings, numbers, booleans, null) have no remote object.
  if (!remote.objectId) {
    let value = remote.value;
    if (value === undefined && remote.unserializableValue !== undefined) value = remote.unserializableValue;
    return { success: true, data: value === undefined ? null : value, format: fmt };
  }

  if (fmt === 'structured') {
    // The object id stays valid for further manipulation, so it is not released.
    return { success: true, data: { objectId: remote.objectId, count: multiple ? 'multiple' : 'single' }, format: fmt };
  }

  try {
    return { success: true, data: await readRemote(cdp, remote, fmt), format: fmt };
  } finally {
    try {
      await cdp.send('Runtime.releaseObjectGroup', { objectGroup: OBJECT_GROUP });
    } catch (e) {}
  }
}

const ELEMENT_DESCRIBER = `function() {
  return {
    tagName: this.tagName,
    id: this.id,
    className: this.className,
    textContent: this.textContent,
    innerHTML: this.innerHTML,
    outerHTML: this.outerHTML,
    href: this.href,
    src: this.src,
    alt: this.alt,
    title: this.title,
    value: this.value,
    type: this.type,
    checked: this.checked,
    selected: this.selected
  };
}`;

/** Items of an evaluated result: DOM nodes become descriptions, everything else its value. */
async function readItems(cdp, remote) {
  const describe = async (objectId) => {
    const desc = await cdp.send('Runtime.callFunctionOn', {
      objectId,
      functionDeclaration: ELEMENT_DESCRIBER,
      returnByValue: true
    });
    return { element: true, value: desc.result && desc.result.value };
  };
  const byValue = async (objectId) => {
    const out = await cdp.send('Runtime.callFunctionOn', {
      objectId,
      functionDeclaration: 'function() { return this; }',
      returnByValue: true
    });
    if (out.exceptionDetails) return { element: false, value: remote.description };
    return { element: false, value: out.result && out.result.value };
  };

  if (remote.subtype === 'node') return [await describe(remote.objectId)];
  if (remote.subtype !== 'array') return [await byValue(remote.objectId)];

  const props = await cdp.send('Runtime.getProperties', { objectId: remote.objectId, ownProperties: true });
  const items = [];
  for (const prop of props.result) {
    if (!/^\d+$/.test(prop.name) || !prop.value) continue;
    if (!prop.value.objectId) {
      items.push({ element: false, value: prop.value.value !== undefined ? prop.value.value : prop.value.unserializableValue });
    } else if (prop.value.subtype === 'node') {
      items.push(await describe(prop.value.objectId));
    } else {
      items.push(await byValue(prop.value.objectId));
    }
  }
  return items;
}

const asText = (value) => (typeof value === 'string' ? value : JSON.stringify(value));

async function readRemote(cdp, remote, fmt) {
  const items = await readItems(cdp, remote);
  const present = (v) => v !== undefined && v !== null && v !== '';

  if (fmt === 'json') {
    // A lone non-element result (script returning an object) is returned as is.
    if (!remote.subtype && items.length === 1) return items[0].value;
    return items.map((i) => i.value);
  }
  if (fmt === 'html') {
    return items.map((i) => (i.element ? i.value && i.value.outerHTML : asText(i.value))).filter(present).join('\n');
  }
  if (fmt === 'markdown') {
    return items.map((i) => {
      if (!i.element) return asText(i.value);
      const e = i.value || {};
      if (e.tagName === 'A' && e.href) return `[${e.textContent}](${e.href})`;
      if (e.tagName && /^H[1-6]$/.test(e.tagName)) return `${'#'.repeat(parseInt(e.tagName[1], 10))} ${e.textContent}`;
      return e.textContent;
    }).filter(present).join('\n\n');
  }
  // text
  return items
    .map((i) => (i.element ? (i.value && typeof i.value.textContent === 'string' ? i.value.textContent.trim() : '') : asText(i.value)))
    .filter(present)
    .join('\n');
}

/**
 * Get element attributes
 */
async function getAttributes(args, context) {
  const { sessionId, selector, xpath, attributes } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  const { objectId } = await findElement(cdp, selector, xpath);

  const attrNames = attributes || ['id', 'class', 'href', 'src', 'alt', 'title', 'name', 'value', 'type', 'data-*'];

  const result = await cdp.send('Runtime.callFunctionOn', {
    objectId,
    functionDeclaration: `function(attrs) {
      const result = {};
      for (const attr of attrs) {
        if (attr === 'data-*') {
          for (const a of this.attributes) {
            if (a.name.startsWith('data-')) result[a.name] = a.value;
          }
        } else {
          result[attr] = this.getAttribute(attr);
        }
      }
      return result;
    }`,
    arguments: [{ value: attrNames }],
    returnByValue: true
  });

  return { success: true, attributes: result.result?.value };
}

/**
 * Get full page content
 */
async function getPageContent(args, context) {
  const { sessionId, format } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  const fmt = format || 'html';

  if (fmt === 'html') {
    const result = await cdp.send('Runtime.evaluate', {
      expression: `document.documentElement.outerHTML`,
      returnByValue: true
    });
    return { success: true, content: result.result?.value, format: 'html' };
  }

  if (fmt === 'text') {
    const result = await cdp.send('Runtime.evaluate', {
      expression: `document.body.innerText`,
      returnByValue: true
    });
    return { success: true, content: result.result?.value, format: 'text' };
  }

  if (fmt === 'markdown') {
    // Simplified markdown conversion
    const result = await cdp.send('Runtime.evaluate', {
      expression: `
        (function() {
          const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
          const texts = [];
          while (walker.nextNode()) {
            const text = walker.currentNode.textContent.trim();
            if (text) texts.push(text);
          }
          return texts.join('\\n\\n');
        })()
      `,
      returnByValue: true
    });
    return { success: true, content: result.result?.value, format: 'markdown' };
  }

  throw new Error(`Unknown format: ${fmt}`);
}

module.exports = {
  extract,
  getAttributes,
  getPageContent
};