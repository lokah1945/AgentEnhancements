/**
 * session-manager.js - Persistent browser profile management
 *
 * Handles session lifecycle: create, list, delete, snapshot, restore
 * Profiles stored in checkout-local private AE state.
 */

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const STATE_ROOT = process.env.AGENT_ENHANCEMENTS_STATE_DIR || path.resolve(__dirname, '../../../.agentenhancements');
const DEFAULT_PROFILE_ROOT = path.join(STATE_ROOT, 'cache', 'browser', 'profiles');

/** Orphan cleanup leaves directories younger than this alone (another process may be creating them). */
const ORPHAN_MIN_AGE_MS = 60 * 1000;
const MAX_VIEWPORT_DIMENSION = 16384;

/**
 * Sessions keyed by id. A prototype-less object, so ids such as "constructor",
 * "__proto__" or "toString" are plain keys and never resolve to inherited members.
 */
function toSessionStore(source) {
  return Object.assign(Object.create(null), source || {});
}

/**
 * Reject locale, timezone and viewport values that would make the session
 * impossible to launch later (Playwright and Chromium refuse them at launch).
 */
function validateSessionConfig({ viewport, locale, timezone } = {}) {
  if (timezone !== undefined && timezone !== null) {
    try {
      new Intl.DateTimeFormat('en-US', { timeZone: String(timezone) });
    } catch (e) {
      throw new Error(`Invalid timezone: ${timezone}`);
    }
  }
  if (locale !== undefined && locale !== null) {
    let canonical;
    try {
      canonical = Intl.getCanonicalLocales(String(locale));
    } catch (e) {
      throw new Error(`Invalid locale: ${locale}`);
    }
    if (canonical.length !== 1) throw new Error(`Invalid locale: ${locale}`);
  }
  if (viewport !== undefined && viewport !== null) {
    if (typeof viewport !== 'object' || Array.isArray(viewport)) throw new Error('Invalid viewport: expected an object');
    for (const name of ['width', 'height']) {
      const value = viewport[name];
      if (value === undefined) continue;
      if (!Number.isInteger(value) || value < 1 || value > MAX_VIEWPORT_DIMENSION) {
        throw new Error(`Invalid viewport ${name}: expected an integer between 1 and ${MAX_VIEWPORT_DIMENSION}`);
      }
    }
    if (viewport.deviceScaleFactor !== undefined &&
        !(Number.isFinite(viewport.deviceScaleFactor) && viewport.deviceScaleFactor > 0 && viewport.deviceScaleFactor <= 8)) {
      throw new Error('Invalid viewport deviceScaleFactor: expected a number greater than 0 and at most 8');
    }
  }
}

class SessionManager {
  constructor(options = {}) {
    this.profileRoot = options.profileRoot || DEFAULT_PROFILE_ROOT;
    this.sessionsIndex = path.join(this.profileRoot, 'sessions.json');
    this.ensureDirectories();
    this.sessions = this.loadSessionsIndex();
  }

  ensureDirectories() {
    if (!fs.existsSync(this.profileRoot)) {
      fs.mkdirSync(this.profileRoot, { recursive: true, mode: 0o700 });
    }
    if (fs.lstatSync(this.profileRoot).isSymbolicLink()) throw new Error('Refusing symlinked browser profiles');
    fs.chmodSync(this.profileRoot, 0o700);
  }

  loadSessionsIndex() {
    return toSessionStore(this.readSessionsIndex());
  }

  /** Parsed sessions.json, or null when it is missing or unreadable. */
  readSessionsIndex() {
    try {
      if (fs.existsSync(this.sessionsIndex) && !fs.lstatSync(this.sessionsIndex).isSymbolicLink()) {
        const parsed = JSON.parse(fs.readFileSync(this.sessionsIndex, 'utf8'));
        if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
        console.warn('[SessionManager] Ignoring malformed sessions index');
      }
    } catch (e) {
      console.warn('[SessionManager] Failed to load sessions index:', e.message);
    }
    return null;
  }

  /**
   * Re-read sessions.json so this instance sees sessions written by other
   * SessionManager instances or processes before it reads or rewrites the
   * index. The in-memory copy is kept when the file is missing or unreadable.
   */
  refresh() {
    const onDisk = this.readSessionsIndex();
    if (onDisk) this.sessions = toSessionStore(onDisk);
    return this.sessions;
  }

