'use strict';
// App Sync web UI. No external libraries; every piece of text is inserted with textContent.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, '');
    else el.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  };
  const r = await fetch(path, { credentials: 'same-origin', ...opts });
  let data = {};
  try { data = await r.json(); } catch { /* empty body */ }
  if (r.status === 401 && path !== '/api/login') { showLogin(); throw new Error('Signed out'); }
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

let toastTimer;
function toast(msg, bad = false) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast' + (bad ? ' bad' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), bad ? 7000 : 3500);
}

function ago(iso) {
  if (!iso) return 'never';
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

const STATE_TONE = { RUNNING: 'ok', STOPPED: 'info', DEPLOYING: 'warn', STOPPING: 'warn', CRASHED: 'bad', ERROR: 'bad' };
const pill = (text, tone) => h('span', { class: `pill ${tone}` }, text);

// ---------------------------------------------------------------- session
function showLogin() {
  $('#main').classList.add('hidden');
  $('#login').classList.remove('hidden');
  $('#login-password').focus();
}

async function showMain() {
  $('#login').classList.add('hidden');
  $('#main').classList.remove('hidden');
  // The config is a local file and answers at once; the overview waits on SSH to the destination.
  api('/api/config').then((c) => {
    if ($('#route-dst').textContent === '…') $('#route-dst').textContent = c.destination?.host || '—';
  }).catch(() => {});
  await loadOverview();
  pollRuns();
}

$('#login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('#login-error').textContent = '';
  try {
    await api('/api/login', { password: $('#login-password').value });
    $('#login-password').value = '';
    showMain();
  } catch (err) { $('#login-error').textContent = err.message; }
});

$('#btn-logout').addEventListener('click', async () => {
  await api('/api/logout', {}).catch(() => {});
  showLogin();
});

