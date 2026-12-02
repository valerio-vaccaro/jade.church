'use strict';
// Status page: emulators running and pending, and the CPU/memory they and the platform use.
// Data: GET /_status, from the session broker (one emulator per visitor) or from jade_web.py
// (a single emulator), refreshed every 2 seconds.

const $ = (sel) => document.querySelector(sel);
const REFRESH_MS = 2000;

// element helper: h('td', {class: 'x', title: 'y'}, child, 'text', …)
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') el.className = v; else el.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
  return el;
}

function fmtBytes(n) {
  if (n === null || n === undefined) return '–';
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`;
  return `${Math.round(n / 1024 ** 2)} MB`;
}
function fmtCpu(c) { return c === null || c === undefined ? '–' : `${c < 10 ? c.toFixed(1) : Math.round(c)} %`; }
function fmtAge(sec) {
  if (sec === null || sec === undefined || !isFinite(sec)) return '–';
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec}s`;
  if (sec < 3600) return `${Math.floor(sec / 60)}m ${String(sec % 60).padStart(2, '0')}s`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ${String(Math.floor(sec % 3600 / 60)).padStart(2, '0')}m`;
  return `${Math.floor(sec / 86400)}d ${Math.floor(sec % 86400 / 3600)}h`;
}
const since = (t, now) => (t ? fmtAge(now - t) : '–');

// a value with a thin meter under it; the number is always written out
function meter(text, frac, title) {
  const f = Math.max(0, Math.min(1, frac || 0));
  return h('div', { class: 'st-meter', title },
    h('span', { class: 'st-meter-val' }, text),
    h('span', { class: 'st-meter-track', 'aria-hidden': 'true' },
      h('span', { class: 'st-meter-fill', style: `width:${(f * 100).toFixed(1)}%` })));
}
const cpuCell = (u, cores) => (u ? meter(fmtCpu(u.cpu), u.cpu / 100,
  `${fmtCpu(u.cpu)} of one core (${cores} cores in this machine)`) : '–');
const memCell = (u, scale) => (u ? meter(fmtBytes(u.rss), u.rss / scale,
  `${fmtBytes(u.rss)} resident memory${u.threads ? `, ${u.threads} threads` : ''}`) : '–');

// state chip: a symbol and a word, colour only on top of them
const STATES = {
  running: ['●', 'running', 'ok'], starting: ['◐', 'starting', 'warn'], stopping: ['◑', 'stopping', 'warn'],
  free: ['○', 'free', 'muted'], disabled: ['⊘', 'disabled', 'muted'], full: ['⏳', 'waiting for a slot', 'warn'],
  stopped: ['■', 'stopped (idle)', 'muted'], failed: ['✕', 'failed', 'bad'],
};
function chip(state, busy) {
  const [sym, word, tone] = STATES[state] || ['?', state, 'muted'];
  return h('span', { class: `st-chip ${tone}` }, h('span', { 'aria-hidden': 'true' }, sym), ` ${word}`,
    busy ? h('span', { class: 'st-busy' }, ' · flow running') : null);
}
const who = (label, you) => (label ? h('span', {}, h('code', {}, label), you ? h('span', { class: 'st-you' }, ' you') : null) : '–');

function table(el, head, rows, empty) {
  el.textContent = '';
  el.append(h('thead', {}, h('tr', {}, head.map(([label, cls]) => h('th', { class: cls }, label)))));
  const body = h('tbody');
  if (!rows.length) body.append(h('tr', {}, h('td', { colspan: head.length, class: 'st-empty' }, empty)));
  for (const r of rows) body.append(h('tr', { class: r.cls }, r.cells.map((c, i) => h('td', { class: head[i][1] }, c))));
  el.append(body);
}

function tile(label, value, sub, frac) {
  return h('div', { class: 'st-tile' },
    h('div', { class: 'st-tile-label' }, label),
    h('div', { class: 'st-tile-value' }, value),
    sub ? h('div', { class: 'st-tile-sub' }, sub) : null,
    frac !== undefined ? h('span', { class: 'st-meter-track', 'aria-hidden': 'true' },
      h('span', { class: 'st-meter-fill', style: `width:${(Math.max(0, Math.min(1, frac)) * 100).toFixed(1)}%` })) : null);
}

function render(d) {
  const now = d.now;
  const cores = d.host.cpus;
  const broker = d.mode === 'broker';
  const count = (st) => d.slots.filter((s) => s.state === st).length;
  const usable = d.slots.filter((s) => s.state !== 'disabled').length;
  const waiting = d.pending.filter((p) => p.state === 'full').length;
  const stopped = d.pending.filter((p) => p.state === 'stopped').length;
  const emu = d.platform.emulators.usage || { rss: 0, cpu: 0 };
  const total = d.platform.total.usage || { rss: 0, cpu: 0 };
  const memTotal = d.host.mem_total;

  $('#st-mode').textContent = broker
    ? `Session broker: one emulator per visitor, ${d.slots_total} slots, stopped after ${d.idle_timeout} s idle. Up for ${since(d.started, now)}.`
    : `Single emulator (./run.sh). Start with ./run.sh --broker for one emulator per visitor. Up for ${since(d.started, now)}.`;

  const tiles = $('#st-tiles');
  tiles.textContent = '';
  tiles.append(...[
    tile('Emulators running', `${count('running')} / ${usable}`,
      broker ? `${count('starting') + count('stopping')} starting or stopping · ${count('free')} free` : null,
      count('running') / Math.max(1, usable)),
    broker ? tile('Pending', `${waiting + stopped}`, `${waiting} waiting for a slot · ${stopped} stopped (idle)`) : null,
    tile('Emulators use', fmtBytes(emu.rss), `${fmtCpu(emu.cpu)} CPU`, memTotal ? emu.rss / memTotal : undefined),
    tile('Platform uses', fmtBytes(total.rss), `${fmtCpu(total.cpu)} CPU · everything jade.church runs`,
      memTotal ? total.rss / memTotal : undefined),
    tile('Machine memory', memTotal ? `${Math.round((memTotal - d.host.mem_available) / memTotal * 100)} %` : '–',
      `${memTotal ? `${fmtBytes(memTotal - d.host.mem_available)} of ${fmtBytes(memTotal)} · ` : ''}${cores} cores${d.host.load ? ` · load ${d.host.load[0]}` : ''}`,
      memTotal ? (memTotal - d.host.mem_available) / memTotal : undefined),
  ].filter(Boolean));

  // one memory scale for every emulator row, so the meters compare
  const memScale = Math.max(256 * 1024 ** 2, ...d.slots.map((s) => s.usage?.rss || 0));
  table($('#st-slots'), [['Slot', 'num'], ['State'], ['Visitor'], ['Firmware'], ['Up for', 'num'],
    ['Auto-stop', 'num'], ['TCP port', 'num'], ['CPU'], ['Memory'], ['Processes', 'num']],
  d.slots.map((s) => {
    const active = s.session !== undefined && s.state !== 'free' && s.state !== 'disabled';
    const visitor = active ? who(s.session, s.you)
      : s.kept_for ? h('span', { class: 'muted-ink' }, 'kept for ', h('code', {}, s.kept_for), ` · free for ${since(s.free_since, now)}`)
        : h('span', { class: 'muted-ink' }, '–');
    const autostop = s.state !== 'running' ? '–' : s.busy ? 'paused'
      : s.idle_left === null || s.idle_left === undefined ? 'never' : fmtAge(s.idle_left);
    return {
      cls: s.you && broker ? 'st-mine' : !active ? 'st-idle-row' : null,
      cells: [String(s.slot), chip(s.state, s.busy), visitor, active ? h('code', {}, s.firmware) : '–',
        active ? since(s.started, now) : '–', autostop, s.tcp_port ? String(s.tcp_port) : '–',
        cpuCell(s.usage, cores), memCell(s.usage, memScale), s.usage ? String(s.usage.procs) : '–'],
    };
  }), 'No slots.');

  $('#st-pending-card').hidden = !broker;
  $('#st-pending-count').textContent = d.pending.length ? `(${d.pending.length})` : '';
  table($('#st-pending'), [['Visitor'], ['State'], ['For', 'num'], ['Last slot', 'num'], ['Firmware'], ['Note']],
    d.pending.map((p) => ({
      cls: p.you ? 'st-mine' : null,
      cells: [who(p.session, p.you), chip(p.state), since(p.since, now), p.last_slot ? String(p.last_slot) : '–',
        h('code', {}, p.firmware),
        p.state === 'full' ? 'starts on its next action, when a slot is free'
          : p.state === 'stopped' ? `storage ${p.stored ? 'kept' : 'empty'} · ${p.error || 'starts again on its next action'}`
            : p.error || ''],
    })), 'Nobody is waiting.');

  const P = d.platform;
  const proc = (name, what, x) => ({
    cells: [h('span', {}, h('strong', {}, name), h('span', { class: 'muted-ink' }, ` · ${what}`)),
      x.pid ? String(x.pid) : x.external ? 'elsewhere' : '–', x.started ? since(x.started, now) : '–',
      cpuCell(x.usage, cores), memCell(x.usage, memTotal || total.rss || 1),
      x.usage ? String(x.usage.procs) : '–'],
  });
  const rows = broker ? [
    proc('broker', 'web front, sessions, TCP ports', P.broker),
    proc('hub', 'pages and shared data', P.hub),
    proc('pinserver', 'shared test pinserver', P.pinserver),
  ] : [
    proc('server', 'jade_web.py', P.server),
    proc('pinserver', 'test pinserver', P.pinserver),
  ];
  rows.push(proc('emulators', `${count('running') + count('starting') + count('stopping')} running`, P.emulators));
  rows.push({ cls: 'st-total', ...proc('total', 'all of the above', P.total) });
  table($('#st-platform'), [['Part'], ['PID', 'num'], ['Up for', 'num'], ['CPU'], ['Memory (of machine)'], ['Processes', 'num']],
    rows, '');

  const host = $('#st-host');
  host.textContent = '';
  host.append(
    `${cores} CPU cores`,
    d.host.load ? ` · load average ${d.host.load.join(' / ')} (1 / 5 / 15 min)` : '',
    memTotal ? ` · memory ${fmtBytes(memTotal - d.host.mem_available)} used of ${fmtBytes(memTotal)}, ${fmtBytes(d.host.mem_available)} available` : '',
  );
}

let timer = null;
async function refresh() {
  const pill = $('#st-updated');
  try {
    const res = await fetch('/_status', { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    render(await res.json());
    pill.textContent = new Date().toLocaleTimeString();
    pill.title = 'Last updated';
    pill.className = 'pill ok';
  } catch (e) {
    pill.textContent = `not reachable (${e.message})`;
    pill.className = 'pill bad';
  }
}
function schedule() {
  clearInterval(timer);
  timer = $('#st-live').checked ? setInterval(refresh, REFRESH_MS) : null;
}
$('#st-live').onchange = () => { schedule(); if ($('#st-live').checked) refresh(); };
document.addEventListener('visibilitychange', () => { if (!document.hidden && $('#st-live').checked) refresh(); });
refresh();
schedule();
