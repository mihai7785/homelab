'use strict';
// Read-only dashboard. Every value is escaped; an unknown source never shows counts.
const $ = id => document.getElementById(id);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const dotClass = s => s === 'ok' ? 'ok' : s === 'partial' ? 'partial' : s === 'bad' ? 'bad' : '';
const dot = s => `<span class="dot ${dotClass(s)}"></span>`;
const label = s => s === 'ok' ? 'Available' : s === 'partial' ? 'Partial' : 'Unknown';
const stamp = v => { const d = v ? new Date(v) : null; return d && !isNaN(d) ? d.toLocaleString() : '—'; };
const placeholder = msg => `<div class="card small">${esc(msg)}</div>`;
const unavailable = src => `Source unavailable (${src.error || 'unknown'})`;

function sourceLine(src) {
  if (!src || src.status === 'unknown') return `Unknown · ${unavailable(src || {})} · checked ${stamp(src && src.checked_at)}`;
  const errs = (src.errors || []).length ? ` (${src.errors.join(', ')})` : '';
  return `${label(src.status)}${errs} · observed ${stamp(src.observed_at)}${src.sample ? ' · SAMPLE DATA' : ''}`;
}

function summaryCard(name, src, big, detail) {
  const known = src && src.status !== 'unknown';
  return `<div class="card"><div class="row"><h2>${esc(name)}</h2><span class="status">${dot(src && src.status)}${label(src && src.status)}</span></div>` +
    `<div class="metric">${known ? esc(big) : '—'}</div><div class="small">${esc(known ? detail : unavailable(src || {}))}</div></div>`;
}

function proxmoxSummary(p) {
  const nodes = p.nodes, guests = p.guests;
  const big = nodes ? `${nodes.filter(n => n.state === 'online').length}/${nodes.length} hosts online` : '— hosts';
  const detail = guests ? `${guests.length} guests · ${guests.filter(g => g.state === 'running').length} running` : 'Guest list unavailable';
  return summaryCard('Proxmox', p, big, detail + (p.status === 'partial' ? ' · incomplete' : ''));
}

function k3sSummary(k) {
  const nodes = k.nodes || [];
  const bad = (k.not_ready_pods || []).length;
  return summaryCard('k3s', k, `${nodes.filter(n => n.ready === 'True').length}/${nodes.length} nodes Ready`,
    `${k.pod_count} pods · ${bad} not ready` + (k.status === 'partial' ? ' · incomplete' : ''));
}

function agentSummary(a) {
  return summaryCard('Lab agent', a, a.hostname, `${a.memory_available_mib} MiB RAM available`);
}

function renderProxmox(p) {
  $('pve-source').textContent = sourceLine(p);
  const known = p.status !== 'unknown';
  $('pve-nodes').innerHTML = !known ? placeholder(unavailable(p)) : p.nodes === null || p.nodes === undefined
    ? placeholder('Node endpoint unavailable in this snapshot') : p.nodes.length ? p.nodes.map(n => {
      const hasMem = n.memory_total_mib > 0 && n.memory_used_mib !== null;
      const pct = hasMem ? Math.max(0, Math.min(100, Math.round(n.memory_used_mib / n.memory_total_mib * 100))) : null;
      const state = n.state === 'online' ? 'ok' : n.state === 'offline' ? 'bad' : '';
      return `<div class="node"><div class="row"><strong>${esc(n.name)}</strong><span class="status">${dot(state)}${esc(n.state)}</span></div>` +
        `<div class="bar"><i data-pct="${pct ?? 0}"></i></div><div class="small">` +
        (hasMem ? `${esc(n.memory_used_mib)} / ${esc(n.memory_total_mib)} MiB host memory · ${pct}%` : 'Host memory unknown') + '</div></div>';
    }).join('') : placeholder('No nodes reported');
  // CSP forbids inline style attributes; set widths through the CSSOM instead.
  document.querySelectorAll('#pve-nodes .bar i').forEach(el => { el.style.width = el.dataset.pct + '%'; });
  const guests = p.guests;
  $('guests').innerHTML = !known ? `<tr><td colspan="5" class="small">${esc(unavailable(p))}</td></tr>`
    : !guests ? '<tr><td colspan="5" class="small">Guest endpoint unavailable in this snapshot</td></tr>'
    : guests.length ? guests.map(g => `<tr><td>${esc(g.name)}</td><td>${esc(g.vmid)}</td><td>${esc(g.node)}</td><td>${esc(g.kind)}</td>` +
      `<td><span class="pill ${g.state === 'running' ? 'up' : ''}">${esc(g.state)}</span></td></tr>`).join('')
    : '<tr><td colspan="5" class="small">No guests reported</td></tr>';
}