// ---------------------------------------------------------------- tabs
let currentTab = 'apps';
$$('.tabs button').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
function switchTab(tab) {
  currentTab = tab;
  $$('.tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  $$('.tab').forEach((s) => s.classList.toggle('hidden', s.id !== `tab-${tab}`));
  if (tab === 'apps') loadOverview();
  if (tab === 'activity') loadRuns();
  if (tab === 'settings') loadSettings();
  if (tab === 'schedule') loadSchedule();
}

// ---------------------------------------------------------------- apps
let overview = null;
const selected = new Set();

async function loadOverview(refresh = false) {
  try {
    overview = await api('/api/overview' + (refresh ? '?refresh=1' : ''));
    renderOverview();
  } catch (err) {
    if (err.message !== 'Signed out') toast(err.message, true);
  }
}

function appStatus(a) {
  if (a.failed_over) return pill('Failed over', 'warn');
  if (a.last_error) return pill('Error', 'bad');
  if (!a.selected) return pill('Not replicated', 'info');
  if (!a.last_sync) return pill('Not synced yet', 'info');
  return pill('In sync', 'ok');
}

// How healthy is the link for this app? Drives the pipe drawing between the two NAS nodes.
function linkState(a) {
  if (a.failed_over) return { cls: 'reversed', caption: 'failed over · running on standby' };
  if (!a.selected) return { cls: 'off', caption: 'not replicated' };
  if (a.last_error) return { cls: 'broken', caption: 'last sync failed' };
  if (!a.last_sync) return { cls: 'idle', caption: 'waiting for first sync' };
  const age = (Date.now() - new Date(a.last_sync).getTime()) / 3.6e6;
  if (age > 24) return { cls: 'stale', caption: `stale · ${ago(a.last_sync)}` };
  return { cls: 'fresh', caption: `synced ${ago(a.last_sync)}` };
}

function node(role, host, state, detail) {
  const tone = state ? (STATE_TONE[state] || 'info') : 'none';
  return h('div', { class: `node node-${role} tone-${tone}` },
    h('span', { class: 'node-role' }, role === 'src' ? 'source' : 'standby'),
    h('span', { class: 'node-host' }, ...String(host).split('.').flatMap((part, i) => (i ? ['.', h('wbr'), part] : [part]))),
    h('span', { class: 'node-state' }, h('i', { class: 'led', 'aria-hidden': 'true' }), state ? state.toLowerCase() : 'not installed'),
    detail ? h('span', { class: 'node-detail' }, detail) : null);
}

function renderOverview() {
  const o = overview;
  $('#route-dst').textContent = o.destination || '—';
  const banner = $('#apps-banner');
  banner.replaceChildren();
  if (o.source_error) banner.append(h('div', { class: 'banner bad' }, `This NAS: ${o.source_error}`));
  if (o.dest_error) banner.append(h('div', { class: 'banner bad' }, `Destination unreachable: ${o.dest_error}`));

  const repl = o.apps.filter((a) => a.selected);
  const counts = {
    repl: repl.length,
    ok: repl.filter((a) => a.last_sync && !a.last_error && !a.failed_over).length,
    err: o.apps.filter((a) => a.last_error).length,
    fo: o.apps.filter((a) => a.failed_over).length,
  };
  const syncs = repl.map((a) => a.last_sync).filter(Boolean).sort();
  $('#summary').replaceChildren(
    stat(`${counts.ok}/${counts.repl}`, 'lanes in sync', counts.ok === counts.repl && counts.repl ? 'ok' : ''),
    stat(counts.err, 'faults', counts.err ? 'bad' : ''),
    stat(counts.fo, 'failed over', counts.fo ? 'warn' : ''),
    stat(syncs.length ? ago(syncs[0]) : '—', 'oldest sync'),
  );
  $('#apps-updated').textContent = `read ${new Date(o.generated).toLocaleTimeString()}`;

  const lanes = $('#lanes');
  lanes.replaceChildren();
  const hidden = o.apps.length - repl.length;
  if (!o.apps.length) lanes.append(h('p', { class: 'empty' }, 'No apps on this NAS.'));
  else if (!repl.length) lanes.append(h('p', { class: 'empty' }, 'No apps are chosen for replication yet. ',
    h('button', { class: 'small', onclick: chooseApps }, 'Choose apps')));
  repl.forEach((a, i) => {
    const kind = a.custom_app ? 'custom compose' : `${a.catalog_app || 'catalog app'} ${a.human_version || a.version || ''}`;
    const link = linkState(a);
    const dstHost = o.destination || 'standby';
    const dstState = a.dest_state === 'NOT INSTALLED' ? null : a.dest_state;
    const actions = h('div', { class: 'lane-actions' },
      h('button', { class: 'small ghost', onclick: () => showPlan(a.name) }, 'Details'),
      a.failed_over
        ? h('button', { class: 'small', onclick: () => confirmRun('release', a.name) }, 'Resume sync')
        : [
          h('button', { class: 'small', disabled: !a.selected, onclick: () => runSync([a.name]) }, 'Sync'),
          h('button', { class: 'small danger', disabled: !a.selected || !a.last_sync, onclick: () => confirmRun('failover', a.name) }, 'Fail over'),
        ]);
    lanes.append(h('article', { class: `lane link-${link.cls}${a.selected ? '' : ' lane-off'}` },
      h('label', { class: 'lane-check' }, h('input', {
        type: 'checkbox', 'aria-label': `Select ${a.name}`, disabled: !a.selected || !!a.failed_over,
        checked: selected.has(a.name),
        onchange: (e) => { e.target.checked ? selected.add(a.name) : selected.delete(a.name); updateSelection(); },
      })),
      h('div', { class: 'lane-id' },
        h('span', { class: 'lane-no' }, String(i + 1).padStart(2, '0')),
        h('h3', {}, a.name),
        h('span', { class: 'lane-kind', title: `catalog version ${a.version || '?'}` }, kind.trim())),
      h('div', { class: 'flow' },
        node('src', 'this NAS', a.source_state),
        h('div', { class: 'pipe', title: a.last_sync || '' },
          h('span', { class: 'pipe-line', 'aria-hidden': 'true' }, h('span', { class: 'pipe-head' })),
          h('span', { class: 'pipe-caption' }, link.caption)),
        a.dest_state === null
          ? node('dst', dstHost, null, 'unreachable')
          : node('dst', dstHost, dstState, a.dest_version ? `v${a.dest_version}` : null)),
      actions,
      a.last_error ? h('p', { class: 'lane-error', title: a.last_error }, a.last_error) : null,
      a.failed_over ? h('p', { class: 'lane-note' }, `Live on ${dstHost} since ${new Date(a.failed_over).toLocaleString()}. Scheduled syncs skip this app.`) : null,
    ));
  });
  if (hidden && repl.length) {
    lanes.append(h('p', { class: 'lanes-more' },
      `${hidden} other app${hidden === 1 ? ' is' : 's are'} on this NAS but not replicated. `,
      h('button', { class: 'link', onclick: chooseApps }, 'Choose apps')));
  }
  updateSelection();
}

function chooseApps() {
  const o = overview;
  if (!o) return;
  const boxes = o.apps.map((a) => h('input', { type: 'checkbox', value: a.name, checked: a.selected }));
  const later = h('input', { type: 'checkbox', checked: o.include_new });
  const msg = h('span', { class: 'small' });
  const save = h('button', { class: 'primary', onclick: async () => {
    save.disabled = true;
    try {
      await api('/api/app-selection', { apps: boxes.filter((b) => b.checked).map((b) => b.value), include_new: later.checked });
      closeModal();
      toast('App choice saved');
      loadOverview(true);
    } catch (err) { msg.className = 'small bad-text'; msg.textContent = err.message; save.disabled = false; }
  } }, 'Save');
  const setAll = (v) => boxes.forEach((b) => { b.checked = v; });
  openModal('Choose apps to replicate',
    h('p', { class: 'muted' }, 'Only the apps you tick are copied to the standby and shown on the lanes page.'),
    h('div', { class: 'row' },
      h('button', { class: 'small ghost', onclick: () => setAll(true) }, 'All'),
      h('button', { class: 'small ghost', onclick: () => setAll(false) }, 'None')),
    h('ul', { class: 'choose-list' }, o.apps.map((a, i) => h('li', {},
      h('label', { class: 'checkbox' }, boxes[i],
        h('span', { class: 'choose-name' }, a.name),
        h('span', { class: 'choose-kind' }, a.custom_app ? 'custom compose' : `${a.catalog_app || 'catalog app'} ${a.human_version || a.version || ''}`.trim()),
        a.failed_over ? h('span', { class: 'choose-kind warn-text' }, 'failed over') : null)))),
    h('label', { class: 'checkbox choose-later' }, later, 'Also replicate apps installed on this NAS later'),
    h('div', { class: 'row' }, save, h('button', { class: 'ghost', onclick: closeModal }, 'Cancel'), msg),
  );
}
$('#btn-choose-apps').addEventListener('click', chooseApps);

function stat(n, label, tone = '') { return h('div', { class: `stat ${tone}` }, h('div', { class: 'n' }, n), h('div', { class: 'l' }, label)); }

function updateSelection() {
  const valid = new Set((overview?.apps || []).filter((a) => a.selected && !a.failed_over).map((a) => a.name));
  for (const n of [...selected]) if (!valid.has(n)) selected.delete(n);
  $('#btn-sync-selected').disabled = selected.size === 0;
  $('#btn-sync-selected').textContent = selected.size ? `Sync selected (${selected.size})` : 'Sync selected';
  $('#check-all').checked = valid.size > 0 && selected.size === valid.size;
}

$('#check-all').addEventListener('change', (e) => {
  selected.clear();
  if (e.target.checked) overview.apps.filter((a) => a.selected && !a.failed_over).forEach((a) => selected.add(a.name));
  renderOverview();
});
$('#btn-sync-selected').addEventListener('click', () => runSync([...selected]));
$('#btn-sync-all').addEventListener('click', () => runSync([]));
$('#btn-refresh').addEventListener('click', () => loadOverview(true));

async function runSync(apps) {
  try {
    const r = await api('/api/run', { cmd: 'sync', apps });
    toast(apps.length ? `Sync started for ${apps.join(', ')}` : 'Sync started for all configured apps');
    selected.clear();
    openRun(r.id);
  } catch (err) { toast(err.message, true); }
}

// ---------------------------------------------------------------- modal
function openModal(title, ...content) {
  $('#modal-title').textContent = title;
  $('#modal-body').replaceChildren(...content.flat().filter((c) => c !== null && c !== undefined && c !== false));
  $('#modal').classList.remove('hidden');
}
function closeModal() { $('#modal').classList.add('hidden'); }
$('#modal-close').addEventListener('click', closeModal);
$('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });

async function showPlan(name) {
  openModal(name, h('p', { class: 'muted' }, 'Reading app configuration from both systems…'));
  try {
    const p = await api('/api/plan?app=' + encodeURIComponent(name));
    const list = (items, render) => (items.length ? h('ul', {}, items.map((i) => h('li', {}, render(i)))) : h('p', { class: 'muted' }, 'None'));
    const map = ([a, b]) => h('span', { class: 'mapping' }, a, h('span', { class: 'arrow' }, '→'), b);
    openModal(name,
      h('p', { class: 'muted' }, p.custom_app ? 'Custom (compose) app' : `${p.catalog_app} from the ${p.train} train, version ${p.version}`),
      p.problems.length ? h('div', { class: 'banner bad' }, h('strong', {}, 'Must fix before it can sync'), list(p.problems, (x) => x)) : null,
      h('h3', {}, 'Datasets replicated'), list(p.datasets, map),
      (p.external || []).length ? [h('h3', {}, 'Settings only (data kept in sync another way)'), list(p.external, map)] : null,
      h('h3', {}, 'Paths rewritten on the destination'), list(Object.entries(p.path_map), map),
      h('h3', {}, 'Things to check on the destination'),
      list(p.warnings, (x) => x),
      p.warnings.length ? h('p', { class: 'small muted' }, 'Change these with value overrides in Settings.') : null,
    );
  } catch (err) {
    openModal(name, h('div', { class: 'banner bad' }, err.message));
  }
}

function confirmRun(cmd, name) {
  const text = {
    failover: {
      title: `Fail over ${name}`,
      body: [
        `This stops ${name} on this NAS, copies the latest changes to ${overview.destination}, and starts it there.`,
        'Scheduled syncs will skip this app afterwards so the copy that is now live is never overwritten.',
      ],
      button: 'Fail over',
    },
    release: {
      title: `Resume syncing ${name}`,
      body: [
        `Only do this when ${name} is running on THIS NAS again and is stopped on ${overview.destination}.`,
        `The next sync replaces the copy on ${overview.destination} with this NAS's copy. Changes made there since the failover are lost.`,
      ],
      button: 'Resume sync',
    },
  }[cmd];
  const input = h('input', { placeholder: name, autocomplete: 'off', 'aria-label': 'App name' });
  const go = h('button', { class: 'danger solid', disabled: true }, text.button);
  input.addEventListener('input', () => { go.disabled = input.value !== name; });
  go.addEventListener('click', async () => {
    go.disabled = true;
    try {
      const r = await api('/api/run', { cmd, apps: [name], confirm: input.value });
      closeModal();
      toast(`${text.button} started for ${name}`);
      openRun(r.id);
    } catch (err) { toast(err.message, true); go.disabled = false; }
  });
  openModal(text.title,
    ...text.body.map((t) => h('p', {}, t)),
    h('label', {}, `Type ${name} to confirm`, input),
    h('div', { class: 'confirm-actions' }, h('button', { onclick: closeModal }, 'Cancel'), go));
  input.focus();
}

// ---------------------------------------------------------------- activity
let currentRun = null;
let logOffset = 0;
let logTimer = null;
let wasBusy = false;

const RUN_TONE = { ok: 'ok', running: 'warn', failed: 'bad', error: 'bad', skipped: 'info', interrupted: 'bad' };
const RUN_LABEL = { sync: 'Sync', failover: 'Failover', release: 'Resume sync' };

async function loadRuns() {
  try {
    const r = await api('/api/runs');
    setBusy(r.busy);
    const ul = $('#runs-list');
    ul.replaceChildren();
    if (!r.runs.length) ul.append(h('li', { class: 'muted' }, 'No runs yet.'));
    for (const run of r.runs) {
      ul.append(h('li', { class: run.id === currentRun ? 'active' : '', onclick: () => openRun(run.id) },
        h('div', {}, h('div', {}, RUN_LABEL[run.cmd] || run.cmd, run.target ? ` · ${run.target}` : ''),
          h('div', { class: 'sub' }, new Date(run.started).toLocaleString())),
        pill(run.status, RUN_TONE[run.status] || 'info')));
    }
    if (!currentRun && r.runs.length && currentTab === 'activity') openRun(r.runs[0].id, false);
  } catch (err) {
    if (err.message !== 'Signed out') toast(err.message, true);
  }
}

function openRun(id, switchToTab = true) {
  if (switchToTab && currentTab !== 'activity') switchTab('activity');
  currentRun = id;
  logOffset = 0;
  $('#log-text').textContent = '';
  $$('#runs-list li').forEach((li) => li.classList.remove('active'));
  clearTimeout(logTimer);
  tailLog();
}

async function tailLog() {
  if (!currentRun) return;
  const id = currentRun;
  try {
    const r = await api(`/api/log?id=${encodeURIComponent(id)}&offset=${logOffset}`);
    if (id !== currentRun) return;
    const pre = $('#log-text');
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.append(r.text);
    logOffset = r.offset;
    if (atBottom) pre.scrollTop = pre.scrollHeight;
    const info = r.info;
    $('#log-title').textContent = `${RUN_LABEL[info.cmd] || info.cmd}${info.target ? ' · ' + info.target : ''} — ${new Date(info.started).toLocaleString()}`;
    $('#log-status').replaceChildren(pill(info.status, RUN_TONE[info.status] || 'info'));
    if (info.status === 'running') logTimer = setTimeout(tailLog, 1500);
    else loadRuns();
  } catch (err) {
    $('#log-status').replaceChildren(pill('error', 'bad'));
    $('#log-text').textContent = err.message;
  }
}
$('#btn-runs-refresh').addEventListener('click', loadRuns);

function setBusy(busy) {
  $('#busy').classList.toggle('hidden', !busy);
  $('#btn-sync-all').disabled = busy;
  if (wasBusy && !busy && currentTab === 'apps') loadOverview(true);
  wasBusy = busy;
}

async function pollRuns() {
  try {
    const r = await api('/api/runs');
    setBusy(r.busy);
    if (currentTab === 'activity') loadRuns();
  } catch { /* shown elsewhere */ }
  setTimeout(pollRuns, wasBusy ? 3000 : 20000);
}

// ---------------------------------------------------------------- settings
const form = $('#settings-form');
const splitList = (s) => s.split(',').map((x) => x.trim()).filter(Boolean);

function kvRow(container, a = '', b = '', bIsSelect = false) {
  const left = h('input', { value: a, placeholder: bIsSelect ? 'app name' : 'tank/apps', 'aria-label': 'From' });
  const right = bIsSelect
    ? h('select', { 'aria-label': 'Mode' }, h('option', { value: 'stop' }, 'Stop while snapshotting'), h('option', { value: 'none' }, 'Live'))
    : h('input', { value: b, placeholder: 'backup/apps', 'aria-label': 'To' });
  if (bIsSelect) right.value = b || 'stop';
  const row = h('div', { class: 'kv' }, left, h('span', { class: 'arrow' }, bIsSelect ? ':' : '→'), right,
    h('button', { type: 'button', class: 'ghost small', 'aria-label': 'Remove', onclick: () => row.remove() }, '✕'));
  container.append(row);
}
const readKv = (container) => Object.fromEntries($$('.kv', container)
  .map((r) => [r.children[0].value.trim(), r.children[2].value.trim()]).filter(([k, v]) => k && v));

$('#btn-add-map').addEventListener('click', () => kvRow($('#map-rows')));
$('#btn-add-quiesce').addEventListener('click', () => kvRow($('#quiesce-rows'), '', 'stop', true));

let loadedConfig = null;
async function loadInterfaces(current) {
  const sel = form.interface;
  sel.replaceChildren(h('option', { value: '' }, 'Automatic (follow the routing table)'));
  let list = [];
  try { list = (await api('/api/interfaces')).interfaces; } catch { /* listed below if configured */ }
  for (const i of list) {
    const bits = [i.addresses.join(', ') || 'no address', i.description, i.up ? '' : 'link down'].filter(Boolean);
    sel.append(h('option', { value: i.name }, `${i.name} · ${bits.join(' · ')}`));
  }
  if (current && !list.some((i) => i.name === current)) sel.append(h('option', { value: current }, `${current} · not found on this NAS`));
  sel.value = current;
}

async function loadSettings() {
  try {
    const c = await api('/api/config');
    loadedConfig = c;
    const d = c.destination || {};
    form.host.value = d.host || '';
    form.user.value = d.user || 'root';
    form.port.value = d.port || 22;
    form.ssh_key.value = d.ssh_key || '';
    await loadInterfaces(d.interface || '');
    form.sudo.checked = d.sudo ?? (d.user && d.user !== 'root');
    form.apps.value = (c.apps || ['*']).join(', ');
    form.exclude.value = (c.exclude || []).join(', ');
    form.skip_data.value = (c.skip_data || []).join(', ');
    form.quiesce.value = c.quiesce || 'none';
    form.keep_snapshots.value = c.keep_snapshots ?? 3;
    form.raw_send.checked = !!c.raw_send;
    form.allow_overwrite.checked = !!c.allow_overwrite;
    form.version_fallback.checked = c.version_fallback !== false;
    form.healthcheck_url.value = c.healthcheck_url || '';
    form.value_overrides.value = JSON.stringify(c.value_overrides || {}, null, 2);
    $('#map-rows').replaceChildren();
    Object.entries(c.dataset_map || {}).forEach(([a, b]) => kvRow($('#map-rows'), a, b));
    $('#quiesce-rows').replaceChildren();
    Object.entries(c.quiesce_per_app || {}).forEach(([a, b]) => kvRow($('#quiesce-rows'), a, b, true));
    $('#settings-msg').textContent = '';
  } catch (err) { toast(err.message, true); }
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const msg = $('#settings-msg');
  let overrides;
  try { overrides = JSON.parse(form.value_overrides.value || '{}'); } catch (err) {
    msg.className = 'small bad-text'; msg.textContent = `Value overrides: ${err.message}`; return;
  }
  const cfg = {
    ...(loadedConfig || {}),
    destination: {
      host: form.host.value.trim(), user: form.user.value.trim() || 'root', port: Number(form.port.value) || 22,
      ssh_key: form.ssh_key.value.trim() || undefined, sudo: form.sudo.checked,
      interface: form.interface.value || undefined,
    },
    apps: splitList(form.apps.value).length ? splitList(form.apps.value) : ['*'],
    exclude: splitList(form.exclude.value),
    dataset_map: readKv($('#map-rows')),
    skip_data: splitList(form.skip_data.value),
    quiesce: form.quiesce.value,
    quiesce_per_app: readKv($('#quiesce-rows')),
    keep_snapshots: Number(form.keep_snapshots.value) || 3,
    raw_send: form.raw_send.checked,
    allow_overwrite: form.allow_overwrite.checked,
    version_fallback: form.version_fallback.checked,
    healthcheck_url: form.healthcheck_url.value.trim() || null,
    value_overrides: overrides,
  };
  try {
    await api('/api/config', cfg);
    msg.className = 'small ok-text'; msg.textContent = 'Saved.';
    loadedConfig = cfg;
  } catch (err) { msg.className = 'small bad-text'; msg.textContent = err.message; }
});

$('#btn-test').addEventListener('click', async () => {
  const out = $('#test-result');
  out.className = 'small muted'; out.textContent = 'Testing… (save first if you changed the destination)';
  try {
    const r = await api('/api/test-connection', {});
    if (r.ok) {
      out.className = 'small ok-text';
      out.textContent = `Connected${r.interface ? ` through ${r.interface}` : ''}. This NAS: ${r.source_version}. `
        + `Destination: ${r.dest_version}, apps on ${r.dest_apps_dataset}.`
        + (r.warning ? ` ${r.warning}` : '');
    } else { out.className = 'small bad-text'; out.textContent = r.error; }
  } catch (err) { out.className = 'small bad-text'; out.textContent = err.message; }
});

// ---------------------------------------------------------------- schedule
const sform = $('#schedule-form');
const CRON_FIELDS = ['minute', 'hour', 'dom', 'month', 'dow'];
sform.preset.addEventListener('change', () => {
  const custom = sform.preset.value === 'custom';
  $('#cron-custom').classList.toggle('hidden', !custom);
  if (!custom) sform.preset.value.split(' ').forEach((v, i) => { sform[CRON_FIELDS[i]].value = v; });
});

async function loadSchedule() {
  try {
    const s = await api('/api/schedule');
    sform.enabled.checked = s.exists ? s.enabled : true;
    CRON_FIELDS.forEach((f) => { sform[f].value = s.schedule[f]; });
    const expr = CRON_FIELDS.map((f) => s.schedule[f]).join(' ');
    const match = [...sform.preset.options].find((o) => o.value === expr);
    sform.preset.value = match ? expr : 'custom';
    $('#cron-custom').classList.toggle('hidden', !!match);
    $('#cron-command').textContent = s.command;
    $('#schedule-msg').className = 'small muted';
    $('#schedule-msg').textContent = s.exists ? '' : 'No schedule yet. Saving creates the TrueNAS Cron Job.';
  } catch (err) { toast(err.message, true); }
}

sform.addEventListener('submit', async (e) => {
  e.preventDefault();
  const msg = $('#schedule-msg');
  try {
    await api('/api/schedule', {
      enabled: sform.enabled.checked,
      schedule: Object.fromEntries(CRON_FIELDS.map((f) => [f, sform[f].value.trim() || '*'])),
    });
    msg.className = 'small ok-text'; msg.textContent = 'Saved to TrueNAS Cron Jobs.';
  } catch (err) { msg.className = 'small bad-text'; msg.textContent = err.message; }
});

// ---------------------------------------------------------------- start
(async () => {
  try {
    const s = await api('/api/session');
    s.authenticated ? showMain() : showLogin();
  } catch { showLogin(); }
})();
