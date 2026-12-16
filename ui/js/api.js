'use strict';
/* openCatalog page: helpers and the openHop API. Vanilla JS, no build step, no CDN.
 * Security (DESIGN.md U1-U3): every catalogue/runtime string goes in through
 * textContent or setAttribute; there is no HTML parsing anywhere on this page. */

/* Theme first, before anything paints: openHop keeps the user's theme id in the openhop_theme
 * cookie (same origin as this page). Mirror what openHop does with it: data-theme on <html>, and
 * the "dark" class for every theme but light. Unknown or missing means openHop's default, dark.
 * Re-read when the tab comes back, so a theme change made in openHop follows us here. */
const THEMES = ['light', 'dark', 'midnight', 'cyberpunk', 'dracula', 'nord', 'forest', 'synthwave', 'hacker', 'amoled'];
function themeFromCookie() {
  for (const part of document.cookie.split(';')) {
    const at = part.indexOf('=');
    if (at < 0 || part.slice(0, at).trim() !== 'openhop_theme') continue;
    let v = part.slice(at + 1).trim();
    try { v = decodeURIComponent(v); } catch (_) { /* keep raw */ }
    return THEMES.includes(v) ? v : 'dark';
  }
  return 'dark';
}
function applyTheme() {
  const id = themeFromCookie(), root = document.documentElement;
  if (root.dataset.theme !== id) root.dataset.theme = id;
  root.classList.toggle('dark', id !== 'light');
}
applyTheme();
document.addEventListener('visibilitychange', () => { if (!document.hidden) applyTheme(); });
window.addEventListener('focus', applyTheme);

const PLUGIN_ID = 'opencatalog';
const API_SETTINGS = '/api/plugins/settings';
const API_RUNTIME = '/api/plugins/runtime';
const DEFAULT_CATALOGUE = 'https://raw.githubusercontent.com/texasmesh/opencatalog/main/catalogue.json';
const LOGO_HOSTS = ['raw.githubusercontent.com', 'github.com', 'avatars.githubusercontent.com', 'user-images.githubusercontent.com'];
const ID_RE = /^[a-z0-9][a-z0-9._-]*$/;
const REPO_RE = /^[A-Za-z0-9._-]{1,39}\/[A-Za-z0-9._-]{1,100}$/;

const $ = (s, r = document) => r.querySelector(s);

/* Element builder. Text only (textContent); event handlers via on:{click:fn}.
 * Attribute names that could carry script or styles are refused outright. */
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (/^on/i.test(k) && k !== 'on') throw new Error('inline handlers are not allowed');
    if (k === 'style' || k === 'srcdoc') throw new Error('attribute not allowed: ' + k);
    if (k === 'text') e.textContent = String(v);
    else if (k === 'class') e.className = String(v);
    else if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
    else e.setAttribute(k, v === true ? '' : String(v));
  }
  for (const c of kids.flat(2)) {
    if (c == null || c === false) continue;
    e.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return e;
}

/* Coerce anything from runtime/catalogue to a bounded string. */
function str(v, max = 500) {
  if (typeof v === 'string') return v.length > max ? v.slice(0, max) : v;
  if (typeof v === 'number' && isFinite(v)) return String(v);
  return '';
}
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

