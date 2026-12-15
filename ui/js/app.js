'use strict';
/* openCatalog page: state, views and polling. Uses helpers from api.js. */

const POLL_MS = 2000, FAST_MS = 700, STALE_S = 20, NO_ANSWER_MS = 45000, MAX_RESULT_AGE = 120000;
const STAGES = ['downloading', 'verifying', 'installing', 'enabling', 'restarting', 'done'];
const STAGE_LABEL = { downloading: 'Downloading', verifying: 'Verifying', installing: 'Installing', enabling: 'Enabling', restarting: 'Restarting', done: 'Done', failed: 'Failed' };
const VIEWS = [['browse', 'Browse'], ['installed', 'Installed'], ['settings', 'Settings']];

let rt = null;               // last runtime.json (object) or null
let rtState = 'loading';     // loading | ok | empty | error
let rtError = '';
// Staleness is judged on the browser's own clock: when did updated_at last change?
// Comparing updated_at with Date.now() would misfire whenever the repeater's clock drifts.
let beatValue = null, beatSeenAt = 0;
let view = 'browse';
let filter = { q: '', cat: '' };
let sending = 0;
const pending = new Map();   // cmd id -> {action, plugin_id, at}
const outcomes = new Map();  // plugin id (or '*') -> {ok, text}
let dismissedJob = '';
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

