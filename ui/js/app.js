'use strict';
/* openCatalog page: state, views and polling. Uses helpers from api.js. */

const POLL_MS = 2000, FAST_MS = 700, STALE_S = 20, NO_ANSWER_MS = 45000;
const STAGES = ['downloading', 'verifying', 'removing', 'installing', 'enabling', 'restarting'];
const CORE_STAGES = ['downloading', 'verifying', 'installing'];
const STAGE_LABEL = { downloading: 'Downloading', verifying: 'Verifying', removing: 'Removing old version', installing: 'Installing', enabling: 'Enabling', restarting: 'Restarting', starting: 'Starting', done: 'Done', failed: 'Failed' };
const VIEWS = [['browse', 'Browse'], ['installed', 'Installed'], ['settings', 'Settings'], ['about', 'About']];
const DEFAULT_REPO = 'texasmesh/opencatalog', DEFAULT_REF = 'main';
/* The default before the repos moved (1.2.2 and older saved it): exactly it is the default. */
const LEGACY_REPO = 'zfouts/opencatalog';
const LEGACY_DEFAULT_CATALOGUE = 'https://raw.githubusercontent.com/' + LEGACY_REPO + '/' + DEFAULT_REF + '/catalogue.json';
const canonRepo = (repo, ref) => (repo === LEGACY_REPO && ref === DEFAULT_REF ? DEFAULT_REPO : repo);
/* The catalogue URL a config resolves to, as the service resolves it (resolve_catalogue_source). */
function resolvedSource(c) {
  const t = (k, max) => str(c[k], max).trim();
  const ref = t('catalogue_ref', 100) || DEFAULT_REF;
  return t('catalogue_url', 500) || 'https://raw.githubusercontent.com/' + canonRepo(t('catalogue_repo', 100) || DEFAULT_REPO, ref) + '/' + ref + '/catalogue.json';
}
/* Whether plugin updates allowed for catalogue URL `bound` still apply (catalogue.same_catalogue_url). */
const sameCatalogue = (bound, url) => typeof bound === 'string' && bound !== '' && (bound === url || (bound === LEGACY_DEFAULT_CATALOGUE && url === DEFAULT_CATALOGUE));

let rt = null;               // last runtime.json (object) or null
let rtState = 'loading';     // loading | ok | empty | error
let rtError = '';
// Staleness is judged on the browser's own clock: when did updated_at last change?
// Comparing updated_at with Date.now() would misfire whenever the repeater's clock drifts.
let beatValue = null, beatSeenAt = 0, beatChanged = false;
let view = 'browse';
let filter = { q: '', cat: '' };
let sending = 0;
const pending = new Map();   // cmd id -> {action, plugin_id, at}
const finished = new Map();  // cmd id -> {ok, error}
const jobCmds = new Map();   // cmd id -> {action, args, plugin_id}, for "Try again"
const outcomes = new Map();  // plugin id (or '*') -> {ok, text}
let dismissedJob = '';
let doneAt = { id: '', t: 0 };
let queue = null;            // "Update all": {ids, total, done, cur, curPlugin, sending, failed}
let saveWatch = null;        // after saving a new source: {expected, at, label}
const jobSeen = { id: '', list: [] };
const els = {};              // persistent nodes
const viewApi = Object.create(null);          // per-view {root, update}

// ---------------------------------------------------------------- derived state
const cat = () => (rt && isObj(rt.catalogue) ? rt.catalogue : {});
const entries = () => (Array.isArray(cat().plugins) ? cat().plugins.filter(isObj) : []);
const installedList = () => (rt && Array.isArray(rt.installed) ? rt.installed.filter((p) => isObj(p) && ID_RE.test(str(p.id, 100))) : []);
const sourceOf = () => str(cat().source, 500) || str(cat().url, 500);
const selfId = () => (rt && isObj(rt.self) && str(rt.self.id, 100)) || PLUGIN_ID;
/* openCatalog's own release state: it updates from its GitHub releases, not the catalogue. */
const selfInfo = () => (rt && isObj(rt.self) ? rt.self : {});
const jobOf = () => (rt && isObj(rt.job) ? rt.job : null);
const jobRunning = () => { const j = jobOf(); return !!j && j.stage !== 'done' && j.stage !== 'failed'; };
/* The service's job lock, which an automatic run also holds between and around its jobs. */
const jobBusy = () => jobRunning() || (!!rt && rt.job_busy === true);
const entryOf = (id) => entries().find((x) => str(x.id, 100) === id);
const isUpdatable = (p) => p.managed === true && p.update_available === true;
const byName = (a, b) => (str(a.name, 64) || str(a.id, 100)).localeCompare(str(b.name, 64) || str(b.id, 100));
const nameOf = (id) => { const p = installedList().find((x) => str(x.id, 100) === id), e = entryOf(id); return str(p && p.name, 64) || str(e && e.name, 64) || id; };
const queueBusy = () => !!queue && !queue.failed;
/* The repeater's clock, estimated from its heartbeat. */
const repeaterNow = () => (rt && typeof rt.updated_at === 'number' && beatSeenAt ? Math.round(rt.updated_at * 1000 + (Date.now() - beatSeenAt)) : Date.now());

function serviceStatus() {
  if (rtState === 'loading') return { level: 'load', pill: 'Loading', title: '', msg: '' };
  if (rtState === 'error') return { level: 'bad', pill: 'Offline', title: "Can't reach the repeater", msg: 'Check your connection and that you are signed in to openHop.', detail: rtError };
  if (rtState === 'empty' || !rt || !Object.keys(rt).length) return { level: 'bad', pill: 'Offline', title: "openCatalog isn't running", msg: "It has not reported anything yet. Enable openCatalog on openHop's Plugins page, or restart it.", detail: '' };
  if (Date.now() - beatSeenAt > STALE_S * 1000) return { level: 'bad', pill: 'Offline', title: "openCatalog isn't running", msg: "It hasn't reported in over " + STALE_S + ' seconds. Actions are disabled until it reports again.', detail: '' };
  if (!beatChanged) return { level: 'load', pill: 'Checking', title: 'Checking the openCatalog service…', msg: 'Actions unlock as soon as it reports in, usually within a few seconds.', detail: '' };
  const m = isObj(rt.manager) ? rt.manager : {};
  if (m.reachable === false) return { level: 'warn', pill: 'Limited', title: "Can't reach openHop's plugin manager", msg: "Until it's back, openCatalog can't install or change plugins. You can still browse.", detail: str(m.error, 300) };
  return { level: 'ok', pill: 'Running', title: '', msg: '' };
}
const serviceOk = () => serviceStatus().level === 'ok';
const locked = () => jobBusy() || sending > 0 || pending.size > 0 || queueBusy() || !serviceOk();
function lockReason() {
  const s = serviceStatus();
  if (s.level === 'load') return 'Checking the openCatalog service…';
  if (s.level !== 'ok') return 'The openCatalog service is not available.';
  if (queueBusy()) return 'Updating all plugins.';
  if (jobBusy()) return 'Another job is running.';
  if (sending > 0 || pending.size > 0) return 'Waiting for the previous action to finish.';
  return '';
}

function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - Number(ts));
  if (!isFinite(s)) return 'unknown';
  if (s < 60) return 'just now';
  if (s < 3600) return Math.round(s / 60) + ' min ago';
  if (s < 172800) return Math.round(s / 3600) + ' h ago';
  return Math.round(s / 86400) + ' days ago';
}

// ---------------------------------------------------------------- commands
function describeResult(p, r) {
  const x = isObj(r.result) ? r.result : {};
  switch (p.action) {
    case 'install':
      if (x.adopted === true) return 'openCatalog now manages ' + nameOf(p.plugin_id) + '. Nothing was reinstalled.';
      if (x.adopted === false && p.replace) return 'Reinstalled ' + nameOf(p.plugin_id) + (x.version ? ' (version ' + str(x.version, 40) + ')' : '') + '. openCatalog now manages it.';
      return 'Installed' + (x.version ? ' version ' + str(x.version, 40) : '') + '.';
    case 'update': return 'Updated' + (x.from && x.to ? ' from ' + str(x.from, 40) + ' to ' + str(x.to, 40) : '') + '.';
    case 'enable': return 'Enabled.';
    case 'disable': return 'Disabled.';
    case 'uninstall': return 'Removed.';
    case 'refresh': return 'Catalogue refreshed' + (typeof x.plugins === 'number' ? ': ' + x.plugins + ' plugins.' : '.');
    case 'check_update': return x.update_available === true ? 'openCatalog ' + str(x.latest, 40) + ' is available.' : 'openCatalog is up to date.';
    default: return 'Done.';
  }
}
/* Returns the command id, or '' when it could not be sent. */
async function run(action, args, plugin_id, force) {
  if (!force && locked()) return '';
  const key = plugin_id || '*';
  outcomes.delete(key);
  sending++; render();
  let id = '';
  try {
    id = await sendCmd(action, args);
    pending.set(id, { action, plugin_id: key, at: Date.now(), replace: !!(args && args.replace) });
    jobCmds.set(id, { action, args: args || {}, plugin_id: key });
    if (jobCmds.size > 30) jobCmds.delete(jobCmds.keys().next().value);
  } catch (e) {
    outcomes.set(key, { ok: false, text: 'Could not send the request: ' + e.message });
  } finally { sending--; }
  render(); schedule(FAST_MS);
  return id;
}
function collectResults() {
  const results = rt && rt.mailbox && isObj(rt.mailbox.results) ? rt.mailbox.results : {};
  const job = jobOf();
  for (const [id, p] of [...pending]) {
    const r = results[id];
    if (isObj(r)) {
      pending.delete(id);
      finished.set(id, { ok: r.ok === true, error: str(r.error, 500) });
      if (r.ok === true) outcomes.set(p.plugin_id, { ok: true, text: describeResult(p, r) });
      // A failed job is shown once, in the job panel; a failed release check in the Updates card's banner.
      else if (!(job && job.id === id && job.stage === 'failed') && p.action !== 'check_update') outcomes.set(p.plugin_id, { ok: false, text: str(r.error, 500) || 'The action failed.' });
    } else if (!(job && job.id === id) && Date.now() - p.at > NO_ANSWER_MS) {
      pending.delete(id);
      finished.set(id, { ok: false, error: 'No answer from the openCatalog service.' });
      outcomes.set(p.plugin_id, { ok: false, text: 'No answer from the openCatalog service. Check that it is running, then try again.' });
    }
  }
  if (finished.size > 60) finished.delete(finished.keys().next().value);
}

