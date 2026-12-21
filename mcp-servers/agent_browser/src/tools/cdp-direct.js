/**
 * cdp-direct.js - Raw CDP access MCP tools
 */

const { getCDPRouter } = require('../cdp-router-wrapper');
const { notificationManager } = require('../notifications');

/**
 * Send raw CDP command
 */
async function cdpSend(args, context) {
  const { sessionId, domain, method, params, target, frameId } = args;

  const router = getCDPRouter();
  const result = await router.sendCDP(sessionId, domain, method, params, target === 'frame' ? { frameId } : {});

  return {
    success: true,
    result
  };
}

/**
 * Evaluate JavaScript in page context
 */
async function cdpEvaluate(args, context) {
  const { sessionId, expression, awaitPromise, returnByValue, target, frameId } = args;

  const router = getCDPRouter();
  const value = await router.evaluate(sessionId, expression, {
    awaitPromise: awaitPromise !== false,
    returnByValue: returnByValue !== false,
    target,
    frameId
  });

  return {
    success: true,
    value
  };
}

/**
 * Subscribe to CDP events
 */
async function cdpSubscribe(args, context) {
  const { sessionId, domain, event, filter } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  // Create a subscription ID
  const subscriptionId = `sub_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`;

  const handler = (...eventArgs) => {
    // Send notification via MCP
    notificationManager.sendNotification(sessionId, 'notifications/cdp_event', {
      subscriptionId,
      domain,
      event,
      data: eventArgs[0],
      timestamp: Date.now()
    });
  };

  cdp.on(`${domain}.${event}`, handler);

  // Store handler for cleanup
  const session = router.getSession(sessionId);
  if (!session.eventHandlers) session.eventHandlers = [];
  session.eventHandlers.push({ domain, event, handler, cdp, subscriptionId });

  return {
    success: true,
    subscribed: true,
    subscriptionId,
    domain,
    event
  };
}

/**
 * Unsubscribe from CDP events
 */
async function cdpUnsubscribe(args, context) {
  const { sessionId, subscriptionId } = args;

  const router = getCDPRouter();
  const session = router.getSession(sessionId);

  if (!session.eventHandlers) {
    return { success: false, error: 'No subscriptions found' };
  }

  const index = session.eventHandlers.findIndex(h => h.subscriptionId === subscriptionId);
  if (index === -1) {
    return { success: false, error: 'Subscription not found' };
  }

  const { domain, event, handler, cdp } = session.eventHandlers[index];
  try {
    cdp.off(`${domain}.${event}`, handler);
  } catch (e) {}

  session.eventHandlers.splice(index, 1);

  return { success: true, subscriptionId };
}

// Global capture registry for network/console captures
const captureRegistry = new Map(); // captureId -> { type, entries, handlers, cdp, sessionId }

const MAX_CAPTURES = 64;
const MAX_CAPTURE_ENTRIES = 10000;
const MAX_BODY_CHARS = 1024 * 1024; // per response body
const MAX_BODY_TOTAL_CHARS = 32 * 1024 * 1024; // per capture
const MAX_TRACKED_REQUESTS = 5000;
const BINARY_MIME = /^(image|audio|video|font)\/|^application\/(octet-stream|zip|gzip|pdf|wasm|x-protobuf)|^application\/font/i;

/** A caller-supplied entry limit, bounded so one capture cannot exhaust memory. */
function entryLimit(requested, fallback) {
  return Number.isInteger(requested) && requested > 0 ? Math.min(requested, MAX_CAPTURE_ENTRIES) : fallback;
}

function assertCaptureRoom() {
  if (captureRegistry.size >= MAX_CAPTURES) {
    throw new Error(`Too many active captures (limit ${MAX_CAPTURES}); stop some with cdp_capture_stop first`);
  }
}

/** Forget a capture's listeners when its tab goes away (the entries stay readable). */
function detachOnClose(cdp, captureId) {
  if (typeof cdp.once !== 'function') return;
  cdp.once('close', () => {
    const capture = captureRegistry.get(captureId);
    if (capture) detachCapture(capture);
  });
}

/**
 * Capture network traffic
 */