  saveSessionsIndex() {
    try {
      const temporary = path.join(this.profileRoot, '.sessions-' + crypto.randomBytes(8).toString('hex'));
      try {
        fs.writeFileSync(temporary, JSON.stringify(this.sessions, null, 2), { encoding: 'utf8', mode: 0o600, flag: 'wx' });
        fs.renameSync(temporary, this.sessionsIndex);
      } finally {
        if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
      }
    } catch (e) {
      console.error('[SessionManager] Failed to save sessions index:', e.message);
    }
  }

  generateSessionId() {
    return 'sess_' + crypto.randomBytes(12).toString('hex');
  }

  getProfilePath(sessionId) {
    if (typeof sessionId !== 'string' || sessionId.length > 128 ||
        !/^[A-Za-z0-9_.-]+$/.test(sessionId) || sessionId === '.' || sessionId === '..') {
      throw new Error('Invalid session identifier');
    }
    return path.join(this.profileRoot, sessionId);
  }

  getSessionMetadata(sessionId) {
    this.refresh();
    return this.sessions[sessionId] || null;
  }

  async createSession(config = {}) {
    const sessionId = config.sessionId || this.generateSessionId();
    const persistent = config.persistent !== false;

    const profilePath = this.getProfilePath(sessionId);
    validateSessionConfig(config);
    this.refresh();
    if (this.sessions[sessionId]) {
      throw new Error(`Session already exists: ${sessionId}`);
    }

    // Create profile directory if persistent
    if (persistent) {
      if (!fs.existsSync(profilePath)) {
        fs.mkdirSync(profilePath, { recursive: true });
      }
    }

    const metadata = {
      sessionId,
      createdAt: new Date().toISOString(),
      lastUsedAt: new Date().toISOString(),
      persistent,
      browser: config.browser || 'chrome',
      viewport: config.viewport || { width: 1920, height: 1080, deviceScaleFactor: 1, isMobile: false, hasTouch: false },
      locale: config.locale || 'en-US',
      timezone: config.timezone || 'America/New_York',
      proxy: config.proxy || null,
      profilePath: persistent ? profilePath : null,
      status: 'created',
      tabCount: 0
    };

    this.sessions[sessionId] = metadata;
    this.saveSessionsIndex();

    console.error(`[SessionManager] Created session: ${sessionId} (persistent: ${persistent})`);
    return { sessionId, metadata, profilePath };
  }

  async updateSession(sessionId, updates) {
    this.refresh();
    if (!this.sessions[sessionId]) {
      throw new Error(`Session not found: ${sessionId}`);
    }

    this.sessions[sessionId] = {
      ...this.sessions[sessionId],
      ...updates,
      lastUsedAt: new Date().toISOString()
    };
    this.saveSessionsIndex();
    return this.sessions[sessionId];
  }

  async deleteSession(sessionId, options = {}) {
    this.refresh();
    const session = this.sessions[sessionId];
    if (!session) {
      throw new Error(`Session not found: ${sessionId}`);
    }

    // Delete profile directory if persistent. A session still marked active
    // may be in use by another process, so that needs force.
    if (session.persistent && session.profilePath && fs.existsSync(session.profilePath)) {
      if (options.force || session.status !== 'active') {
        try {
          fs.rmSync(session.profilePath, { recursive: true, force: true });
          console.error(`[SessionManager] Deleted profile: ${session.profilePath}`);
        } catch (e) {
          console.warn('[SessionManager] Failed to delete profile:', e.message);
        }
      } else {
        throw new Error(`Session ${sessionId} is still active. Use force: true or close session first.`);
      }
    }

    delete this.sessions[sessionId];
    this.saveSessionsIndex();

    console.error(`[SessionManager] Deleted session: ${sessionId}`);
    return { success: true, sessionId };
  }

  async listSessions() {
    this.refresh();
    return Object.values(this.sessions).map(s => ({
      sessionId: s.sessionId,
      createdAt: s.createdAt,
      lastUsedAt: s.lastUsedAt,
      persistent: s.persistent,
      browser: s.browser,
      status: s.status,
      tabCount: s.tabCount,
      viewport: s.viewport
    }));
  }

  async getSession(sessionId) {
    this.refresh();
    const session = this.sessions[sessionId];
    if (!session) {
      throw new Error(`Session not found: ${sessionId}`);
    }
    return session;
  }