// "Update all": one update command at a time, the next only after the previous job is done.
function startQueue() {
  if (locked()) return;
  const ids = installedList().filter((p) => isUpdatable(p) && str(p.id, 100) !== selfId()).sort(byName).map((p) => str(p.id, 100));
  if (!ids.length) return;
  queue = { ids, total: ids.length, done: 0, cur: '', curPlugin: '', sending: false, failed: null };
  pumpQueue(); render();
}
function pumpQueue() {
  const q = queue;
  if (!q || q.failed || q.sending) return;
  if (q.cur) {
    if (pending.has(q.cur) || jobBusy()) return;
    const r = finished.get(q.cur);
    if (!r) return;
    if (!r.ok) { q.failed = { name: nameOf(q.curPlugin) }; q.cur = ''; render(); return; }
    q.done++; q.cur = '';
  }
  if (jobBusy()) return;
  if (!q.ids.length) { outcomes.set('update-all', { ok: true, text: 'Updated ' + q.done + (q.done === 1 ? ' plugin.' : ' plugins.') }); queue = null; render(); return; }
  const pid = q.ids.shift();
  q.curPlugin = pid; q.sending = true;
  run('update', { plugin_id: pid }, pid, true).then((id) => {
    q.sending = false;
    if (id) q.cur = id; else { q.failed = { name: nameOf(pid) }; render(); }
  });
}

