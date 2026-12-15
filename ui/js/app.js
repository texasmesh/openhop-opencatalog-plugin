'use strict';
/* openCatalog page: state, views and polling. Uses helpers from api.js. */

const POLL_MS = 2000, FAST_MS = 700, STALE_S = 20, NO_ANSWER_MS = 45000;
const STAGES = ['downloading', 'verifying', 'removing', 'installing', 'enabling', 'restarting'];
const CORE_STAGES = ['downloading', 'verifying', 'installing'];
const STAGE_LABEL = { downloading: 'Downloading', verifying: 'Verifying', removing: 'Removing old version', installing: 'Installing', enabling: 'Enabling', restarting: 'Restarting', done: 'Done', failed: 'Failed' };
const VIEWS = [['browse', 'Browse'], ['installed', 'Installed'], ['settings', 'Settings']];
const DEFAULT_REPO = 'zfouts/opencatalog', DEFAULT_REF = 'main';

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
const jobOf = () => (rt && isObj(rt.job) ? rt.job : null);
const jobRunning = () => { const j = jobOf(); return !!j && j.stage !== 'done' && j.stage !== 'failed'; };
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
const locked = () => jobRunning() || sending > 0 || pending.size > 0 || queueBusy() || !serviceOk();
function lockReason() {
  const s = serviceStatus();
  if (s.level === 'load') return 'Checking the openCatalog service…';
  if (s.level !== 'ok') return 'The openCatalog service is not available.';
  if (queueBusy()) return 'Updating all plugins.';
  if (jobRunning()) return 'Another job is running.';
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
      else if (!(job && job.id === id && job.stage === 'failed')) outcomes.set(p.plugin_id, { ok: false, text: str(r.error, 500) || 'The action failed.' }); // a failed job is shown once, in the job panel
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
    if (pending.has(q.cur) || jobRunning()) return;
    const r = finished.get(q.cur);
    if (!r) return;
    if (!r.ok) { q.failed = { name: nameOf(q.curPlugin) }; q.cur = ''; render(); return; }
    q.done++; q.cur = '';
  }
  if (jobRunning()) return;
  if (!q.ids.length) { outcomes.set('*', { ok: true, text: 'Updated ' + q.done + (q.done === 1 ? ' plugin.' : ' plugins.') }); queue = null; render(); return; }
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
    const opener = document.activeElement;
    const ok = h('button', { type: 'button', class: 'btn ' + (danger ? 'danger solid' : 'primary'), text: confirm });
    const cancel = h('button', { type: 'button', class: 'btn', text: 'Cancel' });
    const d = h('dialog', { class: 'dlg', 'aria-labelledby': 'dlg-title' },
      h('h2', { id: 'dlg-title', text: title }), nodes,
      h('div', { class: 'dlg-actions' }, cancel, ok));
    const sync = () => { ok.disabled = ready ? !ready() : false; };
    let result = false;
    ok.addEventListener('click', () => { result = true; d.close(); });
    cancel.addEventListener('click', () => d.close());
    d.addEventListener('input', sync);
    d.addEventListener('change', sync);
    d.addEventListener('close', () => { d.remove(); if (opener && opener.isConnected) opener.focus(); resolve(result); });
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
    title: 'Remove ' + name + '?', danger: true, confirm: 'Remove plugin', ready: () => !chk.checked || t.matches(),
    nodes: [body, h('label', { class: 'check', for: 'dlg-data' }, chk, h('span', { text: 'Also delete its settings and data' })), t.box],
  });
  if (yes) run('uninstall', { plugin_id: id, delete_data: chk.checked }, id);
}

