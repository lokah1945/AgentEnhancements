#!/usr/bin/env node
'use strict';
/**
 * Install the Chromium builds the locked Playwright version expects, into
 * the directory the AgentEnhancements gateway gives this backend
 * (PLAYWRIGHT_BROWSERS_PATH = <state>/cache/playwright, project_paths.py).
 *
 * A Playwright upgrade changes the browser revision: run this after every
 * `npm ci` here, or launches fail with "Executable doesn't exist".
 */
const { spawnSync } = require('node:child_process');
const path = require('node:path');

const repo = path.resolve(__dirname, '..', '..', '..');

function browsersPath(env = process.env) {
  const state = env.AGENT_ENHANCEMENTS_STATE_DIR || path.join(repo, '.agentenhancements');
  return path.join(path.resolve(state), 'cache', 'playwright');
}

function main() {
  const target = browsersPath();
  // The package's declared bin; `playwright/cli` is not an export since 1.66.
  const manifest = require.resolve('playwright/package.json');
  const cli = path.join(path.dirname(manifest), require(manifest).bin.playwright);
  console.error(`[agent_browser] installing Chromium into ${target}`);
  const result = spawnSync(process.execPath, [cli, 'install', 'chromium', ...process.argv.slice(2)], {
    stdio: 'inherit',
    env: { ...process.env, PLAYWRIGHT_BROWSERS_PATH: target }
  });
  return result.status === null ? 1 : result.status;
}

if (require.main === module) process.exit(main());

module.exports = { browsersPath };