// ---------------------------------------------------------------- dialogs
/* Resolves true on confirm. `ready()` is re-checked on every input in the dialog. */
function confirmDialog({ title, nodes, confirm, danger, ready }) {
  return new Promise((resolve) => {
    const opener = document.activeElement, openerKey = opener && opener.getAttribute ? opener.getAttribute('data-key') : null;
    const ok = h('button', { type: 'button', class: 'btn primary', text: confirm });
    const cancel = h('button', { type: 'button', class: 'btn', text: 'Cancel' });
    const d = h('dialog', { class: 'dlg', 'aria-labelledby': 'dlg-title' },
      h('h2', { id: 'dlg-title', text: title }), nodes,
      h('div', { class: 'dlg-actions' }, cancel, ok));
    const sync = () => {
      ok.disabled = ready ? !ready() : false;
      ok.className = 'btn ' + ((typeof danger === 'function' ? danger() : danger) ? 'danger solid' : 'primary');
    };
    let result = false;
    ok.addEventListener('click', () => { result = true; d.close(); });
    cancel.addEventListener('click', () => d.close());
    d.addEventListener('input', sync);
    d.addEventListener('change', sync);
    d.addEventListener('close', () => { d.remove(); if (opener && opener.isConnected) opener.focus(); else if (openerKey) focusKey(openerKey); resolve(result); });
    document.body.append(d);
    sync();
    d.showModal();
  });
}
function typedConfirm(id) {
  const input = h('input', { type: 'text', id: 'dlg-typed', autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', inputmode: 'text' });
  const box = h('div', { class: 'field' },
    h('label', { for: 'dlg-typed' }, 'Type ', h('b', { class: 'mono', text: id }), ' to confirm'), input);
  return { input, box, matches: () => input.value.trim() === id };
}
/* Take over a plugin that was installed some other way. */
async function askManage(entry, adoptable) {
  const id = str(entry.id, 100), name = str(entry.name, 64) || id;
  let yes;
  if (adoptable) {
    yes = await confirmDialog({
      title: 'Let openCatalog manage ' + name + '?', confirm: 'Manage',
      nodes: [h('p', { text: 'This is the same release the catalogue lists (checksum matches), so nothing is reinstalled and ' + name + ' keeps running. Afterwards you can update it from here.' })],
    });
  } else {
    const t = typedConfirm(id);
    yes = await confirmDialog({
      title: 'Reinstall ' + name + ' from the catalogue?', confirm: 'Reinstall and manage', ready: t.matches,
      nodes: [h('p', { text: 'The copy on this repeater is not the release the catalogue lists.' }),
        h('ul', { class: 'plain' },
          h('li', { text: 'Its settings and data are kept.' }),
          h('li', { text: 'It is removed and reinstalled, so it is offline briefly.' }),
          h('li', { text: 'You get version ' + str(entry.version, 40) + ' from ' + str(entry.repository, 100) + '.' })), t.box],
    });
  }
  if (yes) run('install', { plugin_id: id, replace: true }, id);
}
async function askRemove(p) {
  const id = str(p.id, 100), name = str(p.name, 64) || id;
  const t = typedConfirm(id);
  const chk = h('input', { type: 'checkbox', id: 'dlg-data' });
  const body = h('p', { text: name + ' will stop and be removed. Its settings and data stay on the repeater; installing it again brings them back.' });
  t.box.hidden = true;
  chk.addEventListener('change', () => {
    t.box.hidden = !chk.checked;
    body.textContent = chk.checked ? "This permanently deletes " + name + "'s settings and data. It can't be undone." : name + ' will stop and be removed. Its settings and data stay on the repeater; installing it again brings them back.';
    if (chk.checked) t.input.focus();
  });
  const yes = await confirmDialog({
    title: 'Remove ' + name + '?', danger: () => chk.checked, confirm: 'Remove plugin', ready: () => !chk.checked || t.matches(),
    nodes: [body, h('label', { class: 'check', for: 'dlg-data' }, chk, h('span', { text: 'Also delete its settings and data' })), t.box],
  });
  if (yes) run('uninstall', { plugin_id: id, delete_data: chk.checked }, id);
}

// ---------------------------------------------------------------- shared pieces
const HUES = 6;
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
const expanded = new Set();  // "view:id" of rows whose drawer is open
let menuOpen = '';           // "view:id" of the row whose ⋯ menu is open
function hueOf(id) { let n = 0; for (const c of id) n = (n * 31 + c.charCodeAt(0)) >>> 0; return n % HUES; }
function logoNode(entry) {
  const name = str(entry.name, 64) || str(entry.id, 100);
  const ph = h('span', { class: 'logo-ph hue-' + hueOf(str(entry.id, 100)), 'aria-hidden': 'true', text: (name.match(/[A-Za-z0-9]/) || ['?'])[0].toUpperCase() });
  const src = safeUrl(entry.logo, LOGO_HOSTS);
  if (!src) return ph;
  const img = h('img', { src, alt: '', width: 32, height: 32, referrerpolicy: 'no-referrer', loading: 'lazy', class: 'logo-img' });
  img.addEventListener('error', () => img.replaceWith(ph));
  return img;
}
/* The drawer's large logo, on the panel surface like openHop's catalogue cards. Same host allowlist (U2). */
function logoBig(entry) {
  const src = entry ? safeUrl(entry.logo, LOGO_HOSTS) : '';
  if (!src) return null;
  const img = h('img', { src, alt: '', referrerpolicy: 'no-referrer', loading: 'lazy', decoding: 'async' });
  const box = h('div', { class: 'logo-big' }, img);
  img.addEventListener('error', () => box.remove());
  return box;
}
function outcomeNode(key) {
  const o = outcomes.get(key);
  if (!o) return null;
  const x = h('button', { type: 'button', class: 'btn ghost sm', 'aria-label': 'Dismiss message', text: 'Dismiss', on: { click: () => { outcomes.delete(key); render(); } } });
  return h('div', { class: 'result ' + (o.ok ? 'ok' : 'bad'), role: o.ok ? 'status' : 'alert' }, h('span', { text: o.text }), x);
}
function lockable(btn) {
  if (locked()) { btn.disabled = true; const r = lockReason(); if (r) btn.title = r; }
  return btn;
}
function btn(text, cls, fn, key, label) {
  return lockable(h('button', { type: 'button', class: 'btn ' + cls, 'data-key': key, 'aria-label': label || null, text, on: { click: fn } }));
}
function focusKey(k) { const n = [...document.querySelectorAll('[data-key]')].find((e) => e.getAttribute('data-key') === k); if (n) n.focus(); }
function pendingFor(id) { return [...pending.values()].find((p) => p.plugin_id === id); }
function busyFor(id) { return !!pendingFor(id) || (jobOf() && jobOf().plugin_id === id && jobRunning()); }
/* The stage text shown on the row being worked on. */
function busyText(id) {
  const j = jobOf();
  if (j && j.plugin_id === id && jobRunning()) return (STAGE_LABEL[j.stage] || 'Working') + '…';
  const p = pendingFor(id);
  return p && ['enable', 'disable', 'uninstall'].includes(p.action) ? 'Working…' : 'Starting…';
}
function emptyBox(title, body, ...extra) {
  return h('div', { class: 'empty' }, h('h3', { text: title }), h('p', { class: 'muted', text: body }), extra);
}
/* LED colour and the words for it. */
function statusOf(p) {
  if (!p) return { led: 'none', text: 'Not installed', word: '' };
  const st = str(p.state, 40).toLowerCase();
  if (p.enabled !== true) return { led: 'off', text: 'Disabled', word: 'Disabled', pill: 'off' };
  if (/^(error|failed|crashed)$/.test(st)) return { led: 'fault', text: cap(st), word: cap(st), pill: 'fault' };
  const word = st === 'running' ? 'Running' : st ? cap(st) : 'Unknown', pill = st === 'running' ? 'ok' : 'off';
  if (isUpdatable(p)) return { led: 'upd', text: word + ', update available', word, pill, upd: true };
  return { led: st === 'running' ? 'ok' : 'off', text: word, word, pill };
}
/* Status pills, uppercase in CSS as openHop shows them ("RUNNING", "UPDATE"). The text stays in sentence case for screen readers. */
const spill = (cls, text) => h('span', { class: 'spill ' + cls, text });
function statusPills(s) {
  return [s.word ? spill(s.pill, s.word) : null, s.upd ? h('span', { class: 'spill upd' }, 'Update', h('span', { class: 'vh', text: ' available' })) : null];
}
const targetOf = (p, e) => (p && str(p.id, 100) === selfId() ? str(selfInfo().latest, 40)
  : str(p && p.catalogue_version, 40) || (e ? str(e.version, 40) : ''));
function versionNode(p, e) {
  if (p && isUpdatable(p) && targetOf(p, e)) return h('span', { class: 'ver upd' }, str(p.version, 40), h('span', { 'aria-hidden': 'true', text: ' → ' }), h('span', { class: 'vh', text: ' to ' }), targetOf(p, e));
  return h('span', { class: 'ver', text: str(p ? p.version : e.version, 40) });
}
/* The one action at the right end of a row. */
function primaryAction(vk, id, name, p, e) {
  if (busyFor(id)) return h('span', { class: 'busy-text', text: busyText(id) });
  if (queue && queue.ids.includes(id)) return spill('off', 'Queued');
  const k = vk + '-act-' + id;
  if (!p) return e ? btn('Install', 'accent', () => run('install', { plugin_id: id }, id), k, 'Install ' + name) : null;
  if (isUpdatable(p)) return btn('Update', 'primary', () => run('update', { plugin_id: id }, id), k, 'Update ' + name + (targetOf(p, e) ? ' to ' + targetOf(p, e) : ''));
  if (p.managed !== true && p.catalogue_older === true) return h('span', { class: 'spill off', text: 'Newer than catalogue', title: 'The installed ' + str(p.version, 40) + ' is newer than the catalogue\'s ' + targetOf(p, e) + ', so openCatalog will not reinstall it. Refresh the catalogue, or wait until it lists this version.' });
  if (p.managed !== true) return e ? btn('Manage', 'accent', () => askManage(e, p.adoptable === true), k, 'Manage ' + name + ' with openCatalog') : null;
  if (p.enabled !== true) return btn('Enable', 'accent', () => run('enable', { plugin_id: id }, id), k, 'Enable ' + name);
  return vk === 'browse' ? spill('ok', 'Installed') : null;
}
const enableIsAction = (p) => p.managed === true && p.enabled !== true && !isUpdatable(p);
/* ⋯ menu: Enable/Disable (unless that is the row's action) and Remove. Arrows move, Escape closes. */
function moreMenu(vk, p) {
  const id = str(p.id, 100), name = str(p.name, 64) || id, key = vk + ':' + id, open = menuOpen === key, mid = 'm-' + vk + '-' + id;
  const enabled = p.enabled === true;
  const acts = [];
  if (p.managed === true && !enableIsAction(p)) acts.push([enabled ? 'Disable' : 'Enable', '', () => run(enabled ? 'disable' : 'enable', { plugin_id: id }, id)]);
  acts.push(['Remove…', 'danger', () => askRemove(p)]);
  const mbKey = vk + '-mb-' + id, miKey = (i) => vk + '-mi-' + id + '-' + i;
  const close = () => { menuOpen = ''; render(); focusKey(mbKey); };
  const openAt = (i) => { menuOpen = key; render(); focusKey(miKey(i)); };
  const items = acts.map(([text, cls, fn], i) => {
    const b = h('button', { type: 'button', role: 'menuitem', tabindex: '-1', class: 'btn ' + cls, 'data-key': miKey(i), text,
      on: { click: () => { if (locked()) return; close(); fn(); } } });
    if (locked()) { b.setAttribute('aria-disabled', 'true'); const r = lockReason(); if (r) b.title = r; }
    return b;
  });
  const menu = open ? h('div', { class: 'menu', role: 'menu', id: mid, 'aria-label': 'Actions for ' + name, on: { keydown: (ev) => {
    const i = items.indexOf(document.activeElement);
    let n = -1;
    if (ev.key === 'ArrowDown') n = (i + 1) % items.length; else if (ev.key === 'ArrowUp') n = (i + items.length - 1) % items.length;
    else if (ev.key === 'Home') n = 0; else if (ev.key === 'End') n = items.length - 1;
    else if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); close(); return; }
    else if (ev.key === 'Tab') { menuOpen = ''; setTimeout(render, 0); return; }
    if (n >= 0) { ev.preventDefault(); items[n].focus(); }
  } } }, items) : null;
  const mb = h('button', { type: 'button', class: 'btn icon more-btn', 'aria-label': 'More actions for ' + name, 'aria-haspopup': 'menu', 'aria-expanded': String(open),
    'aria-controls': open ? mid : null, 'data-key': mbKey, text: '⋯', on: {
      click: () => { if (open) close(); else openAt(0); },
      keydown: (ev) => { if (!open && (ev.key === 'ArrowDown' || ev.key === 'ArrowUp')) { ev.preventDefault(); openAt(ev.key === 'ArrowUp' ? items.length - 1 : 0); } } } });
  return h('div', { class: 'more' + (open ? ' open' : '') }, mb, menu);
}
function takeoverText(p, e) {
  if (!e) return "Installed on this repeater outside openCatalog, and not in this catalogue, so openCatalog can't update it. You can still remove it here.";
  if (p.adoptable === true) return 'Installed on this repeater outside openCatalog. It is the same release the catalogue lists, so Manage only records that openCatalog looks after it: nothing is reinstalled and it keeps running.';
  return 'Installed on this repeater outside openCatalog, and not the release the catalogue lists. Manage reinstalls version ' + str(e.version, 40) + ' from the catalogue and keeps its settings and data.';
}
/* Detail drawer contents, built only while open. */
function drawer(id, e, p) {
  return () => {
    const out = [];
    const big = logoBig(e || p);
    if (big) out.push(big);
    const desc = e ? str(e.description, 2000) : '';
    if (desc) out.push(h('p', { class: 'full', text: desc }));
    if (p && p.managed !== true) out.push(h('p', { class: 'takeover', text: takeoverText(p, e) }));
    const tags = e && Array.isArray(e.tags) ? e.tags.map((t) => str(t, 32)).filter(Boolean).slice(0, 16) : [];
    if (tags.length) out.push(h('ul', { class: 'tags', 'aria-label': 'Tags' }, tags.map((t) => h('li', { text: t }))));
    const facts = [];
    if (p) facts.push('Installed version ' + str(p.version, 40) + '.');
    if (e && (!p || str(e.version, 40) !== str(p.version, 40))) facts.push((p ? 'Catalogue version ' : 'Version ') + str(e.version, 40) + '.');
    if (e && str(e.min_repeater_version, 40)) facts.push('Needs openHop ' + str(e.min_repeater_version, 40) + ' or newer.');
    if (facts.length) out.push(h('p', { class: 'facts', text: facts.join(' ') }));
    const home = e ? safeUrl(e.homepage) : '', repo = e ? repoUrl(e.repository) : '';
    if (home || repo) out.push(h('p', { class: 'links' }, home ? extLink(home, 'Homepage') : null, repo ? extLink(repo, 'Repository') : null));
    out.push(h('p', { class: 'pid', text: 'Plugin id: ' + id }));
    return out;
  };
}
/* One row, shared by Browse and Installed: tile + LED, name over a one-line sub, version, one action, ⋯.
 * The name is the expand button; it stretches over the row so a tap anywhere expands it. */
function item(vk, id, name, o) {
  const key = vk + ':' + id, open = !!o.drawer && expanded.has(key), did = 'd-' + vk + '-' + id;
  const nameNode = o.drawer
    ? h('h4', { class: 'item-name' },
      h('button', { type: 'button', class: 'item-toggle', 'aria-expanded': String(open), 'aria-controls': did, 'data-key': vk + '-tg-' + id,
        on: { click: () => { if (expanded.has(key)) expanded.delete(key); else expanded.add(key); render(); } } },
      h('span', { text: name }), h('span', { class: 'chev', 'aria-hidden': 'true' })),
      o.ledText ? h('span', { class: 'vh', text: ' (' + o.ledText + ')' }) : null)
    : h('h4', { class: 'item-name', text: name });
  return h('li', { class: 'item' + (open ? ' open' : '') },
    h('div', { class: 'item-row' },
      h('span', { class: 'tile' }, o.tile, h('span', { class: 'led ' + o.led, title: o.ledText || null })),
      nameNode, o.version,
      h('p', { class: 'item-sub' + (o.subTitle != null ? ' desc' : '') + (o.subClass ? ' ' + o.subClass : ''), title: o.subTitle || null }, o.sub),
      h('div', { class: 'act' }, o.action),
      o.menu || h('span', { class: 'more' })),
    o.drawer ? h('div', { class: 'drawer', id: did, hidden: !open }, open ? o.drawer() : null) : null,
    outcomeNode(id));
}
const idle = (id) => !busyFor(id) && !(queue && queue.ids.includes(id));