// ---------------------------------------------------------------- shared pieces
const HUES = 6;
function hueOf(id) { let n = 0; for (const c of id) n = (n * 31 + c.charCodeAt(0)) >>> 0; return n % HUES; }
function logoNode(entry) {
  const name = str(entry.name, 64) || str(entry.id, 100);
  const ph = h('div', { class: 'logo-ph hue-' + hueOf(str(entry.id, 100)), 'aria-hidden': 'true', text: (name.match(/[A-Za-z0-9]/) || ['?'])[0].toUpperCase() });
  const src = safeUrl(entry.logo, LOGO_HOSTS);
  if (!src) return ph;
  const img = h('img', { src, alt: '', width: 40, height: 40, referrerpolicy: 'no-referrer', loading: 'lazy', class: 'logo-img' });
  img.addEventListener('error', () => img.replaceWith(ph));
  return img;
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
function btn(text, cls, fn, key) {
  return lockable(h('button', { type: 'button', class: 'btn ' + cls, 'data-key': key, text, on: { click: fn } }));
}
function pendingFor(id) { return [...pending.values()].find((p) => p.plugin_id === id); }
function busyFor(id) { return !!pendingFor(id) || (jobOf() && jobOf().plugin_id === id && jobRunning()); }
/* The stage text shown on the card/row being worked on. */
function busyText(id) {
  const j = jobOf();
  if (j && j.plugin_id === id && jobRunning()) return (STAGE_LABEL[j.stage] || 'Working') + '…';
  const p = pendingFor(id);
  return p && ['enable', 'disable', 'uninstall'].includes(p.action) ? 'Working…' : 'Starting…';
}
function busyBtn(id) { return h('button', { type: 'button', class: 'btn primary working', disabled: true, text: busyText(id) }); }
function badge(text, cls) { return h('span', { class: 'badge ' + (cls || ''), text }); }
function statusBadge(p) {
  const enabled = p.enabled === true, st = str(p.state, 40).toLowerCase();
  if (!enabled) return badge('Disabled', 'warn');
  if (st === 'running') return badge('Running', 'ok');
  return badge(st ? st.charAt(0).toUpperCase() + st.slice(1) : 'Unknown', st === 'error' || st === 'failed' ? 'warn' : '');
}
function emptyBox(title, body, ...extra) {
  return h('div', { class: 'empty' }, h('h2', { text: title }), h('p', { class: 'muted', text: body }), extra);
}
const UNMANAGED_TEXT = 'Installed on this repeater · not managed by openCatalog';
function manageBtn(id, p) {
  const e = entryOf(id);
  return e ? btn('Manage with openCatalog', 'sm', () => askManage(e, p.adoptable === true), 'mng-' + id) : null;
}

/* Rebuild a container, then put focus back on the control that had it. */
function rebuild(container, nodes) {
  const a = document.activeElement;
  const key = a && container.contains(a) ? a.getAttribute('data-key') : null;
  container.replaceChildren(...nodes.filter(Boolean));
  if (key) { const n = [...container.querySelectorAll('[data-key]')].find((e) => e.getAttribute('data-key') === key); if (n && !n.disabled) n.focus(); }
}

// ---------------------------------------------------------------- Browse
function buildBrowse() {
  const q = h('input', { type: 'search', id: 'q', placeholder: 'Name, description or tag', autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', on: { input: (e) => { filter.q = e.target.value; viewApi.browse.update(); } } });
  const sel = h('select', { id: 'cat', on: { change: (e) => { filter.cat = e.target.value; viewApi.browse.update(); } } });
  const count = h('p', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
  const intro = h('p', { class: 'intro muted' });
  const note = h('div');
  const grid = h('div', { class: 'grid' });
  const toolbar = h('div', { class: 'toolbar' },
    h('div', { class: 'field grow' }, h('label', { for: 'q', text: 'Search' }), q),
    h('div', { class: 'field' }, h('label', { for: 'cat', text: 'Category' }), sel));
  const root = h('section', { 'aria-labelledby': 'tab-browse' }, intro, toolbar, count, note, grid);
  const update = () => {
    const all = entries();
    const c = cat();
    const src = sourceOf();
    intro.replaceChildren(...(src ? ['Browse plugins from ', h('span', { class: 'mono', text: src }), ' and install or update them on this repeater.']
      : ['Browse plugins from the catalogue and install or update them on this repeater.']));
    toolbar.hidden = !all.length;
    const cats = [...new Set(all.map((e) => str(e.category, 32)).filter(Boolean))].sort();
    if (filter.cat && !cats.includes(filter.cat)) filter.cat = '';
    sel.replaceChildren(h('option', { value: '', text: 'All categories' }), ...cats.map((x) => h('option', { value: x, text: x })));
    sel.value = filter.cat;
    const needle = filter.q.trim().toLowerCase();
    const shown = all.filter((e) => (!filter.cat || str(e.category, 32) === filter.cat) && (!needle ||
      [str(e.name, 64), str(e.id, 100), str(e.description, 2000), ...(Array.isArray(e.tags) ? e.tags.map((t) => str(t, 32)) : [])].join('\n').toLowerCase().includes(needle)))
      .sort((a, b) => str(a.name, 64).localeCompare(str(b.name, 64)));
    const nodes = [];
    if (c.error && all.length) nodes.push(h('div', { class: 'banner bad', role: 'alert' }, h('p', null, h('b', { text: 'The last fetch from ' + (sourceOf() || 'the catalogue') + ' failed. ' }), 'Showing the last good copy.'),
      h('details', { class: 'tech' }, h('summary', { text: 'Technical detail' }), h('pre', { class: 'mono', text: str(c.error, 500) })),
      h('div', { class: 'banner-actions' }, btn('Retry', 'sm', () => run('refresh', {}, '*'), 'refresh-banner'))));
    note.replaceChildren(...nodes);
    if (rtState === 'loading' || (rtState !== 'ok' && !all.length)) {
      count.textContent = '';
      grid.replaceChildren(emptyBox(rtState === 'loading' ? 'Loading the catalogue…' : 'The catalogue is not available', rtState === 'loading' ? 'One moment.' : 'The page cannot read the openCatalog service yet. See the status at the top.'));
      return;
    }
    count.textContent = all.length ? 'Showing ' + shown.length + ' of ' + all.length + ' plugins' : '';
    if (!all.length) {
      grid.replaceChildren(h('div', { class: 'empty' }, h('h2', { text: c.error ? 'No catalogue loaded' : 'The catalogue is empty' }),
        h('p', { class: 'muted', text: c.error ? 'Nothing could be fetched from ' + (sourceOf() || 'its source') + ' and nothing is cached.' : 'The catalogue at ' + (sourceOf() || 'its source') + ' was fetched but lists no plugins.' }),
        c.error ? h('details', { class: 'tech left' }, h('summary', { text: 'Technical detail' }), h('pre', { class: 'mono', text: str(c.error, 500) })) : null,
        h('div', { class: 'inline center' }, btn('Retry', 'primary', () => run('refresh', {}, '*'), 'refresh-empty'),
          c.error ? h('button', { type: 'button', class: 'btn', text: 'Check the source in Settings', on: { click: () => go('settings') } }) : null),
        outcomeNode('*')));
      return;
    }
    if (!shown.length) {
      grid.replaceChildren(emptyBox('No plugins match', 'Try a different search or choose All categories.',
        h('button', { type: 'button', class: 'btn', text: 'Clear filters', on: { click: () => { filter = { q: '', cat: '' }; q.value = ''; update(); } } })));
      return;
    }
    rebuild(grid, shown.map(card));
  };
  return { root, update };
}
function card(e) {
  const id = str(e.id, 100);
  const inst = installedList().find((p) => str(p.id, 100) === id);
  const home = safeUrl(e.homepage), repo = repoUrl(e.repository);
  const tags = Array.isArray(e.tags) ? e.tags.map((t) => str(t, 32)).filter(Boolean).slice(0, 16) : [];
  let action;
  if (busyFor(id)) action = busyBtn(id);
  else if (queue && queue.ids.includes(id)) action = h('span', { class: 'muted small', text: 'Queued for update' });
  else if (!inst) action = btn('Install', 'primary', () => run('install', { plugin_id: id }, id), 'act-' + id);
  else if (inst.managed !== true) action = h('div', { class: 'unmanaged' }, h('span', { class: 'muted small', text: UNMANAGED_TEXT }), manageBtn(id, inst));
  else if (inst.update_available === true) action = btn('Update ' + str(inst.version, 40) + ' → ' + str(e.version, 40), 'primary', () => run('update', { plugin_id: id }, id), 'act-' + id);
  else action = h('button', { type: 'button', class: 'btn', disabled: true, text: 'Installed v' + str(inst.version, 40) });
  return h('article', { class: 'card', 'aria-labelledby': 'n-' + id },
    h('div', { class: 'card-head' }, logoNode(e),
      h('div', { class: 'titles' }, h('h3', { id: 'n-' + id, text: str(e.name, 64) || id }),
        h('p', { class: 'meta' }, 'v' + str(e.version, 40), str(e.category, 32) ? badge(str(e.category, 32)) : null))),
    h('p', { class: 'desc', text: str(e.description, 2000) || 'No description.' }),
    tags.length ? h('ul', { class: 'tags', 'aria-label': 'Tags' }, tags.map((t) => h('li', { text: t }))) : null,
    str(e.min_repeater_version, 40) ? h('p', { class: 'muted small', text: 'Needs openHop Repeater ' + str(e.min_repeater_version, 40) + ' or newer.' }) : null,
    h('p', { class: 'links small' }, home ? extLink(home, 'Homepage') : null, repo ? extLink(repo, 'Repository') : null),
    h('div', { class: 'card-foot' }, action),
    outcomeNode(id));
}

// ---------------------------------------------------------------- Installed
function buildInstalled() {
  const list = h('div', { class: 'stack' });
  const root = h('section', { 'aria-labelledby': 'tab-installed' }, list);
  const update = () => {
    if (rtState === 'loading') { list.replaceChildren(emptyBox('Loading…', 'One moment.')); return; }
    const sId = selfId();
    const all = installedList();
    const mine = all.find((p) => str(p.id, 100) === sId);
    const items = all.filter((p) => str(p.id, 100) !== sId).sort(byName);
    const upd = items.filter(isUpdatable), rest = items.filter((p) => !isUpdatable(p));
    const nodes = [];
    if (queue) nodes.push(queueNode());
    if (upd.length) nodes.push(h('section', { class: 'group', 'aria-labelledby': 'g-upd' },
      h('div', { class: 'group-head' }, h('h2', { id: 'g-upd', text: 'Updates available (' + upd.length + ')' }),
        upd.length > 1 ? btn('Update all', 'primary sm', startQueue, 'upd-all') : null),
      h('div', { class: 'rows' }, upd.map(row))));
    if (rest.length) nodes.push(h('section', { class: 'group', 'aria-labelledby': 'g-rest' },
      upd.length ? h('h2', { id: 'g-rest', text: 'Installed (' + rest.length + ')' }) : h('h2', { id: 'g-rest', class: 'vh', text: 'Installed plugins' }),
      h('div', { class: 'rows' }, rest.map(row))));
    if (!items.length) nodes.push(emptyBox(rtState === 'ok' ? 'No plugins installed' : 'Installed plugins are not available', rtState === 'ok' ? 'Plugins you install from the Browse tab appear here.' : 'The page cannot read the openCatalog service yet. See the status at the top.',
      rtState === 'ok' ? h('button', { type: 'button', class: 'btn primary', text: 'Browse the catalogue', on: { click: () => go('browse') } }) : null));
    if (mine) nodes.push(selfRow(mine));
    rebuild(list, nodes);
  };
  return { root, update };
}
function queueNode() {
  const q = queue;
  if (q.failed) return h('div', { class: 'result bad', role: 'alert' }, h('span', { text: 'Update all stopped: ' + q.failed.name + ' failed (' + q.done + ' of ' + q.total + ' updated). See the message at the top.' }),
    h('button', { type: 'button', class: 'btn ghost sm', text: 'Dismiss', on: { click: () => { queue = null; render(); } } }));
  const n = Math.min(q.total, q.done + 1);
  return h('div', { class: 'result info', role: 'status' }, h('span', { text: 'Updating ' + n + ' of ' + q.total + (q.curPlugin ? ': ' + nameOf(q.curPlugin) : '') + '…' }),
    q.ids.length ? h('button', { type: 'button', class: 'btn ghost sm', text: 'Stop after this one', on: { click: () => { q.ids = []; q.total = q.done + 1; render(); } } }) : null);
}
function moreMenu(p) {
  const id = str(p.id, 100), name = str(p.name, 64) || id;
  const d = h('details', { class: 'more' }, h('summary', { class: 'btn sm', 'aria-label': 'More actions for ' + name, text: 'More' }),
    h('div', { class: 'more-pop' }, btn('Remove…', 'danger sm', () => { d.open = false; askRemove(p); }, 'rm-' + id)));
  return d;
}
function updateBtn(p, id) {
  const e = entryOf(id);
  const target = str(p.catalogue_version, 40) || (e ? str(e.version, 40) : '');
  return btn('Update ' + str(p.version, 40) + (target ? ' → ' + target : ''), 'primary', () => run('update', { plugin_id: id }, id), 'upd-' + id);
}
function row(p) {
  const id = str(p.id, 100), name = str(p.name, 64) || id;
  const enabled = p.enabled === true;
  const managed = p.managed === true;
  const acts = [];
  if (busyFor(id)) acts.push(busyBtn(id));
  else if (queue && queue.ids.includes(id)) acts.push(h('span', { class: 'muted small', text: 'Queued for update' }));
  else {
    if (isUpdatable(p)) acts.push(updateBtn(p, id));
    if (!managed) acts.push(manageBtn(id, p));
    if (managed) acts.push(btn(enabled ? 'Disable' : 'Enable', '', () => run(enabled ? 'disable' : 'enable', { plugin_id: id }, id), 'tog-' + id));
    acts.push(moreMenu(p));
  }
  return h('article', { class: 'row', 'aria-labelledby': 'i-' + id },
    h('div', { class: 'row-main' },
      h('h3', { id: 'i-' + id }, name, ' ', h('span', { class: 'mono muted small', text: id })),
      h('p', { class: 'meta' }, 'v' + str(p.version, 40), statusBadge(p)),
      managed ? null : h('p', { class: 'muted small', text: UNMANAGED_TEXT + (entryOf(id) ? '' : ' (not in this catalogue)') + '.' })),
    h('div', { class: 'row-actions' }, acts),
    outcomeNode(id));
}
function selfRow(p) {
  const id = str(p.id, 100);
  const acts = busyFor(id) ? [busyBtn(id)] : isUpdatable(p) ? [updateBtn(p, id)] : [];
  return h('article', { class: 'row compact', 'aria-labelledby': 'i-' + id },
    h('div', { class: 'row-main' },
      h('p', { class: 'meta' }, h('b', { id: 'i-' + id, class: 'plain-b', text: str(p.name, 64) || 'openCatalog' }), 'v' + str(p.version, 40), badge('This page', 'info'),
        h('span', { class: 'small', text: "Disable or remove it from openHop's Plugins page." }))),
    h('div', { class: 'row-actions' }, acts),
    outcomeNode(id));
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
  let loaded = false, saving = false, base = null;
  const values = () => ({ repo: repo.value.trim(), ref: ref.value.trim(), url: url.value.trim(), hours: Number(hours.value) });
  const expectedSource = (v) => (v.url ? v.url : v.repo + '@' + v.ref);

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
    why.textContent = !loaded ? 'Loading your settings…' : saving ? 'Saving…' : !ok ? 'Fix the highlighted fields to save.' : !changed ? 'No changes to save.' : '';
    return ok;
  };
  for (const i of [repo, ref, url, hours]) i.addEventListener('input', check);
  const reset = h('button', { type: 'button', class: 'link', text: 'Use the default', on: { click: () => { repo.value = DEFAULT_REPO; ref.value = DEFAULT_REF; url.value = ''; check(); } } });

  const form = h('form', { class: 'card stack', novalidate: true, on: { submit: async (ev) => {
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
    h('h2', { text: 'Catalogue source' }),
    h('div', { class: 'field' }, h('label', { for: 's-repo', text: 'Catalogue repository' }), repo,
      h('p', { class: 'hint', id: 's-repo-hint' }, 'GitHub owner/repo. ', extLink('https://github.com/zfouts/opencatalog', 'Fork zfouts/opencatalog'), ' to run your own catalogue. Only use catalogues you trust: whatever they list can be installed on this repeater.'), errs.repo),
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

  const refreshBtnHost = h('div');
  const root = h('section', { 'aria-labelledby': 'tab-settings', class: 'settings' }, form,
    h('div', { class: 'card stack' }, h('h2', { text: 'Catalogue status' }), info, refreshBtnHost));

  fetchConfig().then((c) => {
    repo.value = str(c.catalogue_repo, 100) || DEFAULT_REPO;
    ref.value = str(c.catalogue_ref, 100) || DEFAULT_REF;
    url.value = str(c.catalogue_url, 500);
    if (url.value) adv.open = true;
    hours.value = Number.isInteger(c.refresh_hours) ? c.refresh_hours : 6;
    base = values();
    loaded = true; check();
  }).catch((e) => { errs.repo.textContent = 'Could not load the settings: ' + e.message; });
  check();

  const update = () => {
    watchSave();
    const c = cat();
    const warns = Array.isArray(c.warnings) ? c.warnings.map((w) => str(w, 300)).filter(Boolean) : [];
    const nodes = [
      h('dl', { class: 'kv' },
        h('dt', { text: 'Source' }), h('dd', { class: 'mono', text: sourceOf() || 'Not reported yet' }),
        h('dt', { text: 'Active URL' }), h('dd', { class: 'mono', text: str(c.url, 500) || 'Not reported yet' }),
        h('dt', { text: 'Last fetched' }), h('dd', { title: c.fetched_at ? new Date(Number(c.fetched_at) * 1000).toLocaleString() : null, text: c.fetched_at ? ago(c.fetched_at) : 'Not fetched yet' }),
        h('dt', { text: 'Plugins listed' }), h('dd', { text: String(entries().length) })),
    ];
    if (c.error) nodes.push(h('div', { class: 'banner bad', role: 'alert' }, h('b', { text: 'Fetch error: ' }), str(c.error, 500)));
    if (warns.length) nodes.push(h('div', { class: 'banner warn' }, h('b', { text: warns.length + (warns.length === 1 ? ' catalogue entry was skipped' : ' catalogue entries were skipped') }),
      h('ul', null, warns.slice(0, 50).map((w) => h('li', { text: w })))));
    if (!c.error && !warns.length && c.fetched_at) nodes.push(h('p', { class: 'muted small', text: 'No errors or warnings.' }));
    rebuild(info, nodes);
    rebuild(refreshBtnHost, [btn('Refresh catalogue now', '', () => run('refresh', {}, '*'), 'refresh'), h('p', { class: 'muted small', text: 'At most once a minute; sooner returns the cached list.' }), outcomeNode('*')]);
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
      'Plugins here come from ', h('span', { class: 'mono', text: sourceOf() || 'a URL you set' }), ', not the default catalogue. Anything it lists can be installed with full access to this repeater. Only continue if you trust it.'));
  else if (kind === 'repo')
    out.push(h('div', { class: 'banner warn', role: 'alert' }, h('b', { text: 'Custom catalogue. ' }),
      'Plugins here come from ', h('span', { class: 'mono', text: sourceOf() }), ', not the default catalogue. Anything it lists can be installed with full access to this repeater. Only use catalogues you trust.'));
  return out;
}

/* Plain-language headline for a failed job, chosen by the kind of failure. */
function failureHeadline(j, name) {
  const err = str(j.error, 500), fs = str(j.failed_stage, 20);
  if (/sha-?256|checksum|mismatch/i.test(err)) return "The download didn't match the catalogue's checksum, so nothing was installed.";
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
function jobPanel() {
  const j = jobOf();
  if (!j || (!jobRunning() && str(j.id, 60) === dismissedJob)) return [];
  const failed = j.stage === 'failed', done = j.stage === 'done', running = !failed && !done;
  const name = str(j.plugin_name, 64) || nameOf(str(j.plugin_id, 100)) || 'plugin';
  const cmd = jobCmds.get(str(j.id, 60));
  const action = str(j.action, 20);
  const replacing = (cmd && cmd.args.replace) || jobSeen.list.includes('removing');
  const verb = action === 'update' ? ['Updating', 'Update'] : replacing ? ['Reinstalling', 'Reinstall'] : cmd && cmd.args.replace ? ['Taking over', 'Take over'] : ['Installing', 'Install'];
  const stages = jobStages(j);
  const at = stages.indexOf(j.stage), fat = stages.indexOf(str(j.failed_stage, 20));
  const steps = stages.map((s, i) => {
    let c = '';
    if (done) c = 'did';
    else if (failed) c = fat < 0 ? '' : i < fat ? 'did' : i === fat ? 'fail' : '';
    else c = i < at ? 'did' : i === at ? 'now' : '';
    return h('li', { class: c, 'aria-current': c === 'now' ? 'step' : null, text: STAGE_LABEL[s] + (c === 'fail' ? ' (failed)' : '') });
  });
  const dismiss = () => { dismissedJob = str(j.id, 60); render(); };
  const title = failed ? verb[1] + ' of ' + name + ' failed' : done ? name + ': done' : verb[0] + ' ' + name + '…';
  return [h('section', { class: 'job ' + (failed ? 'bad' : done ? 'ok' : ''), 'aria-label': 'Current job', role: failed ? 'alert' : 'status' },
    h('div', { class: 'job-head' }, h('b', { class: 'job-title', text: title }),
      !running ? h('button', { type: 'button', class: 'btn ghost sm', text: 'Dismiss', on: { click: dismiss } }) : null),
    steps.length ? h('ol', { class: 'steps' }, steps) : null,
    failed ? h('p', { class: 'job-why', text: failureHeadline(j, name) }) : null,
    failed && j.error ? h('details', { class: 'tech' }, h('summary', { text: 'Technical detail' }), h('pre', { class: 'mono', text: str(j.error, 500) })) : null,
    failed && cmd ? h('div', { class: 'banner-actions' }, btn('Try again', 'primary sm', () => { dismissedJob = str(j.id, 60); run(cmd.action, cmd.args, cmd.plugin_id); }, 'job-retry')) : null,
    running ? h('p', { class: 'muted small job-note', text: 'Other actions are disabled until this finishes. You can leave this page open.' }) : null)];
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
  document.addEventListener('click', (e) => { for (const d of document.querySelectorAll('details.more[open]')) if (!d.contains(e.target)) d.open = false; });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') for (const d of document.querySelectorAll('details.more[open]')) { d.open = false; d.querySelector('summary').focus(); } });
}
let lastSig = '';
function render() {
  const s = serviceStatus();
  els.pill.textContent = s.pill; els.pill.className = 'pill ' + s.level;
  els.ver.textContent = rt && rt.version ? 'v' + str(rt.version, 20) : '';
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
    collectResults();
  } catch (e) {
    rtState = 'error'; rtError = e.message;
    if (!rt) rt = {};
  }
}
function poll() {
  if (polling) return polling;
  clearTimeout(timer);
  polling = (async () => {
    await refreshRuntime();
    observeJob();
    pumpQueue();
    const sig = JSON.stringify([rt, serviceStatus().level, rtState, rtError, pending.size, [...outcomes], queue && [queue.ids, queue.cur, queue.done, !!queue.failed], dismissedJob, !!saveWatch && Date.now()]);
    if (sig !== lastSig) { lastSig = sig; render(); }
    schedule(pending.size || jobRunning() || queue || saveWatch ? FAST_MS : document.hidden ? 8000 : POLL_MS);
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
  viewApi.browse = buildBrowse(); viewApi.installed = buildInstalled(); viewApi.settings = buildSettings();
  for (const [k] of VIEWS) els.view.append(viewApi[k].root);
  const start = location.hash.slice(1);
  go(VIEWS.some(([k]) => k === start) ? start : 'browse');
  window.addEventListener('hashchange', () => { const v = location.hash.slice(1); if (v !== view && VIEWS.some(([k]) => k === v)) go(v); });
  poll();
}
boot();
