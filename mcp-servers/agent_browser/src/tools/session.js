/**
 * session.js - Session management MCP tools
 */

const {
  getCDPRouter,
  getSessionManagerInstance,
  closeBrowser,
  activeBrowsers
} = require('../cdp-router-wrapper');
const { sessionNotFound } = require('../errors');

/** The single SessionManager shared with the browser launcher. */
function getSessionManager() {
  return getSessionManagerInstance();
}

/**
 * Create a new browser session
 */
async function sessionCreate(args, context) {
  const { sessionId, persistent, browser, viewport, locale, timezone, proxy } = args;

  const mgr = getSessionManager();
  const result = await mgr.createSession({
    sessionId,
    persistent: persistent !== false,
    browser: browser || 'chrome',
    viewport: viewport || { width: 1920, height: 1080, deviceScaleFactor: 1, isMobile: false, hasTouch: false },
    locale: locale || 'en-US',
    timezone: timezone || 'America/New_York',
    proxy
  });

  return {
    success: true,
    sessionId: result.sessionId,
    metadata: result.metadata,
    profilePath: result.profilePath
  };
}

/**
 * List all sessions
 */
async function sessionList(args, context) {
  const mgr = getSessionManager();
  const sessions = await mgr.listSessions();

  return {
    success: true,
    sessions,
    count: sessions.length
  };
}

/**
 * Get session details
 */
async function sessionGet(args, context) {
  const { sessionId } = args;

  const mgr = getSessionManager();
  try {
    const session = await mgr.getSession(sessionId);
    return { success: true, session };
  } catch (error) {
    if (error.message.includes('not found')) {
      return sessionNotFound(sessionId);
    }
    throw error;
  }
}

/**
 * Delete a session
 */
async function sessionDelete(args, context) {
  const { sessionId, force } = args;

  const mgr = getSessionManager();
  try {
    await mgr.getSession(sessionId);
    if (activeBrowsers.has(sessionId)) {
      await closeBrowser(sessionId);
    }
    await mgr.deleteSession(sessionId, { force });
    return { success: true, sessionId };
  } catch (error) {
    if (error.message.includes('not found')) {
      return sessionNotFound(sessionId);
    }
    throw error;
  }
}

/**
 * Snapshot session state
 */
async function sessionSnapshot(args, context) {
  const { sessionId, includeCookies, includeStorage, includeHistory } = args;

  const mgr = getSessionManager();
  // Live cookies/storage come from CDP only when the browser is running;
  // snapshotting never launches one.
  const router = activeBrowsers.has(sessionId) ? getCDPRouter() : null;
  try {
    const snapshot = await mgr.snapshotSession(sessionId, {
      includeCookies: includeCookies !== false,
      includeStorage: includeStorage !== false,
      includeHistory: includeHistory === true
    }, router);
    return { success: true, snapshot };
  } catch (error) {
    if (error.message.includes('not found')) {
      return sessionNotFound(sessionId);
    }
    throw error;
  }
}

/**
 * Restore session from snapshot
 */
async function sessionRestore(args, context) {
  const { snapshot, newSessionId } = args;

  const mgr = getSessionManager();
  try {
    const result = await mgr.restoreSession(snapshot, newSessionId);
    const restored = {
      success: true,
      sessionId: result.sessionId,
      metadata: result.metadata,
      profilePath: result.profilePath
    };
    if (snapshot && (snapshot.cookies || snapshot.storage)) {
      restored.note = 'Only the session settings (viewport, locale, timezone, proxy) were restored; ' +
        'cookies and storage from the snapshot are not applied to the new profile.';
    }
    return restored;
  } catch (error) {
    if (error.message.includes('not found')) {
      return sessionNotFound(snapshot?.sessionId || 'unknown');
    }
    throw error;
  }
}

/**
 * Close the session's browser; the profile and metadata are kept.
 */
async function sessionClose(args, context) {
  const { sessionId } = args;

  const mgr = getSessionManager();
  try {
    await mgr.getSession(sessionId);
  } catch (error) {
    if (error.message.includes('not found')) {
      return sessionNotFound(sessionId);
    }
    throw error;
  }
  const wasActive = await closeBrowser(sessionId);
  return { success: true, sessionId, wasActive };
}

/**
 * Cleanup orphaned profiles
 */
async function sessionCleanup(args, context) {
  const mgr = getSessionManager();
  const result = mgr.cleanupOrphanedProfiles();

  return {
    success: true,
    ...result
  };
}

module.exports = {
  sessionCreate,
  sessionList,
  sessionGet,
  sessionDelete,
  sessionSnapshot,
  sessionRestore,
  sessionCleanup,
  sessionClose,
  getSessionManager
};