/* Rebuild a container, then put focus back on the control that had it. */
function rebuild(container, nodes) {
  const a = document.activeElement;
  const key = a && container.contains(a) ? a.getAttribute('data-key') : null;
  container.replaceChildren(...nodes.filter(Boolean));
  if (key) { const n = [...container.querySelectorAll('[data-key]')].find((e) => e.getAttribute('data-key') === key); if (n && !n.disabled) n.focus(); }
}

// ---------------------------------------------------------------- Browse
function buildBrowse() {
  const q = h('input', { type: 'search', id: 'q', placeholder: 'Search by name, description or tag', autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', on: { input: (e) => { filter.q = e.target.value; viewApi.browse.update(); } } });
  const search = h('div', { class: 'search' }, h('label', { for: 'q', class: 'vh', text: 'Search plugins' }), q);
  const chips = h('div', { class: 'chips', role: 'group', 'aria-label': 'Category' });
  const heading = h('h3');
  const count = h('p', { role: 'status', 'aria-live': 'polite' });
  const head = h('div', { class: 'list-head' }, heading, count);
  const intro = h('p', { class: 'intro' });
  const top = h('div', { class: 'panel-head' }, h('h2', { class: 'panel-title display', id: 'pt-browse', text: 'Plugin catalogue' }), intro);
  const note = h('div');
  const body = h('div');
  const root = h('section', { class: 'panel', 'aria-labelledby': 'pt-browse' }, top, note, search, chips, head, body);
  const update = () => {
    const all = entries();
    const c = cat();
    const src = sourceOf();
    intro.replaceChildren(...(src ? ['Browse plugins from ', src, ' and install or update them on this repeater.']
      : ['Browse plugins from the catalogue and install or update them on this repeater.']));
    search.hidden = chips.hidden = head.hidden = !all.length;
    const counts = new Map();
    for (const e of all) { const k = str(e.category, 32); if (k) counts.set(k, (counts.get(k) || 0) + 1); }
    const cats = [...counts.keys()].sort();
    if (filter.cat && !cats.includes(filter.cat)) filter.cat = '';
    const chip = (val, label, n) => h('button', { type: 'button', class: 'btn chip', 'aria-pressed': String(filter.cat === val), 'data-key': 'chip-' + val,
      on: { click: () => { filter.cat = val; update(); } } }, h('span', { text: label }), h('span', { class: 'num', text: String(n) }));
    rebuild(chips, [chip('', 'All', all.length), ...cats.map((k) => chip(k, k, counts.get(k)))]);
    const needle = filter.q.trim().toLowerCase();
    const shown = all.filter((e) => (!filter.cat || str(e.category, 32) === filter.cat) && (!needle ||
      [str(e.name, 64), str(e.id, 100), str(e.description, 2000), ...(Array.isArray(e.tags) ? e.tags.map((t) => str(t, 32)) : [])].join('\n').toLowerCase().includes(needle)))
      .sort((a, b) => str(a.name, 64).localeCompare(str(b.name, 64)));
    const nodes = [];
    if (c.error && all.length) nodes.push(h('div', { class: 'banner bad', role: 'alert' }, h('p', null, h('b', { text: 'The last fetch from ' + (sourceOf() || 'the catalogue') + ' failed. ' }), 'Showing the last good copy.'),
      h('details', { class: 'tech' }, h('summary', { text: 'Technical detail' }), h('pre', { class: 'mono', text: str(c.error, 500) })),
      h('div', { class: 'banner-actions' }, btn('Retry', 'sm', () => run('refresh', {}, '*'), 'refresh-banner'))));
    rebuild(note, nodes);
    if (rtState === 'loading' || (rtState !== 'ok' && !all.length)) {
      count.textContent = '';
      body.replaceChildren(emptyBox(rtState === 'loading' ? 'Loading the catalogue…' : 'The catalogue is not available', rtState === 'loading' ? 'One moment.' : 'The page cannot read the openCatalog service yet. See the status at the top.'));
      return;
    }
    heading.textContent = filter.cat ? cap(filter.cat) : 'All plugins';
    count.textContent = all.length ? 'Showing ' + shown.length + ' of ' + all.length + ' plugins' : '';
    if (!all.length) {
      rebuild(body, [h('div', { class: 'empty' }, h('h3', { text: c.error ? 'No catalogue loaded' : 'The catalogue is empty' }),
        h('p', { class: 'muted', text: c.error ? 'Nothing could be fetched from ' + (sourceOf() || 'its source') + ' and nothing is cached.' : 'The catalogue at ' + (sourceOf() || 'its source') + ' was fetched but lists no plugins.' }),
        c.error ? h('details', { class: 'tech left' }, h('summary', { text: 'Technical detail' }), h('pre', { class: 'mono', text: str(c.error, 500) })) : null,
        h('div', { class: 'inline center' }, btn('Retry', 'primary', () => run('refresh', {}, '*'), 'refresh-empty'),
          c.error ? h('button', { type: 'button', class: 'btn', text: 'Check the source in Settings', on: { click: () => go('settings') } }) : null),
        outcomeNode('*'))]);
      return;
    }
    if (!shown.length) {
      rebuild(body, [emptyBox('No plugins match', 'Try a different search or choose All.',
        h('button', { type: 'button', class: 'btn', 'data-key': 'clear', text: 'Clear filters', on: { click: () => { filter = { q: '', cat: '' }; q.value = ''; update(); q.focus(); } } }))]);
      return;
    }
    rebuild(body, [h('ul', { class: 'list', 'aria-labelledby': 'pt-browse' }, shown.map(browseItem))]);
  };
  return { root, update };
}
function browseItem(e) {
  const id = str(e.id, 100), name = str(e.name, 64) || id;
  const p = installedList().find((x) => str(x.id, 100) === id);
  const s = statusOf(p), desc = str(e.description, 2000);
  return item('browse', id, name, {
    tile: logoNode(e), led: s.led, ledText: s.text, sub: desc || 'No description.', subTitle: desc,
    version: versionNode(p, e), action: primaryAction('browse', id, name, p, e),
    menu: p && id !== selfId() && idle(id) ? moreMenu('browse', p) : null, drawer: drawer(id, e, p) });
}

// ---------------------------------------------------------------- Installed
function buildInstalled() {
  const list = h('div');
  const root = h('section', { class: 'panel', 'aria-labelledby': 'pt-installed' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'panel-title display', id: 'pt-installed', text: 'Installed plugins' })), list);
  const update = () => {
    if (rtState === 'loading') { list.replaceChildren(emptyBox('Loading…', 'One moment.')); return; }
    const sId = selfId();
    const all = installedList();
    const mine = all.find((p) => str(p.id, 100) === sId);
    const items = all.filter((p) => str(p.id, 100) !== sId).sort(byName);
    const upd = items.filter(isUpdatable), rest = items.filter((p) => !isUpdatable(p));
    const nodes = [];
    if (queue) nodes.push(queueNode());
    else { const o = outcomeNode('update-all'); if (o) { o.classList.add('view-msg'); nodes.push(o); } }
    const group = (gid, title, n, extra, rows) => h('section', { class: 'group', 'aria-labelledby': gid },
      h('div', { class: 'list-head' }, h('h3', { id: gid }, title + ' ', h('span', { class: 'num muted', text: '(' + n + ')' })), extra),
      h('ul', { class: 'list' }, rows));
    if (upd.length) nodes.push(group('g-upd', 'Updates', upd.length, upd.length > 1 ? btn('Update all', 'primary sm', startQueue, 'upd-all') : null, upd.map(installedItem)));
    if (rest.length) nodes.push(group('g-rest', 'Installed', rest.length, null, rest.map(installedItem)));
    if (!items.length && rtState === 'ok') nodes.push(h('div', { class: 'empty' },
      h('img', { class: 'brand-tile', src: 'logo.png', alt: '', width: 200, height: 200 }),
      h('h3', { text: 'No plugins installed' }), h('p', { class: 'muted', text: 'Plugins you install from the Browse tab appear here.' }),
      h('button', { type: 'button', class: 'btn primary', text: 'Browse the catalogue', on: { click: () => go('browse') } })));
    else if (!items.length) nodes.push(emptyBox(rtState === 'ok' ? 'No plugins installed' : 'Installed plugins are not available', rtState === 'ok' ? 'Plugins you install from the Browse tab appear here.' : 'The page cannot read the openCatalog service yet. See the status at the top.',
      rtState === 'ok' ? h('button', { type: 'button', class: 'btn primary', text: 'Browse the catalogue', on: { click: () => go('browse') } }) : null));
    if (mine) nodes.push(h('section', { class: 'quiet-group', 'aria-label': 'openCatalog itself' }, h('ul', { class: 'list quiet' }, selfItem(mine))));
    rebuild(list, nodes);
  };
  return { root, update };
}
function queueNode() {
  const q = queue;
  if (q.failed) return h('div', { class: 'result bad view-msg', role: 'alert' }, h('span', { text: 'Update all stopped: ' + q.failed.name + ' failed (' + q.done + ' of ' + q.total + ' updated). See the message at the top.' }),
    h('button', { type: 'button', class: 'btn ghost sm', text: 'Dismiss', on: { click: () => { queue = null; render(); } } }));
  const n = Math.min(q.total, q.done + 1);
  return h('div', { class: 'result info view-msg', role: 'status' }, h('span', { text: 'Updating ' + n + ' of ' + q.total + (q.curPlugin ? ': ' + nameOf(q.curPlugin) : '') + '…' }),
    q.ids.length ? h('button', { type: 'button', class: 'btn ghost sm', text: 'Stop after this one', on: { click: () => { q.ids = []; q.total = q.done + 1; render(); } } }) : null);
}
function installedItem(p) {
  const id = str(p.id, 100), name = str(p.name, 64) || id, e = entryOf(id), s = statusOf(p);
  const sub = statusPills(s);
  if (p.managed !== true) sub.push(h('span', { class: 'note', text: e ? 'Not managed by openCatalog' : 'Not managed by openCatalog, not in this catalogue' }));
  return item('installed', id, name, {
    tile: logoNode(e || p), led: s.led, sub, subClass: 'pills', version: versionNode(p, e), action: primaryAction('installed', id, name, p, e),
    menu: idle(id) ? moreMenu('installed', p) : null, drawer: drawer(id, e, p) });
}
function selfItem(p) {
  const id = str(p.id, 100), name = str(p.name, 64) || 'openCatalog', e = entryOf(id);
  const action = busyFor(id) ? h('span', { class: 'busy-text', text: busyText(id) })
    : isUpdatable(p) ? btn('Update', 'primary', () => run('update', { plugin_id: id }, id), 'installed-act-' + id, 'Update ' + name + (targetOf(p, e) ? ' to ' + targetOf(p, e) : '')) : null;
  return item('installed', id, name, {
    tile: h('img', { src: 'icon.png', alt: '', width: 32, height: 32, class: 'logo-img' }), led: statusOf(p).led,
    sub: "This page. It updates from its own GitHub releases. Disable or remove it from openHop's Plugins page.", version: versionNode(p, e), action, menu: null, drawer: null });
}

