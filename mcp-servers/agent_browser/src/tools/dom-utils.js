/**
 * dom-utils.js - Build page-side expressions that look up elements.
 *
 * Selector and XPath strings are embedded with JSON.stringify, which escapes
 * quotes, backslashes and line terminators, so the page receives exactly the
 * string the caller passed and the value can never terminate the literal.
 */

/** JavaScript expression evaluating to the first element matching `selector`. */
function querySelectorExpression(selector) {
  return `document.querySelector(${JSON.stringify(String(selector))})`;
}

/** JavaScript expression evaluating to an array of elements matching `selector`. */
function querySelectorAllExpression(selector) {
  return `Array.from(document.querySelectorAll(${JSON.stringify(String(selector))}))`;
}

/** JavaScript expression evaluating to the first node matching `xpath`. */
function xpathExpression(xpath) {
  return `document.evaluate(${JSON.stringify(String(xpath))}, document, null, ` +
    'XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue';
}

/** JavaScript expression evaluating to an array of nodes matching `xpath`. */
function xpathAllExpression(xpath) {
  return `(function() {
    const result = document.evaluate(${JSON.stringify(String(xpath))}, document, null,
      XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
    const nodes = [];
    for (let i = 0; i < result.snapshotLength; i++) nodes.push(result.snapshotItem(i));
    return nodes;
  })()`;
}

/**
 * Resolve an element by XPath (preferred when both are given) or CSS selector
 * and return its remote objectId, plus its box model when `withBox` is set.
 */
async function findElement(cdp, selector, xpath, { withBox = false } = {}) {
  let expression;
  let description;
  if (xpath) {
    expression = xpathExpression(xpath);
    description = `xpath: ${xpath}`;
  } else if (selector) {
    expression = querySelectorExpression(selector);
    description = `selector: ${selector}`;
  } else {
    throw new Error('Either selector or xpath must be provided');
  }

  const result = await cdp.send('Runtime.evaluate', { expression, returnByValue: false });
  if (result.exceptionDetails) {
    const detail = result.exceptionDetails.exception && result.exceptionDetails.exception.description;
    throw new Error(`Invalid ${description}: ${detail || result.exceptionDetails.text}`);
  }
  const objectId = result.result && result.result.objectId;
  if (!objectId) {
    throw new Error(`Element not found for ${description}`);
  }
  if (!withBox) return { objectId };
  // Elements below the fold have no usable viewport coordinates until they are scrolled in.
  try {
    await cdp.send('DOM.scrollIntoViewIfNeeded', { objectId });
  } catch (e) {
    // Detached or non-scrollable nodes: fall through to the box model lookup.
  }
  let box;
  try {
    box = await cdp.send('DOM.getBoxModel', { objectId });
  } catch (e) {
    throw new Error(`Element has no layout box for ${description}: ${e.message}`);
  }
  return { objectId, box: box.model };
}

/**
 * Bounding rectangle of a CDP box model. Quads are flat [x1, y1, x2, y2, ...]
 * arrays; the content box is preferred, the border box is the fallback.
 * Returns { x, y, width, height } in viewport CSS pixels.
 */
function boxBounds(model) {
  const quad = (model && (model.content || model.border)) || [];
  const xs = [];
  const ys = [];
  for (let i = 0; i + 1 < quad.length; i += 2) {
    xs.push(quad[i]);
    ys.push(quad[i + 1]);
  }
  if (!xs.length || xs.some((v) => !Number.isFinite(v)) || ys.some((v) => !Number.isFinite(v))) {
    throw new Error('Element has no usable layout box');
  }
  const x = Math.min(...xs);
  const y = Math.min(...ys);
  return { x, y, width: Math.max(...xs) - x, height: Math.max(...ys) - y };
}

module.exports = {
  querySelectorExpression,
  querySelectorAllExpression,
  xpathExpression,
  xpathAllExpression,
  findElement,
  boxBounds
};
