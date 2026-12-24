// Everything here is read from /api/state, which reads the cluster.
// The dashboard is token-gated: the page is opened with ?token=... and every
// write carries it. Reads need nothing, so a judge can look without it.
const TOKEN = (() => {
  const q = new URLSearchParams(location.search).get('token');
  if (q) { sessionStorage.setItem('sp_token', q); return q; }
  return sessionStorage.getItem('sp_token') || '';
})();
const $ = (id) => document.getElementById(id);
const fmt = (n) => (n === null || n === undefined) ? '-' : Number(n).toLocaleString('en-US');
let activeJob = null;
let controlBox = null;   // {capture: {...}, fork: {...}}

async function api(path, body) {
  const headers = {'X-SP-Token': TOKEN};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const r = await fetch(path, body === undefined ? {headers}
    : {method: 'POST', headers, body: JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  if (!r.ok && data && data.error) {
    // the dashboard is read-only from outside the VM; say so plainly instead of
    // leaving a dead button and an empty steps panel
    throw new Error(data.hint ? data.error + ' - ' + data.hint : data.error);
  }
  return data;
}

function renderMembers(members) {
  $('members').innerHTML = members.map(m => `
    <div class="member">
      <span class="role">${m.role}</span>
      <span class="addr">${m.address || ''} <span class="phase ${m.phase}">${m.phase || m.error || '?'}</span></span>
    </div>`).join('');
}

function renderCounters(s) {
  if (!s) return;
  $('c-acked').textContent = fmt(s.acked);
  $('c-pg').textContent = fmt(s.pg_count);
  $('c-redis').textContent = fmt(s.redis_count);
  const v = $('c-verdict');
  v.textContent = s.consistent ? 'the three agree' : 'the three disagree';
  v.className = 'badge ' + (s.consistent ? 'ok' : 'bad');
  $('c-refused').textContent = s.fenced ? 'fenced: refusing work'
    : `${fmt(s.units_refused)} requests refused during fences`;
}

function renderLoad(l) {
  $('load-state').textContent = l.running ? `running for ${l.since}s, about 60 units a second` : 'not running';
}

function renderSnapshots(rows) {
  const body = document.querySelector('#snapshots tbody');
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="9" class="muted">no points yet, capture one above</td></tr>';
    return;
  }
  body.innerHTML = rows.map(r => `
    <tr>
      <td class="mono">${r.snapshot}</td>
      <td><span class="tag ${r.mode}">${r.mode}</span></td>
      <td class="mono">${r.order || ''}</td>
      <td>${fmt(r.acked)}</td><td>${fmt(r.pg_count)}</td><td>${fmt(r.redis_count)}</td>
      <td>${r.fence_ms ? r.fence_ms + ' ms' : '-'}</td>
      <td>${r.capture_window_ms ? r.capture_window_ms + ' ms' : '-'}</td>
      <td>
        <button data-fork="${r.snapshot}">Fork</button>
        <button class="ghost" data-rm-snap="${r.snapshot}">Remove</button>
      </td>
    </tr>`).join('');
  body.querySelectorAll('[data-fork]').forEach(b => b.onclick = () => fork(b.dataset.fork));
  body.querySelectorAll('[data-rm-snap]').forEach(b => b.onclick = async () => {
    await api('/api/rm', {target: b.dataset.rmSnap, snapshot: true}); refresh();
  });
}

function renderForks(forks) {
  if (!forks.length) {
    $('forks').innerHTML = '<p class="muted">no forks yet. Fork a point and it comes up as its own stack.</p>';
    return;
  }
  $('forks').innerHTML = forks.map(f => {
    const ok = f.consistent;
    return `<div class="fork">
      <h3>${f.fork}</h3>
      <div class="muted mono">${f.url || ''}</div>
      <div class="counts">
        <div><b>${fmt(f.acked)}</b><span>acknowledged</span></div>
        <div><b>${fmt(f.pg_count)}</b><span>Postgres rows</span></div>
        <div><b>${fmt(f.redis_count)}</b><span>Redis counted</span></div>
      </div>
      <div class="verdict ${ok ? 'ok' : 'bad'}">${f.reachable === false
        ? 'its app does not answer: ' + (f.why || '')
        : (ok ? 'agrees with itself, and with the point it came from' : 'torn: the counters disagree')}</div>
      <div class="actions">
        <button data-write="${f.fork}">Write 5 units</button>
        <button class="ghost" data-members="${f.fork}">Read its own members</button>
        <button class="ghost" data-rm-fork="${f.fork}">Remove</button>
      </div>
      <div id="m-${f.fork}" class="muted mono"></div>
    </div>`;
  }).join('');
  document.querySelectorAll('[data-write]').forEach(b => b.onclick = async () => {
    await api('/api/write', {fork: b.dataset.write, n: 5}); refresh();
  });
  document.querySelectorAll('[data-members]').forEach(b => b.onclick = async () => {
    const out = await api('/api/members', {fork: b.dataset.members});
    $('m-' + b.dataset.members).textContent =
      `inside the copy: ${fmt(out.pg_count)} rows in its Postgres, ${fmt(out.redis_count)} in its Redis`;
  });
  document.querySelectorAll('[data-rm-fork]').forEach(b => b.onclick = async () => {
    try { await api('/api/rm', {target: b.dataset.rmFork}); refresh(); } catch (e) { refused(e); }
  });
}

let NOTE = null;   // a refusal worth keeping on screen for a few seconds

function renderSteps(job) {
  if (NOTE && Date.now() < NOTE.until) {
    $('steps').innerHTML = '<li class="bad">' + NOTE.text + '</li>';
    return;
  }
  if (!job) return;
  const list = job.steps.map(s => `<li><span class="at">+${s.at} ms</span>${s.text}</li>`).join('');
  const err = job.error ? `<li class="bad">${job.error}</li>` : '';
  const done = job.done && !job.error ? `<li class="ok">done in ${job.ms} ms</li>` : '';
  $('steps').innerHTML = list + err + done || '<li class="muted">nothing running</li>';
}

function renderControl() {
  if (!controlBox || !controlBox.capture || !controlBox.check) return;
  const c = controlBox.capture, f = controlBox.check;
  const acked = f.acked;
  const pg = f.pg_count;
  const lost = (acked !== undefined && acked !== null && pg !== null && pg !== undefined) ? acked - pg : null;
  const box = document.createElement('div');
  box.className = 'controlbox';
  box.innerHTML = `<b>Control, no fence.</b> The three captures were ${c.capture_window_ms} ms apart.
    The copy's app acknowledges <b>${fmt(acked)}</b> units; its own Postgres has <b>${fmt(pg)}</b> rows.
    ${lost === null ? '' : (lost > 0
      ? `<b>${fmt(lost)} rows the app acknowledged are missing from the database.</b>`
      : 'This run happened to catch no unit in the window; run it again with the write stream on.')}`;
  const forks = $('forks');
  if (!document.querySelector('.controlbox')) forks.parentNode.insertBefore(box, forks);
  else document.querySelector('.controlbox').replaceWith(box);
}

function pollJob(id) {
  // resolves only when the job is done, so callers can chain the next step
  return new Promise((resolve) => {
    const tick = async () => {
      let j;
      try { j = await api('/api/job/' + id); } catch (e) { setTimeout(tick, 400); return; }
      renderSteps(j);
      if (!j.done) { setTimeout(tick, 250); return; }
      refresh();
      resolve(j);
    };
    tick();
  });
}

function refused(e) {
  NOTE = {text: 'refused: ' + String(e.message), until: Date.now() + 12000};
  renderSteps(null);
}

async function capture() {
  $('capture').disabled = true; $('control').disabled = true;
  try {
    const {job} = await api('/api/capture', {fenced: true});
    await pollJob(job);
  } catch (e) {
    refused(e);
    $('capture').disabled = false; $('control').disabled = false;
  }
}

async function control() {
  $('capture').disabled = true; $('control').disabled = true;
  let job;
  try {
    ({job} = await api('/api/capture', {fenced: false, order: 'pg,redis,app'}));
  } catch (e) {
    refused(e);
    $('capture').disabled = false; $('control').disabled = false;
    return;
  }
  const done = await pollJob(job);
  if (!done.result || !done.result.snapshot) {
    $('capture').disabled = false; $('control').disabled = false; return;
  }
  const forkJob = await api('/api/fork', {snapshot: done.result.snapshot,
                                          name: 'control-' + done.result.snapshot.slice(-6)});
  await pollJob(forkJob.job);
  const checkJob = await api('/api/check', {fork: forkJob.name});
  const checked = await pollJob(checkJob.job);
  controlBox = {capture: done.result, check: checked.result || {}};
  renderControl();
  $('capture').disabled = false; $('control').disabled = false;
}

async function fork(snapshot) {
  $('capture').disabled = true; $('control').disabled = true;
  const {job} = await api('/api/fork', {snapshot, name: 'fork-' + snapshot.slice(-6)});
  await pollJob(job);
  $('capture').disabled = false; $('control').disabled = false;
}

async function refresh() {
  try {
    const s = await api('/api/state');
    $('live-dot').className = 'dot on';
    $('live-text').textContent = 'live from the cluster';
    renderMembers(s.members);
    renderCounters(s.stats);
    renderLoad(s.load);
    renderSnapshots(s.snapshots);
    renderForks(s.forks);
    if (!activeJob && s.jobs.length) renderSteps(s.jobs[s.jobs.length - 1]);
  } catch (e) {
    $('live-dot').className = 'dot off';
    $('live-text').textContent = 'not reading the cluster';
  }
}

$('capture').onclick = capture;
$('control').onclick = control;
$('load-start').onclick = async () => { await api('/api/load/start', {}); refresh(); };
$('load-stop').onclick = async () => { await api('/api/load/stop', {}); refresh(); };
refresh();
setInterval(refresh, 1000);