/* U2: https only, no credentials, optional host allowlist. Returns href or ''. */
function safeUrl(s, hosts) {
  if (typeof s !== 'string' || s.length > 500) return '';
  let u;
  try { u = new URL(s); } catch (_) { return ''; }
  if (u.protocol !== 'https:' || u.username || u.password) return '';
  if (hosts && !hosts.includes(u.hostname)) return '';
  return u.href;
}
function repoUrl(repo) {
  return typeof repo === 'string' && REPO_RE.test(repo) ? 'https://github.com/' + repo : '';
}
function extLink(href, text, cls) {
  return h('a', { href, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer', class: cls || '', text });
}

// ---------------------------------------------------------------- API (same handling as the OpenBot page)
const TOKEN_KEYS = ['pymc_jwt_token', 'openhop_token', 'auth_token', 'access_token', 'jwt', 'token'];
function getToken() {
  const stores = [];
  for (const get of [() => localStorage, () => sessionStorage, () => parent.localStorage, () => parent.sessionStorage]) {
    try { stores.push(get()); } catch (_) { /* cross-origin or blocked */ }
  }
  for (const s of stores) for (const k of TOKEN_KEYS) {
    try { const v = s.getItem(k); if (v && v.trim()) return v.trim().replace(/^["']|["']$/g, ''); } catch (_) { /* ignore */ }
  }
  return '';
}
function headers() {
  const hd = { Accept: 'application/json', 'Content-Type': 'application/json' };
  const t = getToken();
  if (t) hd.Authorization = 'Bearer ' + t;
  return hd;
}
async function api(method, url, body) {
  let res;
  try {
    res = await fetch(url, { method, headers: headers(), credentials: 'same-origin', cache: 'no-store',
      body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (e) {
    const err = new Error('Cannot reach the repeater (' + e.message + ')');
    err.network = true;
    throw err;
  }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { const e = new Error('Sign-in required. Sign in to openHop, then reload this page.'); e.auth = true; throw e; }
  if (!res.ok || data.success === false) {
    const err = new Error(data.error || data.message || 'HTTP ' + res.status);
    err.status = res.status;
    throw err;
  }
  return data;
}
async function fetchConfig(keepCmd) {
  const r = await api('GET', API_SETTINGS + '?id=' + encodeURIComponent(PLUGIN_ID));
  const c = r.config || r.saved || r.defaults || {};
  const out = JSON.parse(JSON.stringify(isObj(c) ? c : {}));
  if (!keepCmd) delete out._cmd;
  return out;
}
async function postConfig(config) {
  return api('POST', API_SETTINGS, { id: PLUGIN_ID, config, restart: false });
}
async function fetchRuntime() {
  const r = await api('GET', API_RUNTIME + '?id=' + encodeURIComponent(PLUGIN_ID));
  return isObj(r.runtime) ? r.runtime : {};
}

/* app.js fills these in: the repeater's clock, whether a command id is done, a runtime re-read. */
const cmdCtx = { now: () => Date.now(), isProcessed: () => false, refresh: async () => {} };

/* Command id: c-<repeater ms>-<1-16 of [a-z0-9]>. The ms come from the repeater's clock. */
function cmdId() {
  const a = new Uint8Array(8);
  crypto.getRandomValues(a);
  let s = '';
  for (const b of a) s += '0123456789abcdefghijklmnopqrstuvwxyz'[b % 36];
  return 'c-' + Math.round(cmdCtx.now()) + '-' + s;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// A saved _cmd is still pending if the service hasn't processed it AND it is young enough
// to run: the service ignores ids older than 10 min (CMD_MAX_AGE_S), and runtime.json lists
// only the last 50 processed ids, so an old id missing from that list must not block forever.
const CMD_MAX_AGE_MS = 10 * 60 * 1000;
function hasOpenCmd(c) {
  if (!isObj(c) || typeof c.id !== 'string' || !c.id || cmdCtx.isProcessed(c.id)) return false;
  const m = /^c-([0-9]{13})-/.exec(c.id);
  return !!m && cmdCtx.now() - Number(m[1]) <= CMD_MAX_AGE_MS;
}

/* Re-read the saved config, add _cmd, save the lot, so other keys are never clobbered.
 * A _cmd the service hasn't processed yet is never overwritten: wait for it (up to 15 s). */
async function sendCmd(action, args) {
  const deadline = Date.now() + 15000;
  for (;;) {
    const payload = await fetchConfig(true);
    if (!hasOpenCmd(payload._cmd)) {
      const id = cmdId();
      payload._cmd = { id, action, args: args || {} };
      await postConfig(payload);
      return id;
    }
    if (Date.now() > deadline) throw new Error('Another action is still waiting for the service. Try again in a moment.');
    await sleep(1000);
    await cmdCtx.refresh();
  }
}