  async snapshotSession(sessionId, options = {}, cdpRouter = null) {
    const session = await this.getSession(sessionId);
    if (!session.persistent) {
      throw new Error('Cannot snapshot non-persistent session');
    }

    const profilePath = session.profilePath;
    const snapshot = {
      sessionId,
      timestamp: new Date().toISOString(),
      metadata: { ...session }
    };

    // Include cookies if requested - use CDP for live cookies
    if (options.includeCookies !== false && cdpRouter) {
      snapshot.cookies = await this.extractCookiesCDP(cdpRouter, sessionId);
    } else if (options.includeCookies !== false) {
      snapshot.cookies = await this.extractCookies(profilePath);
    }

    // Include localStorage/IndexedDB if requested - use CDP for live storage
    if (options.includeStorage !== false && cdpRouter) {
      snapshot.storage = await this.extractStorageCDP(cdpRouter, sessionId);
    } else if (options.includeStorage !== false) {
      snapshot.storage = await this.extractStorage(profilePath);
    }

    // Include history if requested
    if (options.includeHistory) {
      snapshot.history = await this.extractHistory(profilePath);
    }

    return snapshot;
  }

  /**
   * Extract every cookie of the browser context. Network.getCookies only
   * returns the cookies that apply to the current page URL (none on
   * about:blank), so the context-wide Storage.getCookies is used first.
   */
  async extractCookiesCDP(cdpRouter, sessionId) {
    try {
      const cdp = await cdpRouter.getPageCDP(sessionId, 'default');
      let result;
      try {
        result = await cdp.send('Storage.getCookies');
      } catch (e) {
        result = await cdp.send('Network.getAllCookies');
      }
      return {
        cookies: result.cookies || [],
        count: (result.cookies || []).length
      };
    } catch (e) {
      console.warn('[SessionManager] CDP cookie extraction failed:', e.message);
      return { note: 'Failed to extract cookies via CDP', error: e.message };
    }
  }

  /**
   * Extract localStorage and sessionStorage of the origins the open tabs have
   * loaded, using the DOMStorage domain. IndexedDB is not exported.
   */
  async extractStorageCDP(cdpRouter, sessionId) {
    try {
      const session = cdpRouter.getSession(sessionId);
      const localStorage = {};
      const sessionStorage = {};
      const origins = [];
      const seen = new Set();
      for (const page of cdpRouter.listOpenPages(session)) {
        let origin;
        try {
          const url = new URL(page.url());
          if (url.protocol !== 'http:' && url.protocol !== 'https:') continue;
          origin = url.origin;
        } catch (e) {
          continue;
        }
        if (seen.has(origin)) continue;
        seen.add(origin);
        origins.push(origin);
        try {
          const cdp = await cdpRouter.getPageCDP(sessionId, cdpRouter.getPageId(page));
          await cdp.send('DOMStorage.enable');
          for (const [isLocalStorage, target] of [[true, localStorage], [false, sessionStorage]]) {
            const result = await cdp.send('DOMStorage.getDOMStorageItems', {
              storageId: { securityOrigin: origin, isLocalStorage }
            });
            if (result.entries && result.entries.length > 0) {
              target[origin] = Object.fromEntries(result.entries.map(([key, value]) => [key, value]));
            }
          }
        } catch (e) {
          // This origin's storage is unavailable; the others are still exported.
        }
      }
      return { localStorage, sessionStorage, indexedDB: {}, origins };
    } catch (e) {
      console.warn('[SessionManager] CDP storage extraction failed:', e.message);
      return { note: 'Failed to extract storage via CDP', error: e.message };
    }
  }

  async extractCookies(profilePath) {
    // Cookies are in SQLite database - would need better-sqlite3
    // For now, return placeholder
    return { note: 'Cookies stored in SQLite - use CDP Network.getCookies for live access' };
  }

  async extractStorage(profilePath) {
    const storagePath = path.join(profilePath, 'Default', 'Local Storage');
    if (!fs.existsSync(storagePath)) {
      return { localStorage: {}, indexedDB: {} };
    }

    // LocalStorage files are .ldb (LevelDB) - complex to parse
    // Return placeholder
    return { note: 'LocalStorage/IndexedDB in LevelDB format - use CDP Storage APIs for live access' };
  }

  async extractHistory(profilePath) {
    // History is in SQLite database
    return { note: 'History stored in SQLite - use CDP for live access' };
  }

