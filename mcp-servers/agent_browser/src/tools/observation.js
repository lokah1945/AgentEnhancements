/**
 * observation.js - Screenshot, PDF, DOM snapshot MCP tools
 */

const { getCDPRouter } = require('../cdp-router-wrapper');
const { findElement, boxBounds } = require('./dom-utils');

/**
 * Take screenshot via CDP
 */
async function screenshot(args, context) {
  const { sessionId, selector, xpath, fullPage, format, quality, clip, omitBackground } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  let screenshotOptions = {
    format: format || 'png',
    fromSurface: true,
    captureBeyondViewport: fullPage || false
  };
  if (screenshotOptions.format === 'jpeg') {
    // CDP only accepts quality for lossy formats.
    screenshotOptions.quality = quality || 90;
  }

  if (omitBackground) {
    screenshotOptions.captureBeyondViewport = false;
    screenshotOptions.format = 'png'; // PNG supports transparency
    delete screenshotOptions.quality;
  }

  if (clip) {
    screenshotOptions.clip = {
      x: clip.x || 0,
      y: clip.y || 0,
      width: clip.width || 1920,
      height: clip.height || 1080,
      scale: clip.scale || 1
    };
  }

  if (selector || xpath) {
    // Element screenshot: the element is scrolled into view, its viewport box is
    // converted to page coordinates (the capture clip is in page space).
    const { box } = await findElement(cdp, selector, xpath, { withBox: true });
    const bounds = boxBounds(box);
    if (!(bounds.width > 0 && bounds.height > 0)) {
      throw new Error('Element has no visible area to screenshot');
    }
    let pageX = 0;
    let pageY = 0;
    try {
      const metrics = await cdp.send('Page.getLayoutMetrics');
      const viewport = metrics.cssVisualViewport || metrics.visualViewport || {};
      pageX = viewport.pageX || 0;
      pageY = viewport.pageY || 0;
    } catch (e) {
      // keep viewport coordinates
    }

    screenshotOptions.clip = {
      x: bounds.x + pageX,
      y: bounds.y + pageY,
      width: bounds.width,
      height: bounds.height,
      scale: 1
    };
  }

  if (screenshotOptions.clip && !omitBackground) {
    // A region outside the visible viewport is only captured with this flag.
    screenshotOptions.captureBeyondViewport = true;
  }

  let result;
  if (omitBackground) {
    // Transparent PNG: drop the default white page background for the capture only.
    let overridden = true;
    try {
      await cdp.send('Emulation.setDefaultBackgroundColorOverride', { color: { r: 0, g: 0, b: 0, a: 0 } });
    } catch (e) {
      overridden = false; // still a valid PNG, just with the default background
    }
    try {
      result = await cdp.send('Page.captureScreenshot', screenshotOptions);
    } finally {
      if (overridden) {
        try {
          await cdp.send('Emulation.setDefaultBackgroundColorOverride', {});
        } catch (e) {
          // the page is gone; nothing to restore
        }
      }
    }
  } else {
    result = await cdp.send('Page.captureScreenshot', screenshotOptions);
  }

  return {
    success: true,
    data: result.data, // Base64 encoded
    format: screenshotOptions.format,
    mimeType: screenshotOptions.format === 'jpeg' ? 'image/jpeg' : 'image/png'
  };
}

/** A PDF margin given in points (string or number) as inches; unset means 0.4 in, "0" means none. */
function marginInches(value) {
  if (value === undefined || value === null || value === '') return 0.4;
  const points = parseFloat(value);
  if (!Number.isFinite(points) || points < 0) throw new Error(`Invalid PDF margin: ${value}`);
  return points / 72;
}

/**
 * Generate PDF via CDP
 */
async function pdf(args, context) {
  const { sessionId, format, printBackground, landscape, margin, scale, paperWidth, paperHeight } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  const paperFormats = {
    'A4': { width: 8.27, height: 11.69 },
    'Letter': { width: 8.5, height: 11 },
    'Legal': { width: 8.5, height: 14 }
  };

  const paper = paperFormats[format || 'A4'] || { width: 8.27, height: 11.69 };

  const pdfOptions = {
    landscape: landscape || false,
    printBackground: printBackground !== false,
    paperWidth: paperWidth || paper.width,
    paperHeight: paperHeight || paper.height,
    marginTop: marginInches(margin?.top),
    marginBottom: marginInches(margin?.bottom),
    marginLeft: marginInches(margin?.left),
    marginRight: marginInches(margin?.right),
    scale: scale || 1,
    preferCSSPageSize: true
  };

  const result = await cdp.send('Page.printToPDF', pdfOptions);

  return {
    success: true,
    data: result.data, // Base64 encoded
    format: 'pdf',
    mimeType: 'application/pdf'
  };
}

/**
 * Capture full DOM snapshot via CDP DOMSnapshot
 */
async function domSnapshot(args, context) {
  const { sessionId, includeStyles, includePaintOrder } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  const snapshot = await cdp.send('DOMSnapshot.captureSnapshot', {
    computedStyles: includeStyles ? ['*'] : [],
    includePaintOrder: includePaintOrder || false,
    includeUserAgentShadowTree: true
  });

  return {
    success: true,
    snapshot: {
      documents: snapshot.documents,
      strings: snapshot.strings,
      computedStyles: snapshot.computedStyles,
      layoutTreeNodes: snapshot.layoutTreeNodes
    }
  };
}

/**
 * Get page HTML
 */
async function getHTML(args, context) {
  const { sessionId } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  const result = await cdp.send('Runtime.evaluate', {
    expression: 'document.documentElement.outerHTML',
    returnByValue: true
  });

  return {
    success: true,
    html: result.result?.value
  };
}

/**
 * Rendered text of the page, or of one element chosen by selector or xpath.
 */
async function getText(args, context) {
  const { sessionId, selector, xpath } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  let result;
  if (selector || xpath) {
    const { objectId } = await findElement(cdp, selector, xpath);
    result = await cdp.send('Runtime.callFunctionOn', {
      objectId,
      functionDeclaration: 'function() { return typeof this.innerText === "string" ? this.innerText : this.textContent; }',
      returnByValue: true
    });
  } else {
    // A document without <body> (XML, about:blank mid-load) has no innerText.
    result = await cdp.send('Runtime.evaluate', {
      expression: 'document.body ? document.body.innerText : ' +
        '(document.documentElement ? document.documentElement.textContent : "")',
      returnByValue: true
    });
  }
  if (result.exceptionDetails) {
    const detail = result.exceptionDetails.exception && result.exceptionDetails.exception.description;
    throw new Error(`get_text failed: ${detail || result.exceptionDetails.text}`);
  }

  return {
    success: true,
    text: result.result?.value ?? ''
  };
}

module.exports = {
  screenshot,
  pdf,
  domSnapshot,
  getHTML,
  getText
};