async function cdpNetworkCapture(args, context) {
  const { sessionId, filter, maxEntries, includeBody } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');
  assertCaptureRoom();

  // Enable network domain
  await cdp.send('Network.enable');

  const entries = [];
  const max = entryLimit(maxEntries, 500);
  const captureId = `capture_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`;
  const methods = new Map(); // requestId -> method, for the method filter on responses
  let pending = 0; // responses whose body is still being fetched (they hold a slot)
  let bodyChars = 0;

  // Set up listeners
  const requestHandler = (params) => {
    const req = params.request;
    methods.set(params.requestId, req.method);
    if (methods.size > MAX_TRACKED_REQUESTS) methods.delete(methods.keys().next().value);

    if (entries.length + pending >= max) return;
    if (filter) {
      if (filter.urlPattern && !req.url.includes(filter.urlPattern)) return;
      if (filter.method && req.method !== filter.method) return;
      if (filter.resourceType && params.type !== filter.resourceType && req.resourceType !== filter.resourceType) return;
    }

    entries.push({
      type: 'request',
      requestId: params.requestId,
      url: req.url,
      method: req.method,
      headers: req.headers,
      resourceType: params.type || req.resourceType,
      timestamp: params.timestamp,
      timestampMonotonic: Date.now()
    });
  };

  const responseHandler = async (params) => {
    if (entries.length + pending >= max) return;

    const resp = params.response;
    if (filter) {
      if (filter.urlPattern && !resp.url.includes(filter.urlPattern)) return;
      if (filter.method && methods.get(params.requestId) !== filter.method) return;
      if (filter.resourceType && params.type !== filter.resourceType) return;
    }

    pending += 1; // reserve the slot before awaiting, so concurrent responses cannot overshoot max
    let body = null;
    let bodyNote;
    try {
      if (includeBody !== false) {
        if (BINARY_MIME.test(resp.mimeType || '')) {
          bodyNote = 'binary body skipped';
        } else if (bodyChars >= MAX_BODY_TOTAL_CHARS) {
          bodyNote = 'capture body budget exhausted';
        } else {
          try {
            const bodyResult = await cdp.send('Network.getResponseBody', { requestId: params.requestId });
            body = bodyResult.body;
            if (bodyResult.base64Encoded) {
              body = Buffer.from(body, 'base64').toString('utf8');
            }
            if (typeof body === 'string' && body.length > MAX_BODY_CHARS) {
              body = body.slice(0, MAX_BODY_CHARS);
              bodyNote = 'body truncated';
            }
            if (typeof body === 'string') bodyChars += body.length;
          } catch (e) {
            body = { error: e.message };
          }
        }
      }
    } finally {
      pending -= 1;
    }

    const entry = {
      type: 'response',
      requestId: params.requestId,
      url: resp.url,
      status: resp.status,
      statusText: resp.statusText,
      headers: resp.headers,
      mimeType: resp.mimeType,
      body,
      timestamp: params.timestamp,
      timestampMonotonic: Date.now()
    };
    if (bodyNote) entry.bodyNote = bodyNote;
    entries.push(entry);
  };

  cdp.on('Network.requestWillBeSent', requestHandler);
  cdp.on('Network.responseReceived', responseHandler);

  // Store in registry
  captureRegistry.set(captureId, {
    type: 'network',
    entries,
    handlers: { requestHandler, responseHandler },
    cdp,
    sessionId
  });
  detachOnClose(cdp, captureId);

  return {
    success: true,
    captureId,
    entries: 0
  };
}

/** Text form of one Runtime.consoleAPICalled argument. */
function consoleArgText(arg) {
  if (!arg) return '';
  if (arg.value !== undefined) return typeof arg.value === 'string' ? arg.value : JSON.stringify(arg.value);
  if (arg.unserializableValue !== undefined) return String(arg.unserializableValue);
  return arg.description !== undefined ? String(arg.description) : '';
}

/**
 * Capture console messages (Runtime.consoleAPICalled: console.log, warn, error, ...)
 */
async function cdpConsoleCapture(args, context) {
  const { sessionId, maxEntries } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');
  assertCaptureRoom();

  // The Runtime domain is enabled for every tab when its CDP session is created.
  const entries = [];
  const max = entryLimit(maxEntries, 200);
  const captureId = `console_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`;

  const handler = (params) => {
    if (entries.length >= max) return;

    const consoleArgs = Array.isArray(params.args) ? params.args : [];
    entries.push({
      type: params.type,
      text: consoleArgs.map(consoleArgText).join(' '),
      args: consoleArgs.map(a => ({
        type: a.type,
        value: a.value !== undefined ? a.value : (a.unserializableValue !== undefined ? a.unserializableValue : a.description)
      })),
      stackTrace: params.stackTrace,
      timestamp: params.timestamp,
      timestampMonotonic: Date.now()
    });
  };

  cdp.on('Runtime.consoleAPICalled', handler);

  // Store in registry
  captureRegistry.set(captureId, {
    type: 'console',
    entries,
    handlers: { handler },
    cdp,
    sessionId
  });
  detachOnClose(cdp, captureId);

  return {
    success: true,
    captureId,
    entries: 0
  };
}