// ---------------------------------------------------------------- About tab
function buildAbout() {
  // Same wording as the disclaimer on openbot.party, adapted to this page.
  const ext = (href, text) => h('a', { href, text, target: '_blank', rel: 'noopener noreferrer' });
  const notice = h('section', { class: 'panel about-sec disclaimer', 'aria-labelledby': 'st-disclaimer' },
    h('h2', { class: 'panel-title display', id: 'st-disclaimer', text: 'Read this first' }),
    h('p', { text: "openCatalog and every plugin it installs are open-source software with no warranty, and we aren't responsible for what happens when you run them. That includes plugins from our own catalogue. We do everything we can to make sure nothing malicious gets in, and we test and run what we list ourselves. But we're human: mistakes happen, and any software can have bugs or security holes nobody has found yet." }),
    h('p', { text: "openHop plugins aren't sandboxed. They run with your repeater's full permissions, so do your own checks before you install anything. That goes double for other catalogues: if you point openCatalog at a fork of ours or someone else's, we haven't looked at what it lists. Whoever controls a catalogue decides what your repeater installs, so only use one run by someone you trust." }),
    h('p', { class: 'muted' }, 'openCatalog and the opencatalog catalogue are open source under the ',
      ext('https://github.com/texasmesh/openhop-opencatalog-plugin/blob/main/LICENSE', 'MIT license'),
      ", provided as is, with no warranty. We're not affiliated with or endorsed by the openHop project. More at ",
      ext('https://openbot.party', 'openbot.party'), '.'));
  const rest = h('div', { class: 'about-root' });
  const root = h('div', { class: 'stack' }, notice, rest);
  return { root, update: () => renderAbout(rest, { skipDisclaimer: true }) };
}
// ---------------------------------------------------------------- Settings
function buildSettings() {
  const field = (id, type, extra) => h('input', Object.assign({ type, id, autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', inputmode: 'text', 'aria-describedby': id + '-hint ' + id + '-err' }, extra || {}));
  const repo = field('s-repo', 'text', { placeholder: 'alice/my-opencatalog' }), ref = field('s-ref', 'text', { placeholder: 'main' });
  const url = field('s-url', 'text', { inputmode: 'url', placeholder: 'https://example.org/catalogue.json' });
  const hours = field('s-hours', 'number', { min: 1, max: 168, step: 1, inputmode: 'numeric' });
  const mkErr = (id) => h('p', { class: 'err', id: id + '-err' });
  const errs = { repo: mkErr('s-repo'), ref: mkErr('s-ref'), url: mkErr('s-url'), hours: mkErr('s-hours') };
  const saveMsg = h('div', { class: 'result', role: 'status', hidden: true });
  const save = h('button', { type: 'submit', class: 'btn primary', text: 'Save settings', disabled: true, 'aria-describedby': 'save-why' });
  const why = h('p', { class: 'hint', id: 'save-why' });
  const adv = h('details', { class: 'adv' }, h('summary', { text: 'Advanced' }),
    h('div', { class: 'field' }, h('label', { for: 's-url', text: 'Catalogue URL (overrides the repository)' }), url,
      h('p', { class: 'hint', id: 's-url-hint', text: 'Leave empty to use the repository above. Must be https.' }), errs.url));
  const info = h('div', { class: 'status-box' });
  let loaded = false, saving = false, base = null, loadErr = '';
  const values = () => ({ repo: repo.value.trim(), ref: ref.value.trim(), url: url.value.trim(), hours: Number(hours.value) });
  const expectedSource = (v) => (v.url ? v.url : canonRepo(v.repo, v.ref) + '@' + v.ref);

  const setErr = (input, el, msg) => { el.textContent = msg; input.setAttribute('aria-invalid', msg ? 'true' : 'false'); return !msg; };
  const check = () => {
    let ok = true;
    const r = repo.value.trim(), f = ref.value.trim(), u = url.value.trim();
    ok = setErr(repo, errs.repo, !r ? 'Enter the repository as owner/repo.' : r.length > 100 || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(r) ? 'Use the form owner/repo, for example alice/my-opencatalog.' : '') && ok;
    ok = setErr(ref, errs.ref, !f ? 'Enter a branch or tag name, for example main.' : !/^[A-Za-z0-9._/-]{1,100}$/.test(f) || f.includes('..') || f.includes('//') || f.startsWith('/') || f.endsWith('/') ? 'Letters, numbers, . _ - and / only, up to 100 characters, no "..", no leading or trailing "/".' : f.startsWith('refs/') || f.startsWith('pull/') || /^[0-9a-fA-F]{7,40}$/.test(f) ? "Use a branch or tag name, e.g. main or v1.2. Commit IDs and refs/… paths aren't allowed." : '') && ok;
    let um = '';
    if (u) {
      let p = null; try { p = new URL(u); } catch (_) { /* invalid */ }
      if (u.length > 500) um = 'The URL is too long (500 characters at most).';
      else if (!p) um = 'This is not a valid URL. Example: https://example.org/catalogue.json';
      else if (p.protocol !== 'https:') um = 'The catalogue URL must start with https://';
      else if (p.username || p.password) um = 'Remove the user name or password from the URL.';
    }
    if (um) adv.open = true;
    ok = setErr(url, errs.url, um) && ok;
    const n = Number(hours.value);
    ok = setErr(hours, errs.hours, hours.value.trim() === '' || !Number.isInteger(n) || n < 1 || n > 168 ? 'Enter a whole number of hours from 1 to 168.' : '') && ok;
    const v = values();
    const changed = !base || v.repo !== base.repo || v.ref !== base.ref || v.url !== base.url || v.hours !== base.hours;
    save.disabled = !ok || !loaded || saving || !changed;
    why.textContent = !loaded ? (loadErr || 'Loading your settings…') : saving ? 'Saving…' : !ok ? 'Fix the highlighted fields to save.' : !changed ? 'No changes to save.' : '';
    return ok;
  };
  for (const i of [repo, ref, url, hours]) i.addEventListener('input', check);
  const reset = h('button', { type: 'button', class: 'link', text: 'Use the default', on: { click: () => { repo.value = DEFAULT_REPO; ref.value = DEFAULT_REF; url.value = ''; check(); } } });

  const form = h('form', { class: 'sub stack', novalidate: true, 'aria-labelledby': 'st-source', on: { submit: async (ev) => {
    ev.preventDefault();
    if (!check() || saving) return;
    saving = true; save.classList.add('busy'); save.disabled = true; saveMsg.hidden = true; saveWatch = null;
    const v = values();
    try {
      const cfg = await fetchConfig(true);
      if (cfg._cmd && !hasOpenCmd(cfg._cmd)) delete cfg._cmd; // keep a command the service hasn't processed yet
      const before = sourceOf();
      cfg.catalogue_repo = v.repo; cfg.catalogue_ref = v.ref; cfg.catalogue_url = v.url; cfg.refresh_hours = v.hours;
      await postConfig(cfg);
      base = v;
      const expected = expectedSource(v);
      if (expected === before) { saveMsg.className = 'result ok'; saveMsg.textContent = 'Saved. The catalogue source is unchanged.'; }
      else { saveWatch = { expected, at: repeaterNow() }; watchSave(); }
    } catch (e) { saveMsg.className = 'result bad'; saveMsg.textContent = 'Not saved: ' + e.message; }
    saving = false; save.classList.remove('busy'); saveMsg.hidden = false; check();
    if (saveWatch) schedule(FAST_MS);
  } } },
    h('h3', { id: 'st-source', text: 'Catalogue source' }),
    h('div', { class: 'field' }, h('label', { for: 's-repo', text: 'Catalogue repository' }), repo,
      h('p', { class: 'hint', id: 's-repo-hint' }, 'GitHub owner/repo. ', extLink('https://github.com/texasmesh/opencatalog', 'Fork texasmesh/opencatalog'), ' to run your own catalogue. Only use catalogues you trust: whatever they list can be installed on this repeater.'), errs.repo),
    h('div', { class: 'field narrow' }, h('label', { for: 's-ref', text: 'Branch or tag' }), ref,
      h('p', { class: 'hint', id: 's-ref-hint', text: 'Default: main.' }), errs.ref),
    reset, adv,
    h('div', { class: 'field narrow' }, h('label', { for: 's-hours', text: 'Refresh every (hours)' }), hours,
      h('p', { class: 'hint', id: 's-hours-hint', text: 'How often the catalogue is re-fetched. 1 to 168.' }), errs.hours),
    h('div', { class: 'form-actions' }, save, why), saveMsg);

  /* After a save with a new source the service fetches at once: show that until it has. */
  function watchSave() {
    if (!saveWatch) return;
    const c = cat(), w = saveWatch;
    saveMsg.hidden = false;
    if (sourceOf() === w.expected && (Number(c.fetched_at) * 1000 > w.at || c.error)) {
      saveMsg.className = 'result ' + (c.error ? 'bad' : 'ok');
      saveMsg.textContent = c.error ? "Saved, but couldn't load " + w.expected + ': ' + str(c.error, 300)
        : 'Saved. Loaded ' + entries().length + (entries().length === 1 ? ' plugin' : ' plugins') + ' from ' + w.expected + '.';
      saveWatch = null;
    } else if (repeaterNow() - w.at > 60000) {
      saveMsg.className = 'result bad';
      saveMsg.textContent = 'Saved, but the service has not fetched ' + w.expected + ' yet. Check that it is running, then use "Refresh catalogue now".';
      saveWatch = null;
    } else { saveMsg.className = 'result info'; saveMsg.textContent = 'Saved. Fetching ' + w.expected + '…'; }
  }

  // Updates: openCatalog's own release (from GitHub) and the two auto-update toggles.
  const autoSelf = h('input', { type: 'checkbox', id: 's-auto-self', 'aria-describedby': 's-auto-self-hint' });
  const autoPlugins = h('input', { type: 'checkbox', id: 's-auto-plugins', 'aria-describedby': 's-auto-plugins-hint' });
  const updInfo = h('div', { class: 'status-box' });
  const updActs = h('div', { class: 'stack' });
  const updMsg = h('div', { class: 'result', role: 'status', hidden: true });
  const updSave = h('button', { type: 'submit', class: 'btn primary', text: 'Save update settings', disabled: true, 'aria-describedby': 'upd-why' });
  const updWhy = h('p', { class: 'hint', id: 'upd-why' });
  let updLoaded = false, updSaving = false, updBase = null, lastPaused = null;
  const updValues = () => ({ self: autoSelf.checked, plugins: autoPlugins.checked });
  const updCheck = () => {
    const v = updValues(), changed = !updBase || v.self !== updBase.self || v.plugins !== updBase.plugins;
    updSave.disabled = !updLoaded || updSaving || !changed;
    updWhy.textContent = !updLoaded ? (loadErr || 'Loading your settings…') : updSaving ? 'Saving…' : !changed ? 'No changes to save.' : '';
  };
  for (const i of [autoSelf, autoPlugins]) i.addEventListener('change', updCheck);
  const toggle = (input, id, label, hint) => h('div', { class: 'field' },
    h('label', { class: 'check toggle', for: id }, input, h('span', { text: label })),
    typeof hint === 'string' ? h('p', { class: 'hint toggle-hint', id: id + '-hint', text: hint }) : hint);
  const pluginsHint = h('p', { class: 'hint toggle-hint', id: 's-auto-plugins-hint' });
  const updForm = h('form', { class: 'stack', novalidate: true, on: { submit: async (ev) => {
    ev.preventDefault();
    if (updSaving || !updLoaded) return;
    updSaving = true; updSave.classList.add('busy'); updMsg.hidden = true; updCheck();
    const v = updValues();
    try {
      const cfg = await fetchConfig(true);
      if (cfg._cmd && !hasOpenCmd(cfg._cmd)) delete cfg._cmd; // keep a command the service hasn't processed yet
      cfg.auto_update_self = v.self; cfg.auto_update_plugins = v.plugins;
      // Plugin updates are allowed for this catalogue only: a later source change pauses them.
      // Bound only when this save turns it on (consent for this catalogue); a save of the other
      // toggle keeps the existing binding, so it can never re-bind a paused toggle silently.
      if (v.plugins && !updBase.plugins) cfg.auto_update_plugins_source = resolvedSource(cfg);
      else if (!v.plugins) delete cfg.auto_update_plugins_source;
      await postConfig(cfg);
      updBase = v;
      updMsg.className = 'result ok';
      updMsg.textContent = 'Saved. ' + (v.self || v.plugins ? 'Automatic updates run after each catalogue refresh or release check.' : 'Nothing updates without you.');
    } catch (e) { updMsg.className = 'result bad'; updMsg.textContent = 'Not saved: ' + e.message; }
    updSaving = false; updSave.classList.remove('busy'); updMsg.hidden = false; updCheck();
  } } },
    h('fieldset', { class: 'plain' }, h('legend', { text: 'Automatic updates' }),
      toggle(autoSelf, 's-auto-self', 'Update openCatalog automatically', 'Installs a newer openCatalog release from GitHub 24 hours after it or its files were published; openCatalog restarts to finish.'),
      toggle(autoPlugins, 's-auto-plugins', 'Update managed plugins automatically', pluginsHint)),
    h('div', { class: 'form-actions' }, updSave, updWhy), updMsg);

  const refreshBtnHost = h('div');
  const disclaimer = h('p', { class: 'sub muted disclaimer' }, 'Read this first: no warranty, and plugins are not sandboxed. ',
    h('a', { href: '#about', text: 'Read the full notice on the About tab.', on: { click: (e) => { e.preventDefault(); go('about', true); } } }));
  const root = h('section', { 'aria-labelledby': 'pt-settings', class: 'panel' },
    h('div', { class: 'panel-head' }, h('h2', { class: 'panel-title display', id: 'pt-settings', text: 'Settings' })), form,
    h('section', { class: 'sub stack', 'aria-labelledby': 'st-status' }, h('h3', { id: 'st-status', text: 'Catalogue status' }), info, refreshBtnHost),
    h('section', { class: 'sub stack', 'aria-labelledby': 'st-updates' }, h('h3', { id: 'st-updates', text: 'Updates' }), updInfo, updActs, updForm),
    disclaimer);

  fetchConfig().then((c) => {
    ref.value = str(c.catalogue_ref, 100) || DEFAULT_REF;
    repo.value = canonRepo(str(c.catalogue_repo, 100).trim() || DEFAULT_REPO, ref.value.trim());
    url.value = str(c.catalogue_url, 500);
    if (url.value) adv.open = true;
    hours.value = Number.isInteger(c.refresh_hours) ? c.refresh_hours : 6;
    base = values();
    loaded = true; check();
    autoSelf.checked = c.auto_update_self === true;
    // On only while it is bound to the catalogue configured now (the service pauses it otherwise).
    autoPlugins.checked = c.auto_update_plugins === true && sameCatalogue(c.auto_update_plugins_source, resolvedSource(c));
    updBase = updValues(); updLoaded = true; updCheck();
  }).catch((e) => { loadErr = 'Could not load the settings: ' + e.message; errs.repo.textContent = loadErr; check(); updCheck(); });
  check(); updCheck();

  const update = () => {
    watchSave();
    const c = cat();
    const warns = Array.isArray(c.warnings) ? c.warnings.map((w) => str(w, 300)).filter(Boolean) : [];
    const nodes = [
      h('dl', { class: 'kv' },
        h('dt', { text: 'Source' }), h('dd', { text: sourceOf() || 'Not reported yet' }),
        h('dt', { text: 'Active URL' }), h('dd', { text: str(c.url, 500) || 'Not reported yet' }),
        h('dt', { text: 'Last fetched' }), h('dd', { title: c.fetched_at ? new Date(Number(c.fetched_at) * 1000).toLocaleString() : null, text: c.fetched_at ? ago(c.fetched_at) : 'Not fetched yet' }),
        h('dt', { text: 'Plugins listed' }), h('dd', { text: String(entries().length) })),
    ];
    if (c.error) nodes.push(h('div', { class: 'banner bad', role: 'alert' }, h('b', { text: 'Fetch error: ' }), str(c.error, 500)));
    if (warns.length) nodes.push(h('div', { class: 'banner warn' }, h('b', { text: warns.length + (warns.length === 1 ? ' catalogue entry was skipped' : ' catalogue entries were skipped') }),
      h('ul', null, warns.slice(0, 50).map((w) => h('li', { text: w })))));
    if (!c.error && !warns.length && c.fetched_at) nodes.push(h('p', { class: 'muted small', text: 'No errors or warnings.' }));
    rebuild(info, nodes);
    rebuild(refreshBtnHost, [btn('Refresh catalogue now', '', () => run('refresh', {}, '*'), 'refresh'), h('p', { class: 'muted small', text: 'At most once a minute; sooner returns the cached list.' }), outcomeNode('*')]);

    const me = selfInfo(), sid = selfId();
    const running = str(me.version, 40) || str(rt && rt.version, 40), latest = str(me.latest, 40);
    const checked = me.checked_at != null && Number.isFinite(Number(me.checked_at));
    const newest = me.update_available === true ? latest + ' is available' : latest ? 'Up to date' + (latest !== running ? ' (newest release ' + latest + ')' : '') : checked ? 'No release found' : 'Not checked yet';
    const repo = repoUrl(str(me.repository, 140));
    const unodes = [h('dl', { class: 'kv' },
      h('dt', { text: 'Running version' }), h('dd', { text: running || 'Not reported yet' }),
      h('dt', { text: 'Newest release' }), h('dd', { text: newest }),
      h('dt', { text: 'Last checked' }), h('dd', { title: checked ? new Date(Number(me.checked_at) * 1000).toLocaleString() : null, text: checked ? ago(me.checked_at) : 'Not checked yet' }),
      h('dt', { text: 'Updates from' }), h('dd', null, repo ? extLink(repo + '/releases', str(me.repository, 140) + ' releases') : 'GitHub releases'))];
    const lu = isObj(me.last_update) ? me.last_update : null;
    if (lu && str(lu.to, 40)) unodes[0].append(h('dt', { text: 'Last update' }), h('dd', { text: str(lu.from, 40) + ' → ' + str(lu.to, 40) + (lu.auto === true ? ', automatically' : '') + (Number.isFinite(Number(lu.at)) ? ', ' + ago(lu.at) : '') }));
    if (me.error) unodes.push(h('div', { class: 'banner bad', role: 'alert' }, h('b', { text: "Couldn't check for updates: " }), str(me.error, 500)));
    // S7: automatic self-updates wait 24 h after GitHub published the release; Update now doesn't.
    if (me.update_available === true && me.auto_update_self === true) {
      const at = Number(me.auto_install_at);
      unodes.push(h('p', { class: 'muted small', text: me.auto_install_at != null && Number.isFinite(at)
        ? latest + ' is available. It installs automatically from ' + new Date(at * 1000).toLocaleString() + ' (24 hours after it was published or its files last changed), or now with Update now.'
        : latest + " is available. It won't install automatically because GitHub didn't say when it or its files were published; use Update now." }));
    }
    const paused = me.auto_update_plugins_paused === true;
    // The service paused it (the catalogue changed since it was turned on): show it off, as
    // the service treats it, so a save can only turn it on again by a fresh tick here.
    if (paused && lastPaused !== true && updLoaded && !updSaving && updBase && updBase.plugins && autoPlugins.checked) {
      autoPlugins.checked = false; updBase = Object.assign({}, updBase, { plugins: false }); updCheck();
    }
    if ('auto_update_plugins_paused' in me) lastPaused = paused;
    if (paused) unodes.push(h('div', { class: 'banner warn', role: 'status' }, ...(me.auto_update_plugins_paused_why === 'source_changed'
      ? [h('b', { text: 'Automatic plugin updates paused: the catalogue changed. ' }), 'Turn on "Update managed plugins automatically" again to allow updates from ', h('span', { class: 'src', text: sourceOf() || 'the new catalogue' }), '.']
      : [h('b', { text: 'Automatic plugin updates are paused ' }), 'until you turn them on again on this page. Turning them on allows updates from ', h('span', { class: 'src', text: sourceOf() || 'the current catalogue' }), '.'])));
    pluginsHint.textContent = 'Installs newer versions that ' + (sourceOf() || 'the catalogue') + ' lists for the plugins openCatalog manages, stable releases only; plugins installed some other way are never touched.';
    rebuild(updInfo, unodes);
    rebuild(updActs, [h('div', { class: 'inline' },
      me.update_available === true ? (busyFor(sid) ? h('span', { class: 'busy-text', text: busyText(sid) }) : btn('Update now', 'primary', () => run('update', { plugin_id: sid }, sid), 'self-update', 'Update openCatalog to ' + latest)) : null,
      pendingFor('self-check') ? h('span', { class: 'busy-text', role: 'status', text: 'Checking…' }) : btn('Check now', '', () => run('check_update', {}, 'self-check'), 'self-check')),
    h('p', { class: 'muted small', text: 'openCatalog checks GitHub every 6 hours and when you open this page. Check now works at most once a minute. The catalogue\'s copy of openCatalog is only for new installs.' }),
    outcomeNode('self-check'), outcomeNode(sid)]);
  };
  return { root, update };
}

// ---------------------------------------------------------------- shell
function banners() {
  const out = [];
  const s = serviceStatus();
  if (s.level === 'load' && s.title) out.push(h('div', { class: 'banner info', role: 'status' }, h('b', { text: s.title }), ' ', s.msg));
  else if (s.level === 'bad' || s.level === 'warn') out.push(h('div', { class: 'banner ' + (s.level === 'bad' ? 'bad' : 'warn'), role: 'alert' },
    h('p', { class: 'banner-title' }, h('b', { text: s.title })), h('p', { text: s.msg }),
    s.detail ? h('details', { class: 'tech' }, h('summary', { text: 'Technical detail' }), h('pre', { class: 'mono', text: s.detail })) : null,
    h('div', { class: 'banner-actions' },
      h('button', { type: 'button', class: 'btn sm', text: 'Retry now', on: { click: () => poll() } }),
      h('a', { class: 'btn sm', href: '/plugins', target: '_top', text: "Open openHop's Plugins page" }))));
  const kind = rt && isObj(rt.catalogue) ? rt.catalogue.kind : '';
  if (kind === 'url' || (!kind && rt && isObj(rt.catalogue) && rt.catalogue.default_url === false))
    out.push(h('div', { class: 'banner warn', role: 'alert' }, h('b', { text: 'Custom catalogue URL. ' }),
      'Plugins here come from ', h('span', { class: 'src', text: sourceOf() || 'a URL you set' }), ', not the default catalogue. Anything it lists can be installed with full access to this repeater. Only continue if you trust it.'));
  else if (kind === 'repo')
    out.push(h('div', { class: 'banner warn', role: 'alert' }, h('b', { text: 'Custom catalogue. ' }),
      'Plugins here come from ', h('span', { class: 'src', text: sourceOf() }), ', not the default catalogue. Anything it lists can be installed with full access to this repeater. Only use catalogues you trust.'));
  return out;
}

/* Plain-language headline for a failed job, chosen by the kind of failure. */
function failureHeadline(j, name) {
  const err = str(j.error, 500), fs = str(j.failed_stage, 20);
  if (/sha-?256|checksum|mismatch/i.test(err)) return "The download didn't match " + (str(j.plugin_id, 100) === selfId() ? "the release's" : "the catalogue's") + ' checksum, so nothing was installed.';
  if (fs === 'downloading' || /download|timed out|timeout|HTTP \d{3}|unreachable|connection/i.test(err) && fs !== 'installing') return "Couldn't download " + name + '. Check the repeater\'s internet connection and try again.';
  if (/version|downgrade|newer|requires|min_repeater/i.test(err) && (fs === 'verifying' || !fs)) return "The version check failed, so " + name + ' was left as it was.';
  return "openHop's plugin manager reported an error" + (fs && STAGE_LABEL[fs] ? ' while ' + STAGE_LABEL[fs].toLowerCase() : '') + '.';
}
function observeJob() {
  const j = jobOf();
  if (!j) return;
  const id = str(j.id, 60);
  if (id !== jobSeen.id) { jobSeen.id = id; jobSeen.list = []; }
  for (const s of [j.stage, j.failed_stage]) if (STAGES.includes(s) && !jobSeen.list.includes(s)) jobSeen.list.push(s);
  if (j.stage === 'done' && doneAt.id !== id) doneAt = { id, t: Date.now() };
  if (j.stage === 'done' && Date.now() - doneAt.t > 8000) dismissedJob = id;
}
function jobStages(j) {
  // job.stages is the service's ordered list for this job (ends in "done"); ["done"] alone means an adopt: no progress list.
  const given = Array.isArray(j.stages) && j.stages.length ? j.stages.filter((s) => STAGES.includes(s)) : null;
  const set = given || CORE_STAGES.concat(jobSeen.list);
  return STAGES.filter((s) => set.includes(s));
}
let jobDetails = '';         // job id whose failure details are shown
/* The job strip in the sticky header: a segmented signal meter, one bar per stage, and a one-line label. */
function jobPanel() {
  const j = jobOf();
  if (!j || (!jobRunning() && str(j.id, 60) === dismissedJob)) return [];
  const failed = j.stage === 'failed', done = j.stage === 'done', running = !failed && !done;
  const jid = str(j.id, 60);
  const name = str(j.plugin_name, 64) || nameOf(str(j.plugin_id, 100)) || 'plugin';
  const cmd = jobCmds.get(jid);
  const action = str(j.action, 20);
  const replacing = (cmd && cmd.args.replace) || jobSeen.list.includes('removing');
  const auto = j.auto === true, how = auto ? ' automatically' : '';
  const verb = action === 'update' ? ['Updating', 'Update', 'Updated ' + name] : replacing ? ['Reinstalling', 'Reinstall', 'Reinstalled ' + name]
    : cmd && cmd.args.replace ? ['Taking over', 'Take over', 'openCatalog now manages ' + name] : ['Installing', 'Install', 'Installed ' + name];
  const stages = jobStages(j);
  const at = stages.indexOf(j.stage), fat = stages.indexOf(str(j.failed_stage, 20));
  const segs = stages.map((s, i) => {
    let c = '';
    if (done) c = 'did';
    else if (failed) c = fat < 0 ? '' : i < fat ? 'did' : i === fat ? 'fail' : '';
    else c = i < at ? 'did' : i === at ? 'now' : '';
    const state = { did: ': done', now: ': in progress', fail: ': failed' }[c] || '';
    return h('li', { class: 'seg ' + c, title: STAGE_LABEL[s] + state, 'aria-current': c === 'now' ? 'step' : null }, h('span', { class: 'vh', text: STAGE_LABEL[s] + state }));
  });
  const dismiss = () => { dismissedJob = jid; render(); };
  const label = failed ? h('p', { class: 'job-label' }, h('b', { text: (auto ? 'Automatic ' + verb[1].toLowerCase() : verb[1]) + ' of ' + name + ' failed. ' }), failureHeadline(j, name))
    : h('p', { class: 'job-label' }, done ? verb[2] + how + '.' : verb[0] + ' ' + name + how + ': ' + (STAGE_LABEL[j.stage] || 'Starting').toLowerCase());
  const open = failed && jobDetails === jid;
  const acts = [];
  if (failed && cmd) acts.push(btn('Try again', 'primary sm', () => { dismissedJob = jid; run(cmd.action, cmd.args, cmd.plugin_id); }, 'job-retry'));
  else if (failed && auto && action === 'update') { const pid = str(j.plugin_id, 100); acts.push(btn('Try again', 'primary sm', () => { dismissedJob = jid; run('update', { plugin_id: pid }, pid); }, 'job-retry')); }
  if (failed && j.error) acts.push(h('button', { type: 'button', class: 'btn sm', 'aria-expanded': String(open), 'aria-controls': 'job-detail', 'data-key': 'job-details', text: 'Details',
    on: { click: () => { jobDetails = open ? '' : jid; render(); } } }));
  if (!running) acts.push(h('button', { type: 'button', class: 'btn ghost sm', 'data-key': 'job-dismiss', text: 'Dismiss', on: { click: dismiss } }));
  const fs = str(j.failed_stage, 20);
  return [h('section', { class: 'job ' + (failed ? 'bad' : done ? 'ok' : ''), 'aria-label': 'Current job', role: failed ? 'alert' : 'status' },
    segs.length ? h('ol', { class: 'meter', 'aria-label': 'Progress' }, segs) : null,
    label,
    h('div', { class: 'job-acts' }, acts),
    running ? h('p', { class: 'job-note', text: 'Other actions are disabled until this finishes. You can leave this page open.' }) : null,
    open ? h('div', { class: 'tech', id: 'job-detail' }, h('pre', { class: 'mono', text: (STAGE_LABEL[fs] ? 'Failed while: ' + STAGE_LABEL[fs].toLowerCase() + '\n' : '') + str(j.error, 500) })) : null)];
}
function go(v, focus) {
  if (!VIEWS.some(([k]) => k === v)) v = 'browse';
  view = v;
  if (location.hash !== '#' + v) history.replaceState(null, '', '#' + v);
  for (const [k] of VIEWS) { viewApi[k].root.hidden = k !== v; }
  for (const b of els.tabs.children) { const on = b.dataset.view === v; b.setAttribute('aria-selected', String(on)); b.tabIndex = on ? 0 : -1; if (on && focus) b.focus(); }
  els.view.setAttribute('aria-labelledby', 'tab-' + v);
  render();
}
function buildTabs() {
  for (const [k, label] of VIEWS) {
    els.tabs.append(h('button', { type: 'button', role: 'tab', id: 'tab-' + k, 'data-view': k, 'aria-controls': 'view', class: 'tab', on: { click: () => go(k) } },
      h('span', { text: label }),
      k === 'installed' ? h('span', { class: 'count', id: 'count-installed' }) : null,
      k === 'installed' ? h('span', { class: 'count upd', id: 'count-updates' }) : null));
  }
  els.tabs.addEventListener('keydown', (e) => {
    const i = VIEWS.findIndex(([k]) => k === view);
    let n = -1;
    if (e.key === 'ArrowRight') n = (i + 1) % VIEWS.length; else if (e.key === 'ArrowLeft') n = (i + VIEWS.length - 1) % VIEWS.length;
    else if (e.key === 'Home') n = 0; else if (e.key === 'End') n = VIEWS.length - 1;
    if (n >= 0) { e.preventDefault(); go(VIEWS[n][0], true); }
  });
  document.addEventListener('click', (e) => { if (menuOpen && !(e.target.closest && e.target.closest('.more'))) { menuOpen = ''; render(); } });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !menuOpen) return;
    const k = menuOpen, at = k.indexOf(':');
    menuOpen = ''; render(); focusKey(k.slice(0, at) + '-mb-' + k.slice(at + 1));
  });
}
let lastSig = '';
function render() {
  const s = serviceStatus();
  els.pill.textContent = s.pill; els.pill.className = 'pill ' + s.level;
  els.ver.textContent = rt && rt.version ? str(rt.version, 20) : '';
  const items = installedList().filter((p) => str(p.id, 100) !== selfId());
  const nu = items.filter(isUpdatable).length;
  $('#count-installed').textContent = rtState === 'ok' && items.length ? String(items.length) : '';
  // Short on purpose: the tab bar must fit a 390px phone on one line. The title spells it out.
  const cu = $('#count-updates');
  cu.textContent = rtState === 'ok' && nu ? '↑' + nu : '';
  cu.title = nu ? nu + (nu === 1 ? ' update available' : ' updates available') : '';
  cu.setAttribute('aria-label', cu.title);
  rebuild(els.banners, banners());
  rebuild(els.job, jobPanel());
  viewApi[view].update();
}