  /**
   * Recreate a session from a snapshot. Only the session settings (viewport,
   * locale, timezone, proxy) are restored: cookies and storage in the snapshot
   * are not applied, because no browser runs for a restored session yet.
   */
  async restoreSession(snapshot, newSessionId = null) {
    if (!snapshot || typeof snapshot !== 'object' || Array.isArray(snapshot)) {
      throw new Error('snapshot must be an object');
    }
    const sessionId = newSessionId || this.generateSessionId();
    const profilePath = this.getProfilePath(sessionId);
    validateSessionConfig(snapshot.metadata || {});
    this.refresh();
    if (this.sessions[sessionId]) {
      throw new Error(`Session already exists: ${sessionId}`);
    }

    fs.mkdirSync(profilePath, { recursive: true });

    const metadata = {
      sessionId,
      createdAt: new Date().toISOString(),
      lastUsedAt: new Date().toISOString(),
      persistent: true,
      browser: snapshot.metadata?.browser || 'chrome',
      viewport: snapshot.metadata?.viewport || { width: 1920, height: 1080 },
      locale: snapshot.metadata?.locale || 'en-US',
      timezone: snapshot.metadata?.timezone || 'America/New_York',
      proxy: snapshot.metadata?.proxy || null,
      profilePath,
      status: 'restored',
      tabCount: 0,
      restoredFrom: snapshot.sessionId,
      restoredAt: snapshot.timestamp
    };

    this.sessions[sessionId] = metadata;
    this.saveSessionsIndex();

    console.error(`[SessionManager] Restored session: ${sessionId} from ${snapshot.sessionId}`);
    return { sessionId, metadata, profilePath };
  }

  markSessionActive(sessionId) {
    this.refresh();
    if (this.sessions[sessionId]) {
      this.sessions[sessionId].status = 'active';
      this.sessions[sessionId].lastUsedAt = new Date().toISOString();
      this.saveSessionsIndex();
    }
  }

  markSessionClosed(sessionId) {
    this.refresh();
    if (this.sessions[sessionId]) {
      this.sessions[sessionId].status = 'closed';
      this.sessions[sessionId].lastUsedAt = new Date().toISOString();
      this.saveSessionsIndex();
    }
  }

  updateTabCount(sessionId, count) {
    this.refresh();
    if (this.sessions[sessionId]) {
      this.sessions[sessionId].tabCount = count;
      this.saveSessionsIndex();
    }
  }

  /**
   * Remove profile directories that no session references. Refuses to run when
   * the sessions index exists but cannot be read (every profile would look
   * orphaned) and leaves hidden files, non-directories and directories that
   * were created moments ago (a concurrent createSession may not have written
   * its index entry yet) alone.
   */
  cleanupOrphanedProfiles(options = {}) {
    const minAgeMs = Number.isFinite(options.minAgeMs) ? options.minAgeMs : ORPHAN_MIN_AGE_MS;
    if (fs.existsSync(this.sessionsIndex) || this.isSymlink(this.sessionsIndex)) {
      if (!this.readSessionsIndex()) {
        throw new Error('Refusing to clean profiles: the sessions index is unreadable or malformed');
      }
    }
    this.refresh();
    try {
      const dirs = fs.readdirSync(this.profileRoot);
      let cleaned = 0;
      const now = Date.now();

      for (const dir of dirs) {
        if (dir === 'sessions.json' || dir.startsWith('.')) continue;
        if (this.sessions[dir]) continue;
        const fullPath = path.join(this.profileRoot, dir);
        try {
          const stat = fs.lstatSync(fullPath);
          if (!stat.isDirectory() || now - stat.mtimeMs < minAgeMs) continue;
          fs.rmSync(fullPath, { recursive: true, force: true });
          cleaned++;
          console.error(`[SessionManager] Cleaned orphaned profile: ${dir}`);
        } catch (e) {
          console.warn(`[SessionManager] Failed to clean ${dir}:`, e.message);
        }
      }

      return { cleaned };
    } catch (e) {
      console.error('[SessionManager] Cleanup failed:', e.message);
      return { error: e.message };
    }
  }

  isSymlink(file) {
    try {
      return fs.lstatSync(file).isSymbolicLink();
    } catch (e) {
      return false;
    }
  }
}

module.exports = { SessionManager, DEFAULT_PROFILE_ROOT, validateSessionConfig };