/** Remove a capture's CDP listeners. */
function detachCapture(capture) {
  try {
    if (capture.type === 'network') {
      capture.cdp.off('Network.requestWillBeSent', capture.handlers.requestHandler);
      capture.cdp.off('Network.responseReceived', capture.handlers.responseHandler);
    } else if (capture.type === 'console') {
      capture.cdp.off('Runtime.consoleAPICalled', capture.handlers.handler);
    }
  } catch (e) {}
}

/**
 * Stop and forget every capture that belongs to a session (called when the
 * session's browser closes). Returns the number of captures stopped.
 */
function stopCapturesForSession(sessionId) {
  let stopped = 0;
  for (const [captureId, capture] of captureRegistry) {
    if (capture.sessionId === sessionId) {
      detachCapture(capture);
      captureRegistry.delete(captureId);
      stopped += 1;
    }
  }
  return stopped;
}

/**
 * Stop a capture and get entries
 */
async function cdpCaptureStop(args, context) {
  const { captureId } = args;

  const capture = captureRegistry.get(captureId);
  if (!capture) {
    return { success: false, error: 'Capture not found' };
  }

  detachCapture(capture);
  const resultEntries = [...capture.entries];
  captureRegistry.delete(captureId);

  return {
    success: true,
    captureId,
    entries: resultEntries,
    count: resultEntries.length
  };
}

/**
 * Get capture entries without stopping
 */
async function cdpCaptureGet(args, context) {
  const { captureId } = args;

  const capture = captureRegistry.get(captureId);
  if (!capture) {
    return { success: false, error: 'Capture not found' };
  }

  return {
    success: true,
    captureId,
    entries: [...capture.entries],
    count: capture.entries.length
  };
}

/**
 * List active captures
 */
async function cdpCaptureList(args, context) {
  const { sessionId } = args;

  const captures = [];
  for (const [id, capture] of captureRegistry) {
    if (!sessionId || capture.sessionId === sessionId) {
      captures.push({
        captureId: id,
        type: capture.type,
        entries: capture.entries.length,
        sessionId: capture.sessionId
      });
    }
  }

  return {
    success: true,
    captures,
    count: captures.length
  };
}

/**
 * Get page metrics (performance, memory, etc.)
 */
async function cdpMetrics(args, context) {
  const { sessionId } = args;

  const router = getCDPRouter();
  const cdp = await router.getPageCDP(sessionId, 'default');

  // Get performance metrics (the domain must be enabled first)
  await cdp.send('Performance.enable');
  const metrics = await cdp.send('Performance.getMetrics');

  // Get memory info
  let memory = null;
  try {
    memory = await cdp.send('Runtime.evaluate', {
      expression: `({
        jsHeapSizeLimit: performance.memory?.jsHeapSizeLimit,
        totalJSHeapSize: performance.memory?.totalJSHeapSize,
        usedJSHeapSize: performance.memory?.usedJSHeapSize
      })`,
      returnByValue: true
    });
  } catch (e) {}

  // Get navigation timing
  const navigation = await cdp.send('Runtime.evaluate', {
    expression: `({
      navigationStart: performance.timing?.navigationStart,
      loadEventEnd: performance.timing?.loadEventEnd,
      domContentLoadedEventEnd: performance.timing?.domContentLoadedEventEnd,
      connectEnd: performance.timing?.connectEnd,
      responseEnd: performance.timing?.responseEnd
    })`,
    returnByValue: true
  });

  return {
    success: true,
    metrics: metrics.metrics,
    memory: memory?.result?.value,
    navigation: navigation?.result?.value
  };
}

module.exports = {
  cdpSend,
  cdpEvaluate,
  cdpSubscribe,
  cdpUnsubscribe,
  cdpNetworkCapture,
  cdpConsoleCapture,
  cdpCaptureStop,
  cdpCaptureGet,
  cdpCaptureList,
  cdpMetrics,
  stopCapturesForSession
};