// ---------------------------------------------------------------- polling
let timer = 0, polling = null;
function schedule(ms) { clearTimeout(timer); timer = setTimeout(poll, ms); }
async function refreshRuntime() {
  try {
    const r = await fetchRuntime();
    rt = r; rtState = Object.keys(r).length ? 'ok' : 'empty'; rtError = '';
    if (r.updated_at !== beatValue) { if (beatValue !== null) beatChanged = true; beatValue = r.updated_at; beatSeenAt = Date.now(); }
    noteSelfUpdate(r);
    collectResults();
  } catch (e) {
    rtState = 'error'; rtError = e.message;
    if (!rt) rt = {};
  }
}
// Opening the page asks for a fresh catalogue once, when the cached one is more than
// AUTO_REFRESH_S old by the service's own clock (so a wrong browser clock doesn't matter).
// The service still answers at most once a minute and returns its cached list sooner.
const AUTO_REFRESH_S = 600;
let autoRefreshTried = false;
function maybeAutoRefresh() {
  // Wait for the service to report in (actions are locked until then), and for any
  // action already running; then decide once.
  if (autoRefreshTried || locked()) return;
  autoRefreshTried = true;
  const c = rt && isObj(rt.catalogue) ? rt.catalogue : {};
  const at = Number(c.fetched_at), now = Number(rt.updated_at);
  if (c.fetched_at != null && Number.isFinite(at) && Number.isFinite(now) && now - at < AUTO_REFRESH_S) return;
  run('refresh', {}, '*');
}
// The same for openCatalog's own releases: after the catalogue decision, opening the page
// asks for a release check once when the last one is more than AUTO_REFRESH_S old (or never
// succeeded). The service answers at most once a minute.
let autoCheckTried = false;
function maybeAutoCheck() {
  if (autoCheckTried || !autoRefreshTried || locked()) return;
  autoCheckTried = true;
  const me = selfInfo();
  if (!('checked_at' in me)) return; // a service from before 1.2.0 has no release check
  const at = Number(me.checked_at), now = Number(rt.updated_at);
  if (me.checked_at != null && Number.isFinite(at) && Number.isFinite(now) && now - at < AUTO_REFRESH_S) return;
  run('check_update', {}, 'self-check');
}
/* The service came back on a newer version that it installed by itself: say so once. */
let seenVersion = '';
function noteSelfUpdate(r) {
  const v = str(r.version, 40);
  if (!v) return;
  const me = isObj(r.self) ? r.self : {}, lu = isObj(me.last_update) ? me.last_update : null;
  if (seenVersion && v !== seenVersion && lu && lu.auto === true && str(lu.to, 40) === v)
    outcomes.set(str(me.id, 100) || PLUGIN_ID, { ok: true, text: 'openCatalog updated itself automatically to ' + v + (str(lu.from, 40) ? ' (from ' + str(lu.from, 40) + ').' : '.') });
  seenVersion = v;
}
function poll() {
  if (polling) return polling;
  clearTimeout(timer);
  polling = (async () => {
    await refreshRuntime();
    maybeAutoRefresh();
    maybeAutoCheck();
    observeJob();
    pumpQueue();
    // Redraw only when something visible changed. The service rewrites runtime.json every
    // 5 s with a new updated_at (its heartbeat); that alone must not rebuild the page, or
    // lists, logos, open menus and focus reset every few seconds. Liveness still counts:
    // it reaches the signature through serviceStatus().level.
    const { updated_at: _beat, ...rtShown } = rt || {};
    const sig = JSON.stringify([rtShown, serviceStatus().level, rtState, rtError, pending.size, [...outcomes], queue && [queue.ids, queue.cur, queue.done, !!queue.failed], dismissedJob, !!saveWatch && Date.now()]);
    if (sig !== lastSig) { lastSig = sig; render(); }
    schedule(pending.size || jobBusy() || queue || saveWatch ? FAST_MS : document.hidden ? 8000 : POLL_MS);
  })().finally(() => { polling = null; });
  return polling;
}

function boot() {
  els.tabs = $('#tabs'); els.view = $('#view'); els.pill = $('#pill'); els.ver = $('#ver'); els.banners = $('#banners'); els.job = $('#jobpanel');
  cmdCtx.now = repeaterNow;
  cmdCtx.isProcessed = (id) => {
    const m = rt && isObj(rt.mailbox) ? rt.mailbox : {};
    return (Array.isArray(m.processed) && m.processed.includes(id)) || (isObj(m.results) && isObj(m.results[id]));
  };
  cmdCtx.refresh = refreshRuntime;
  buildTabs();
  viewApi.browse = buildBrowse(); viewApi.installed = buildInstalled(); viewApi.settings = buildSettings(); viewApi.about = buildAbout();
  for (const [k] of VIEWS) els.view.append(viewApi[k].root);
  const start = location.hash.slice(1);
  go(VIEWS.some(([k]) => k === start) ? start : 'browse');
  window.addEventListener('hashchange', () => { const v = location.hash.slice(1); if (v !== view && VIEWS.some(([k]) => k === v)) go(v); });
  poll();
}
boot();