function renderK3s(k) {
  $('k3s-source').textContent = sourceLine(k);
  if (k.status === 'unknown') {
    $('k3s-nodes').innerHTML = placeholder(unavailable(k));
    $('exceptions').innerHTML = `<span class="error">Pod readiness unknown: ${esc(unavailable(k))}</span>`;
    return;
  }
  $('k3s-nodes').innerHTML = k.nodes.map(n => `<div class="node row"><strong>${esc(n.name)}</strong>` +
    `<span class="status">${dot(n.ready === 'True' ? 'ok' : n.ready === 'False' ? 'bad' : '')}${n.ready === 'True' ? 'Ready' : 'Not ready (' + esc(n.ready) + ')'}</span></div>`).join('');
  const bad = k.not_ready_pods || [];
  const completed = k.completed_pod_count ? ` ${esc(k.completed_pod_count)} completed pods are not counted as exceptions.` : '';
  $('exceptions').innerHTML = (bad.length
    ? `<span class="warning">${bad.length} non-ready pods:</span> ` + bad.slice(0, 10).map(x =>
      `${esc(x.namespace)}/${esc(x.name)} (${esc(x.phase)}${x.reason ? ', ' + esc(x.reason) : ''})`).join(' · ') + (bad.length > 10 ? ' · …' : '')
    : 'No non-ready pods in the current snapshot.') + completed;
}

function renderAgent(a) {
  $('agent-source').textContent = `127.0.0.1 only · ${sourceLine(a)}`;
  $('agent').innerHTML = a.status === 'unknown'
    ? `<div class="status">${dot('')}Unknown · ${esc(unavailable(a))}. Start it with <code>python -m homelab_control_plane agent</code>.</div>`
    : `<div class="row"><strong>${esc(a.hostname)}</strong><span class="status">${dot('ok')}${a.sample ? 'Sample data' : 'Connected via gRPC'}</span></div>` +
      `<div class="small agentdetail">${esc(a.os)} · ${esc(a.cpu_cores)} CPU cores · load 1m ${esc(a.cpu_load_1m)} · RAM available ${esc(a.memory_available_mib)} / ${esc(a.memory_total_mib)} MiB · disk free ${esc(a.disk_free_mib)} / ${esc(a.disk_total_mib)} MiB</div>` +
      `<div class="small">Observed ${esc(stamp(a.observed_at))}</div>`;
}

function render(data) {
  const s = data.sources || {};
  const missing = {status: 'unknown', error: data.sources ? 'missing_from_response' : 'dashboard_unreachable'};
  const p = s.proxmox || missing, k = s.kubernetes || missing, a = s.agent || missing;
  const banner = $('mode-banner');
  banner.hidden = !data.sample_data;
  banner.textContent = data.sample_data ? 'DEMO MODE · bundled fictional sample data · not live infrastructure' : '';
  $('stamp').textContent = `Snapshot ${stamp(data.generated_at)} · ${data.mode === 'demo' ? 'demo' : 'live'} mode · auto-refresh every 30 seconds · short server-side cache`;
  $('summary').innerHTML = proxmoxSummary(p) + k3sSummary(k) + agentSummary(a);
  renderProxmox(p);
  renderK3s(k);
  renderAgent(a);
}

async function refresh() {
  const b = $('refresh');
  b.disabled = true; b.textContent = 'Refreshing…';
  try {
    const r = await fetch('/api/overview', {cache: 'no-store'});
    if (!r.ok) throw Error('HTTP ' + r.status);
    render(await r.json());
  } catch (e) {
    // Never leave a previous snapshot looking current: every source becomes unknown.
    render({sources: {}});
    $('stamp').textContent = 'Dashboard request failed: ' + e.message + ' · all sources unknown until the next successful refresh';
  } finally {
    b.disabled = false; b.textContent = 'Refresh data';
  }
}

$('refresh').addEventListener('click', refresh);
refresh();
setInterval(refresh, 30000);