function serviceStatus() {
  if (rtState === 'loading') return { level: 'load', pill: 'Loading', msg: '' };
  if (rtState === 'error') return { level: 'bad', pill: 'Cannot reach repeater', msg: rtError || 'The repeater did not answer. Check your connection and that you are signed in.' };
  if (rtState === 'empty' || !rt || !Object.keys(rt).length) return { level: 'bad', pill: 'Service not running', msg: "openCatalog service isn't running. It has not reported anything yet. Enable openCatalog on openHop's Plugins page, or restart it." };
  if (Date.now() - beatSeenAt > STALE_S * 1000) return { level: 'bad', pill: 'Service not running', msg: "openCatalog service isn't running. Its last report was " + ago(rt.updated_at) + '. Actions are disabled until it reports again.' };
  const m = isObj(rt.manager) ? rt.manager : {};
  if (m.reachable === false) return { level: 'bad', pill: 'Plugin manager unreachable', msg: "openCatalog can't reach openHop's plugin manager, so it can't install or change plugins." + (m.error ? ' Detail: ' + str(m.error, 300) : '') };
  return { level: 'ok', pill: 'Service running', msg: '' };
}
const serviceOk = () => serviceStatus().level === 'ok';
const locked = () => jobRunning() || sending > 0 || pending.size > 0 || !serviceOk();
function lockReason() {
  if (!serviceOk()) return 'The openCatalog service is not available.';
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
function when(ts) {
  const n = Number(ts);
  if (!n) return 'never';
  return new Date(n * 1000).toLocaleString() + ' (' + ago(n) + ')';
}

// ---------------------------------------------------------------- commands
function describeResult(p, r) {
  const x = isObj(r.result) ? r.result : {};
  switch (p.action) {
    case 'install': return 'Installed' + (x.version ? ' version ' + str(x.version, 40) : '') + '.';
    case 'update': return 'Updated' + (x.from && x.to ? ' from ' + str(x.from, 40) + ' to ' + str(x.to, 40) : '') + '.';
    case 'enable': return 'Enabled.';
    case 'disable': return 'Disabled.';
    case 'uninstall': return 'Removed.';
    case 'refresh': return 'Catalogue refreshed' + (typeof x.plugins === 'number' ? ': ' + x.plugins + ' plugins.' : '.');
    default: return 'Done.';
  }
}
async function run(action, args, plugin_id) {
  if (locked()) return;
  const key = plugin_id || '*';
  outcomes.delete(key);
  sending++; render();
  try {
    const id = await sendCmd(action, args);
    pending.set(id, { action, plugin_id: key, at: Date.now() });
  } catch (e) {
    outcomes.set(key, { ok: false, text: 'Could not send the request: ' + e.message });
  } finally { sending--; }
  render(); schedule(FAST_MS);
}
function collectResults() {
  const results = rt && rt.mailbox && isObj(rt.mailbox.results) ? rt.mailbox.results : {};
  const job = jobOf();
  for (const [id, p] of [...pending]) {
    const r = results[id];
    if (isObj(r)) {
      pending.delete(id);
      outcomes.set(p.plugin_id, r.ok === true ? { ok: true, text: describeResult(p, r) } : { ok: false, text: str(r.error, 500) || 'The action failed.' });
    } else if (!(job && job.id === id) && Date.now() - p.at > NO_ANSWER_MS) {
      pending.delete(id);
      outcomes.set(p.plugin_id, { ok: false, text: 'No answer from the openCatalog service. Check that it is running, then try again.' });
    }
  }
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
  const input = h('input', { type: 'text', id: 'dlg-typed', autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false' });
  const box = h('div', { class: 'field' },
    h('label', { for: 'dlg-typed' }, 'Type ', h('b', { class: 'mono', text: id }), ' to confirm'), input);
  return { input, box, matches: () => input.value.trim() === id };
}
async function askReplace(entry) {
  const id = str(entry.id, 100);
  const t = typedConfirm(id);
  const yes = await confirmDialog({
    title: 'Replace ' + str(entry.name, 64) + '?', danger: true, confirm: 'Replace and install', ready: t.matches,
    nodes: [h('p', { text: 'A plugin with the id ' + id + ' is already installed, but not from this catalogue. Installing replaces it with version ' + str(entry.version, 40) + ' from ' + str(entry.repository, 100) + '.' }), t.box],
  });
  if (yes) run('install', { plugin_id: id, replace: true }, id);
}
async function askRemove(p) {
  const id = str(p.id, 100);
  const t = typedConfirm(id);
  const chk = h('input', { type: 'checkbox', id: 'dlg-data' });
  t.box.hidden = true;
  chk.addEventListener('change', () => { t.box.hidden = !chk.checked; if (chk.checked) t.input.focus(); });
  const yes = await confirmDialog({
    title: 'Remove ' + (str(p.name, 64) || id) + '?', danger: true, confirm: 'Remove plugin', ready: () => !chk.checked || t.matches(),
    nodes: [h('p', { text: 'This uninstalls the plugin. Its settings and data are kept unless you also delete them.' }),
      h('label', { class: 'check', for: 'dlg-data' }, chk, h('span', { text: 'Also delete its data' })), t.box],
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
function busyFor(id) { return [...pending.values()].some((p) => p.plugin_id === id) || (jobOf() && jobOf().plugin_id === id && jobRunning()); }
function badge(text, cls) { return h('span', { class: 'badge ' + (cls || ''), text }); }
function emptyBox(title, body, ...extra) {
  return h('div', { class: 'empty' }, h('h2', { text: title }), h('p', { class: 'muted', text: body }), extra);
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
  const q = h('input', { type: 'search', id: 'q', placeholder: 'Name, description or tag', autocomplete: 'off', on: { input: (e) => { filter.q = e.target.value; viewApi.browse.update(); } } });
  const sel = h('select', { id: 'cat', on: { change: (e) => { filter.cat = e.target.value; viewApi.browse.update(); } } });
  const count = h('p', { class: 'muted small', role: 'status', 'aria-live': 'polite' });
  const note = h('div');
  const grid = h('div', { class: 'grid' });
  const root = h('section', { 'aria-labelledby': 'tab-browse' },
    h('div', { class: 'toolbar' },
      h('div', { class: 'field grow' }, h('label', { for: 'q', text: 'Search' }), q),
      h('div', { class: 'field' }, h('label', { for: 'cat', text: 'Category' }), sel)),
    count, note, grid);
  const update = () => {
    const all = entries();
    const cats = [...new Set(all.map((e) => str(e.category, 32)).filter(Boolean))].sort();
    if (filter.cat && !cats.includes(filter.cat)) filter.cat = '';
    sel.replaceChildren(h('option', { value: '', text: 'All categories' }), ...cats.map((c) => h('option', { value: c, text: c })));
    sel.value = filter.cat;
    const needle = filter.q.trim().toLowerCase();
    const shown = all.filter((e) => (!filter.cat || str(e.category, 32) === filter.cat) && (!needle ||
      [str(e.name, 64), str(e.id, 100), str(e.description, 2000), ...(Array.isArray(e.tags) ? e.tags.map((t) => str(t, 32)) : [])].join('\n').toLowerCase().includes(needle)))
      .sort((a, b) => str(a.name, 64).localeCompare(str(b.name, 64)));
    const c = cat();
    const nodes = [];
    if (c.error) nodes.push(h('div', { class: 'banner bad', role: 'alert' }, h('b', { text: 'The last fetch from ' + (sourceOf() || 'the catalogue') + ' failed. ' }), str(c.error, 500) + (all.length ? ' Showing the last good copy.' : '')));
    note.replaceChildren(...nodes);
    if (rtState === 'loading' || (rtState !== 'ok' && !all.length)) {
      count.textContent = '';
      grid.replaceChildren(emptyBox(rtState === 'loading' ? 'Loading the catalogue...' : 'The catalogue is not available', rtState === 'loading' ? 'One moment.' : 'The page cannot read the openCatalog service yet. See the status at the top.'));
      return;
    }
    count.textContent = all.length ? 'Showing ' + shown.length + ' of ' + all.length + ' plugins' : '';
    if (!all.length) {
      grid.replaceChildren(emptyBox(c.error ? 'No catalogue loaded' : 'The catalogue is empty', c.error ? 'The catalogue could not be fetched from ' + (sourceOf() || 'its source') + ' and nothing is cached. Check the source in Settings, then try again.' : 'The catalogue at ' + (sourceOf() || 'its source') + ' was fetched but lists no plugins.',
        btn('Refresh catalogue now', 'primary', () => run('refresh', {}, '*'), 'refresh-empty'), outcomeNode('*')));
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
  if (busyFor(id)) action = h('button', { type: 'button', class: 'btn primary busy', disabled: true, 'aria-label': 'Working', text: 'Working' });
  else if (!inst) action = btn('Install', 'primary', () => run('install', { plugin_id: id }, id), 'act-' + id);
  else if (inst.managed !== true) action = h('div', { class: 'inline' }, h('span', { class: 'muted small', text: 'Installed from another source' }),
    btn('Replace…', 'sm', () => askReplace(e), 'act-' + id));
  else if (inst.update_available === true) action = btn('Update to ' + str(e.version, 40), 'primary', () => run('update', { plugin_id: id }, id), 'act-' + id);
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
  const list = h('div', { class: 'rows' });
  const root = h('section', { 'aria-labelledby': 'tab-installed' }, list);
  const update = () => {
    if (rtState === 'loading') { list.replaceChildren(emptyBox('Loading...', 'One moment.')); return; }
    const items = installedList();
    if (!items.length) {
      list.replaceChildren(emptyBox(rtState === 'ok' ? 'No plugins installed' : 'Installed plugins are not available', rtState === 'ok' ? 'Plugins you install from the Browse tab appear here.' : 'The page cannot read the openCatalog service yet. See the status at the top.',
        rtState === 'ok' ? h('button', { type: 'button', class: 'btn primary', text: 'Browse the catalogue', on: { click: () => go('browse') } }) : null));
      return;
    }
    rebuild(list, items.map(row));
  };
  return { root, update };
}
function row(p) {
  const id = str(p.id, 100), name = str(p.name, 64) || id, isSelf = id === selfId();
  const enabled = p.enabled === true;
  const e = entries().find((x) => str(x.id, 100) === id);
  const upd = p.managed === true && p.update_available === true;
  const target = str(p.catalogue_version, 40) || (e ? str(e.version, 40) : '');
  const busy = busyFor(id);
  const acts = [];
  if (busy) acts.push(h('button', { type: 'button', class: 'btn primary busy', disabled: true, 'aria-label': 'Working', text: 'Working' }));
  else {
    if (upd) acts.push(btn('Update' + (target ? ' to ' + target : ''), 'primary', () => run('update', { plugin_id: id }, id), 'upd-' + id));
    if (!isSelf) {
      acts.push(btn(enabled ? 'Disable' : 'Enable', '', () => run(enabled ? 'disable' : 'enable', { plugin_id: id }, id), 'tog-' + id));
      acts.push(btn('Remove…', 'danger', () => askRemove(p), 'rm-' + id));
    }
  }
  return h('article', { class: 'row', 'aria-labelledby': 'i-' + id },
    h('div', { class: 'row-main' },
      h('h3', { id: 'i-' + id }, name, ' ', h('span', { class: 'mono muted small', text: id })),
      h('p', { class: 'meta' }, 'v' + str(p.version, 40),
        badge(str(p.state, 40) || 'unknown', p.state === 'running' ? 'ok' : ''),
        badge(enabled ? 'Enabled' : 'Disabled', enabled ? 'ok' : 'warn'),
        p.managed === true ? badge('Managed by openCatalog', 'info') : badge('Installed elsewhere'),
        isSelf ? badge('This page') : null),
      isSelf ? h('p', { class: 'muted small', text: "openCatalog can't disable or remove itself. Use openHop's Plugins page for that." }) : null),
    h('div', { class: 'row-actions' }, acts),
    outcomeNode(id));
}

// ---------------------------------------------------------------- Settings
function buildSettings() {
  const DEFAULT_REPO = 'zfouts/opencatalog', DEFAULT_REF = 'main';
  const field = (id, type, extra) => h('input', Object.assign({ type, id, autocomplete: 'off', autocapitalize: 'off', spellcheck: 'false', 'aria-describedby': id + '-hint ' + id + '-err' }, extra || {}));
  const repo = field('s-repo', 'text'), ref = field('s-ref', 'text');
  const url = field('s-url', 'text', { inputmode: 'url' });
  const hours = field('s-hours', 'number', { min: 1, max: 168, step: 1 });
  const mkErr = (id) => h('p', { class: 'err', id: id + '-err' });
  const errs = { repo: mkErr('s-repo'), ref: mkErr('s-ref'), url: mkErr('s-url'), hours: mkErr('s-hours') };
  const saveMsg = h('div', { class: 'result', role: 'status', hidden: true });
  const save = h('button', { type: 'submit', class: 'btn primary', text: 'Save settings', disabled: true });
  const adv = h('details', { class: 'adv' }, h('summary', { text: 'Advanced' }),
    h('div', { class: 'field' }, h('label', { for: 's-url', text: 'Catalogue URL (overrides the repository)' }), url,
      h('p', { class: 'hint', id: 's-url-hint', text: 'Leave empty to use the repository above. Must be https.' }), errs.url));
  const info = h('div', { class: 'status-box' });
  let loaded = false, saving = false;

  const setErr = (input, el, msg) => { el.textContent = msg; input.setAttribute('aria-invalid', msg ? 'true' : 'false'); return !msg; };
  const check = () => {
    let ok = true;
    const r = repo.value.trim(), f = ref.value.trim(), u = url.value.trim();
    ok = setErr(repo, errs.repo, !r ? 'Enter the repository as owner/repo.' : r.length > 100 || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(r) ? 'Use the form owner/repo, for example zfouts/opencatalog.' : '') && ok;
    ok = setErr(ref, errs.ref, !f ? 'Enter a branch or tag, for example main.' : !/^[A-Za-z0-9._/-]{1,100}$/.test(f) || f.includes('..') || f.includes('//') || f.startsWith('/') || f.endsWith('/') ? 'Letters, numbers, . _ - and / only, up to 100 characters, no "..", no leading or trailing "/".' : f.startsWith('refs/') || f.startsWith('pull/') || /^[0-9a-fA-F]{7,40}$/.test(f) ? 'Use a branch or tag name. Pull-request refs and commit SHAs are refused, because GitHub serves commits from forks under this repository\'s name.' : '') && ok;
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
    save.disabled = !ok || !loaded || saving;
    return ok;
  };
  for (const i of [repo, ref, url, hours]) i.addEventListener('input', check);
  const reset = h('button', { type: 'button', class: 'link', text: 'Use the default', on: { click: () => { repo.value = DEFAULT_REPO; ref.value = DEFAULT_REF; url.value = ''; check(); } } });

  const form = h('form', { class: 'card stack', novalidate: true, on: { submit: async (ev) => {
    ev.preventDefault();
    if (!check() || saving) return;
    saving = true; save.classList.add('busy'); save.disabled = true; saveMsg.hidden = true;
    try {
      const cfg = await fetchConfig();
      cfg.catalogue_repo = repo.value.trim(); cfg.catalogue_ref = ref.value.trim(); cfg.catalogue_url = url.value.trim(); cfg.refresh_hours = Number(hours.value);
      await postConfig(cfg);
      saveMsg.className = 'result ok'; saveMsg.textContent = 'Saved. The service picks this up within a few seconds. Use "Refresh catalogue now" to fetch from the new source.';
    } catch (e) { saveMsg.className = 'result bad'; saveMsg.textContent = 'Not saved: ' + e.message; }
    saving = false; save.classList.remove('busy'); saveMsg.hidden = false; check();
  } } },
    h('h2', { text: 'Catalogue source' }),
    h('div', { class: 'field' }, h('label', { for: 's-repo', text: 'Catalogue repository' }), repo,
      h('p', { class: 'hint', id: 's-repo-hint' }, 'GitHub owner/repo. ', extLink('https://github.com/zfouts/opencatalog', 'Fork zfouts/opencatalog'), ' to run your own catalogue. Only use catalogues you trust: whatever they list can be installed on this repeater.'), errs.repo),
    h('div', { class: 'field narrow' }, h('label', { for: 's-ref', text: 'Branch or tag' }), ref,
      h('p', { class: 'hint', id: 's-ref-hint', text: 'Default: main.' }), errs.ref),
    reset, adv,
    h('div', { class: 'field narrow' }, h('label', { for: 's-hours', text: 'Refresh every (hours)' }), hours,
      h('p', { class: 'hint', id: 's-hours-hint', text: 'How often the catalogue is re-fetched. 1 to 168.' }), errs.hours),
    h('div', { class: 'form-actions' }, save), saveMsg);

  const refreshBtnHost = h('div');
  const root = h('section', { 'aria-labelledby': 'tab-settings', class: 'settings' }, form,
    h('div', { class: 'card stack' }, h('h2', { text: 'Catalogue status' }), info, refreshBtnHost));

  fetchConfig().then((c) => {
    repo.value = str(c.catalogue_repo, 100) || DEFAULT_REPO;
    ref.value = str(c.catalogue_ref, 100) || DEFAULT_REF;
    url.value = str(c.catalogue_url, 500);
    if (url.value) adv.open = true;
    hours.value = Number.isInteger(c.refresh_hours) ? c.refresh_hours : 6;
    loaded = true; check();
  }).catch((e) => { errs.repo.textContent = 'Could not load the settings: ' + e.message; });

  const update = () => {
    const c = cat();
    const warns = Array.isArray(c.warnings) ? c.warnings.map((w) => str(w, 300)).filter(Boolean) : [];
    const nodes = [
      h('dl', { class: 'kv' },
        h('dt', { text: 'Source' }), h('dd', { class: 'mono', text: sourceOf() || 'Not reported yet' }),
        h('dt', { text: 'Active URL' }), h('dd', { class: 'mono', text: str(c.url, 500) || 'Not reported yet' }),
        h('dt', { text: 'Last fetched' }), h('dd', { text: c.fetched_at ? when(c.fetched_at) : 'Not fetched yet' }),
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
  if (s.msg) out.push(h('div', { class: 'banner bad', role: 'alert' }, h('b', { text: s.pill + '. ' }), s.msg));
  const kind = rt && isObj(rt.catalogue) ? rt.catalogue.kind : '';
  if (kind === 'url' || (!kind && rt && isObj(rt.catalogue) && rt.catalogue.default_url === false))
    out.push(h('div', { class: 'banner warn', role: 'alert' }, h('b', { text: 'Custom catalogue URL. ' }),
      'Plugins here come from ', h('span', { class: 'mono', text: sourceOf() || 'a URL you set' }), ', not the default catalogue. Anything it lists can be installed with full access to this repeater. Only continue if you trust it.'));
  else if (kind === 'repo')
    out.push(h('div', { class: 'banner warn', role: 'alert' }, h('b', { text: 'Custom catalogue. ' }),
      'Plugins here come from ', h('span', { class: 'mono', text: sourceOf() }), ', not the default catalogue. Anything it lists can be installed with full access to this repeater. Only use catalogues you trust.'));
  return out;
}
function jobPanel() {
  const j = jobOf();
  if (!j || (!jobRunning() && j.id === dismissedJob)) return [];
  const failed = j.stage === 'failed', done = j.stage === 'done', running = !failed && !done;
  const at = STAGES.indexOf(j.stage);
  const steps = STAGES.slice(0, -1).map((s, i) => h('li', { class: failed ? '' : i < at || done ? 'did' : i === at ? 'now' : '', 'aria-current': i === at && running ? 'step' : null, text: STAGE_LABEL[s] }));
  const title = (str(j.action, 20) === 'update' ? 'Updating ' : 'Installing ') + (str(j.plugin_id, 100) || 'plugin');
  return [h('section', { class: 'job ' + (failed ? 'bad' : done ? 'ok' : ''), 'aria-label': 'Current job', role: failed ? 'alert' : 'status' },
    h('div', { class: 'job-head' }, h('b', { text: failed ? title + ' failed' : done ? title + ': done' : title + '...' }),
      !running ? h('button', { type: 'button', class: 'btn ghost sm', text: 'Dismiss', on: { click: () => { dismissedJob = str(j.id, 60); render(); } } }) : null),
    h('ol', { class: 'steps' }, steps),
    h('p', { class: 'small' }, 'Stage: ', h('b', { text: STAGE_LABEL[j.stage] || str(j.stage, 40) })),
    failed && j.error ? h('p', { class: 'bad', text: str(j.error, 500) }) : null,
    running ? h('p', { class: 'muted small', text: 'Other actions are disabled until this finishes. You can leave this page open.' }) : null)];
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
      h('span', { text: label }), k === 'installed' ? h('span', { class: 'count', id: 'count-installed' }) : null));
  }
  els.tabs.addEventListener('keydown', (e) => {
    const i = VIEWS.findIndex(([k]) => k === view);
    let n = -1;
    if (e.key === 'ArrowRight') n = (i + 1) % VIEWS.length; else if (e.key === 'ArrowLeft') n = (i + VIEWS.length - 1) % VIEWS.length;
    else if (e.key === 'Home') n = 0; else if (e.key === 'End') n = VIEWS.length - 1;
    if (n >= 0) { e.preventDefault(); go(VIEWS[n][0], true); }
  });
}
let lastSig = '';
function render() {
  const s = serviceStatus();
  els.pill.textContent = s.pill; els.pill.className = 'pill ' + s.level;
  els.ver.textContent = rt && rt.version ? 'v' + str(rt.version, 20) : '';
  const n = installedList().length;
  $('#count-installed').textContent = rtState === 'ok' && n ? String(n) : '';
  rebuild(els.banners, banners());
  rebuild(els.job, jobPanel());
  viewApi[view].update();
}

// ---------------------------------------------------------------- polling
let timer = 0;
function schedule(ms) { clearTimeout(timer); timer = setTimeout(poll, ms); }
async function poll() {
  try {
    const r = await fetchRuntime();
    rt = r; rtState = Object.keys(r).length ? 'ok' : 'empty'; rtError = '';
    if (r.updated_at !== beatValue) { beatValue = r.updated_at; beatSeenAt = Date.now(); }
    collectResults();
  } catch (e) {
    rtState = 'error'; rtError = e.message;
    if (!rt) rt = {};
  }
  const sig = JSON.stringify([rt, serviceStatus().level, rtState, rtError, pending.size, [...outcomes]]);
  if (sig !== lastSig) { lastSig = sig; render(); }
  schedule(pending.size || jobRunning() ? FAST_MS : document.hidden ? 8000 : POLL_MS);
}

function boot() {
  els.tabs = $('#tabs'); els.view = $('#view'); els.pill = $('#pill'); els.ver = $('#ver'); els.banners = $('#banners'); els.job = $('#jobpanel');
  buildTabs();
  viewApi.browse = buildBrowse(); viewApi.installed = buildInstalled(); viewApi.settings = buildSettings();
  for (const [k] of VIEWS) els.view.append(viewApi[k].root);
  const start = location.hash.slice(1);
  go(VIEWS.some(([k]) => k === start) ? start : 'browse');
  window.addEventListener('hashchange', () => { const v = location.hash.slice(1); if (v !== view && VIEWS.some(([k]) => k === v)) go(v); });
  poll();
}
boot();
