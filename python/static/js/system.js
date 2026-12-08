/* System page: resource tiles, 24 h CPU/memory charts, per-stream table, diagnostics report. */
(() => {
  const root = document.getElementById('sysRoot');
  if (!root) return;
  if (window.__sysTimer) clearInterval(window.__sysTimer);

  const SERIES = [ // fixed categorical order (validated palette, light/dark steps)
    { key: 'cpu_streams', label: 'Streams', light: '#257de0', dark: '#338ced' },
    { key: 'cpu_web', label: 'Web app', light: '#f47230', dark: '#e76624' },
    { key: 'cpu_other', label: 'Other', light: '#00b894', dark: '#00a888' },
  ];
  const isDark = () => document.documentElement.getAttribute('data-bs-theme') === 'dark';
  const col = (s) => (isDark() ? s.dark : s.light);
  const esc = (v) => String(v ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const fmtCores = (pct) => (pct == null ? '–' : (pct / 100).toFixed(pct < 1000 ? 2 : 1));
  const fmtMB = (mb) => (mb == null ? '–' : mb >= 1000 ? (mb / 1024).toFixed(1) + ' GB' : Math.round(mb) + ' MB');
  const fmtAge = (s) => (s == null ? '–' : s < 90 ? Math.round(s) + ' s ago' : s < 5400 ? Math.round(s / 60) + ' min ago' : Math.round(s / 3600) + ' h ago');
  const hhmm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  let data = null;
  let sortKey = 'name';
  let sortDir = 1;

  // ------------------------------------------------------------- charts
  function chart(el, rows, opts) {
    const W = el.clientWidth || 600;
    const H = 190;
    const pad = { l: 40, r: 8, t: 10, b: 22 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;
    if (rows.length < 2) {
      el.innerHTML = '<div class="text-body-secondary small py-5 text-center">Collecting the first samples…</div>';
      return;
    }
    const t0 = rows[0].t;
    const t1 = rows[rows.length - 1].t;
    const span = Math.max(1, t1 - t0);
    const tickFmt = span < 900 ? (t) => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : hhmm;
    const x = (t) => pad.l + ((t - t0) / span) * iw;
    const totals = rows.map((r) => opts.series.reduce((a, s) => a + (r[s.key] || 0), 0));
    const dataMax = Math.max(...totals);
    // A capacity line far above the data would flatten it; only draw it when it is in range.
    const ref = opts.ref && opts.ref <= Math.max(dataMax, 0.01) * 3 ? opts.ref : null;
    let ymax = Math.max(dataMax, ref || 0) * 1.1 || 1;
    const step = niceStep(ymax / 4);
    ymax = Math.ceil(ymax / step) * step;
    const y = (v) => pad.t + ih - (v / ymax) * ih;
    let svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" role="img" aria-label="${esc(opts.aria)}">`;
    for (let v = 0; v <= ymax + 1e-9; v += step) {
      svg += `<line class="grid" x1="${pad.l}" x2="${W - pad.r}" y1="${y(v)}" y2="${y(v)}"/>`;
      svg += `<text class="axis" x="${pad.l - 6}" y="${y(v) + 4}" text-anchor="end">${opts.fmtAxis(v)}</text>`;
    }
    const ticks = 4;
    for (let i = 0; i <= ticks; i++) {
      const t = t0 + (span * i) / ticks;
      svg += `<text class="axis" x="${x(t)}" y="${H - 6}" text-anchor="${i === 0 ? 'start' : i === ticks ? 'end' : 'middle'}">${tickFmt(t)}</text>`;
    }
    // Stacked areas (bottom series first), each with a 2px surface gap on its top edge.
    const base = rows.map(() => 0);
    opts.series.forEach((s) => {
      const top = rows.map((r, i) => base[i] + (r[s.key] || 0));
      const up = rows.map((r, i) => `${x(r.t).toFixed(1)},${y(top[i]).toFixed(1)}`);
      const down = rows.map((r, i) => `${x(r.t).toFixed(1)},${y(base[i]).toFixed(1)}`).reverse();
      if (opts.series.length > 1) {
        svg += `<polygon points="${up.concat(down).join(' ')}" fill="${col(s)}" fill-opacity="0.85"/>`;
        svg += `<polyline points="${up.join(' ')}" fill="none" class="gap"/>`;
      } else {
        svg += `<polygon points="${up.concat(down).join(' ')}" fill="${col(s)}" fill-opacity="0.18"/>`;
        svg += `<polyline points="${up.join(' ')}" fill="none" stroke="${col(s)}" stroke-width="2" stroke-linejoin="round"/>`;
      }
      top.forEach((v, i) => { base[i] = v; });
    });
    if (ref) {
      svg += `<line class="ref" x1="${pad.l}" x2="${W - pad.r}" y1="${y(ref)}" y2="${y(ref)}"/>`;
      svg += `<text class="axis ref-label" x="${W - pad.r}" y="${y(ref) - 4}" text-anchor="end">${esc(opts.refLabel)}</text>`;
    }
    svg += `<line class="cross" x1="0" x2="0" y1="${pad.t}" y2="${pad.t + ih}" style="display:none"/>`;
    svg += `<rect class="hit" x="${pad.l}" y="${pad.t}" width="${iw}" height="${ih}" fill="transparent"/></svg>`;
    el.innerHTML = svg + '<div class="chart-tip" style="display:none"></div>';
    const svgEl = el.querySelector('svg');
    const cross = el.querySelector('.cross');
    const tip = el.querySelector('.chart-tip');
    const hit = el.querySelector('.hit');
    hit.addEventListener('pointermove', (ev) => {
      const box = svgEl.getBoundingClientRect();
      const px = ((ev.clientX - box.left) / box.width) * W;
      const t = t0 + ((px - pad.l) / iw) * span;
      let i = 0;
      let best = Infinity;
      rows.forEach((r, j) => { const d = Math.abs(r.t - t); if (d < best) { best = d; i = j; } });
      const r = rows[i];
      cross.setAttribute('x1', x(r.t)); cross.setAttribute('x2', x(r.t)); cross.style.display = '';
      const lines = opts.series.slice().reverse().map((s) => `<div><span class="sw" style="background:${col(s)}"></span>${esc(s.label)} <b>${opts.fmtTip(r[s.key] || 0)}</b></div>`);
      if (opts.series.length > 1) lines.push(`<div class="mt-1">Total <b>${opts.fmtTip(totals[i])}</b></div>`);
      tip.innerHTML = `<div class="fw-semibold mb-1">${hhmm(r.t)}</div>${lines.join('')}`;
      tip.style.display = '';
      const left = (x(r.t) / W) * box.width;
      tip.style.left = Math.min(Math.max(0, left + 12), box.width - tip.offsetWidth) + 'px';
    });
    hit.addEventListener('pointerleave', () => { cross.style.display = 'none'; tip.style.display = 'none'; });
  }

  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw || 1)));
    const n = raw / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * p;
  }

  function spark(values) {
    if (!values || values.length < 2) return '';
    const W = 90; const H = 22;
    const max = Math.max(...values, 1);
    const pts = values.map((v, i) => `${((i / (values.length - 1)) * W).toFixed(1)},${(H - 2 - (v / max) * (H - 4)).toFixed(1)}`);
    return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" aria-hidden="true"><polyline points="${pts.join(' ')}" fill="none" stroke="${col(SERIES[0])}" stroke-width="1.5" stroke-linejoin="round"/></svg>`;
  }

  // -------------------------------------------------------------- render
  function setTile(k, html) {
    const el = root.querySelector(`[data-k="${k}"]`);
    if (el) el.innerHTML = html;
  }

  function render() {
    const s = data.system;
    const cores = s.cores || 1;
    setTile('cpu', s.cpu == null ? '–' : `${fmtCores(s.cpu)} <small>of ${cores} cores</small>`);
    setTile('cpu_sub', s.cpu_avg_24h == null ? 'collecting…' : `24 h avg ${fmtCores(s.cpu_avg_24h)} · peak ${fmtCores(s.cpu_peak_24h)}`);
    setTile('mem', s.mem_mb == null ? '–' : `${fmtMB(s.mem_mb)} <small>of ${fmtMB(s.mem_limit_mb)}</small>`);
    setTile('mem_sub', s.mem_peak_24h == null ? '' : `24 h peak ${fmtMB(s.mem_peak_24h)}`);
    const enabled = data.streams.filter((r) => r.enabled);
    const healthy = enabled.filter((r) => r.ok).length;
    setTile('healthy', `${healthy} <small>of ${enabled.length}</small>`);
    setTile('healthy_sub', enabled.length - healthy ? `<span class="text-warning-emphasis"><i class="bi bi-exclamation-triangle"></i> ${enabled.length - healthy} need attention</span>` : (enabled.length ? 'all recording and relaying' : 'no streams running'));
    const liq = data.services.liquidsoap || {};
    setTile('restarts', String(liq.restarts_24h ?? 0));
    setTile('restarts_sub', liq.last_restart ? `last ${hhmm(liq.last_restart)} · changing a stream restarts it` : 'none');
    const d = data.disk || {};
    setTile('disk', d.free != null ? fmtMB(d.free / 1048576) : '–');
    setTile('disk_sub', d.low ? '<span class="text-danger-emphasis"><i class="bi bi-exclamation-octagon"></i> low: oldest recordings trimmed</span>' : (d.total ? `of ${fmtMB(d.total / 1048576)}` : ''));

    const hist = s.history.map((h) => ({ ...h, cpu_streams: h.cpu_streams / 100, cpu_web: h.cpu_web / 100, cpu_other: Math.max(0, (h.cpu - h.cpu_streams - h.cpu_web) / 100), mem: h.mem / 1024 }));
    const cpuOf = document.getElementById('cpuOf');
    if (cpuOf) cpuOf.textContent = ` of ${cores}`;
    document.getElementById('cpuLegend').innerHTML = SERIES.map((x) => `<span><span class="sw" style="background:${col(x)}"></span>${x.label}</span>`).join('');
    chart(document.getElementById('cpuChart'), hist, {
      series: SERIES, ref: cores, refLabel: `${cores} cores available`, aria: 'CPU use over the last 24 hours, stacked by component',
      fmtAxis: (v) => (v < 10 ? v.toFixed(v % 1 ? 1 : 0) : Math.round(v)), fmtTip: (v) => v.toFixed(2) + ' cores',
    });
    chart(document.getElementById('memChart'), hist, {
      series: [{ key: 'mem', label: 'Memory', light: SERIES[0].light, dark: SERIES[0].dark }],
      ref: s.mem_limit_mb ? s.mem_limit_mb / 1024 : null, refLabel: 'limit', aria: 'Memory use over the last 24 hours',
      fmtAxis: (v) => (v < 10 ? v.toFixed(v % 1 ? 1 : 0) : Math.round(v)), fmtTip: (v) => v.toFixed(2) + ' GB',
    });
    renderStreams();
    document.querySelector('#serviceTable tbody').innerHTML = Object.entries(data.services).map(([n, v]) => `<tr><td>${esc(n)}${n === 'liquidsoap' ? ' <span class="text-body-secondary small">(all streams)</span>' : ''}</td><td class="text-end">${v.cpu ?? '–'}%</td><td class="d-none d-md-table-cell">${spark(v.cpu_spark)}</td><td class="text-end">${v.cpu_1h ?? '–'}%</td><td class="text-end">${fmtMB(v.rss_mb)}</td><td class="text-end">${v.restarts_24h}</td></tr>`).join('');
    document.querySelector('#routeTable tbody').innerHTML = s.web_routes.length
      ? s.web_routes.map((r) => `<tr><td><code>${esc(r.endpoint)}</code></td><td class="text-end">${r.per_min}</td><td class="text-end">${r.avg_ms} ms</td><td class="text-end">${r.max_ms} ms</td><td class="text-end">${r.busy_pct}%</td></tr>`).join('')
      : '<tr><td colspan="5" class="text-body-secondary">Collecting…</td></tr>';
    document.getElementById('sysUpdated').textContent = s.sampled_at ? `Sampled ${hhmm(s.sampled_at)} · EchoRadio ${data.version} · refreshes every 30 s` : '';
  }

  function renderStreams() {
    const rows = data.streams.slice().sort((a, b) => {
      const va = a[sortKey]; const vb = b[sortKey];
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      return (typeof va === 'string' ? va.localeCompare(vb) : va - vb) * sortDir;
    });
    document.querySelectorAll('#streamTable th[data-sort]').forEach((th) => {
      th.classList.toggle('sorted', th.dataset.sort === sortKey);
      th.dataset.dir = th.dataset.sort === sortKey ? (sortDir > 0 ? 'asc' : 'desc') : '';
    });
    document.querySelector('#streamTable tbody').innerHTML = rows.map((r) => {
      const badge = !r.enabled ? '<span class="badge text-bg-secondary">Stopped</span>'
        : r.ok ? '<span class="badge text-bg-success"><i class="bi bi-check-lg"></i> OK</span>'
          : `<span class="badge text-bg-warning" title="${esc(r.problems.concat(r.error ? [r.error] : []).join('; '))}"><i class="bi bi-exclamation-triangle"></i> ${esc(r.problems[0] || 'check')}</span>`;
      const mp3 = !r.mp3_relay ? '<span class="text-body-secondary">off</span>'
        : !r.enabled ? '–'
          : r.relay_connected ? `on${r.listeners_mp3 ? ` · ${r.listeners_mp3} listening` : ''}` : '<span class="text-warning-emphasis">not connected</span>';
      return `<tr>
        <td><a href="/streams/${esc(r.stub)}">${esc(r.name)}</a></td>
        <td>${badge}</td>
        <td class="text-end">${fmtAge(r.last_segment_age)}</td>
        <td>${mp3}</td>
        <td class="d-none d-md-table-cell">${r.recording_mode === 'copy' ? 'copy' : r.recording_mode === 'shared' ? 'shared · ' + esc(r.record_from) : 'AAC'}</td>
      </tr>`;
    }).join('');
  }

  document.querySelectorAll('#streamTable th[data-sort]').forEach((th) => th.addEventListener('click', () => {
    if (sortKey === th.dataset.sort) sortDir = -sortDir; else { sortKey = th.dataset.sort; sortDir = ['name', 'recording_mode'].includes(sortKey) ? 1 : -1; }
    if (data) renderStreams();
  }));

  // -------------------------------------------------------- diagnostics
  function report() {
    const s = data.system;
    const L = [];
    L.push(`EchoRadio ${data.version} diagnostics, ${new Date().toISOString()}`);
    L.push(`Cores ${s.cores} · memory limit ${fmtMB(s.mem_limit_mb)} (host ${fmtMB(s.host_mem_mb)}) · load ${(s.load || []).join(' ')}`);
    L.push(`CPU now ${fmtCores(s.cpu)} cores · 24 h avg ${fmtCores(s.cpu_avg_24h)} · peak ${fmtCores(s.cpu_peak_24h)}`);
    L.push(`Memory now ${fmtMB(s.mem_mb)} · 24 h peak ${fmtMB(s.mem_peak_24h)}`);
    const d = data.disk || {};
    L.push(`Disk free ${d.free != null ? fmtMB(d.free / 1048576) : '?'} of ${d.total != null ? fmtMB(d.total / 1048576) : '?'}${d.low ? ' (LOW)' : ''}`);
    L.push('');
    L.push('Services: name cpu% 1h% rss restarts24h');
    Object.entries(data.services).forEach(([n, v]) => L.push(`  ${n.padEnd(12)} ${String(v.cpu ?? '-').padStart(6)} ${String(v.cpu_1h ?? '-').padStart(6)} ${fmtMB(v.rss_mb).padStart(8)} ${v.restarts_24h}`));
    L.push('');
    L.push(`Streams (${data.streams.length}, all in one liquidsoap process): stub mode on state last-seg mp3 problems`);
    data.streams.forEach((r) => L.push(`  ${r.stub.padEnd(16)} ${(r.recording_mode === 'shared' ? 'shared:' + r.record_from : r.recording_mode).padEnd(12)} ${r.enabled ? 'on ' : 'off'} ${r.process.padEnd(8)} ${fmtAge(r.last_segment_age).padStart(11)} ${!r.mp3_relay ? 'mp3-off' : r.relay_connected ? 'relay' : 'NO-RELAY'} ${r.problems.join('; ')}${r.error ? ' | ' + r.error : ''}`));
    L.push('');
    L.push('Web requests (last 30 s): endpoint per-min avg-ms max-ms busy%');
    s.web_routes.forEach((r) => L.push(`  ${r.endpoint.padEnd(24)} ${String(r.per_min).padStart(6)} ${String(r.avg_ms).padStart(7)} ${String(r.max_ms).padStart(6)} ${r.busy_pct}`));
    L.push('');
    L.push('CPU history (cores, hourly averages, oldest first): ' + hourly(s.history, (h) => h.cpu / 100).join(' '));
    L.push('Memory history (GB, hourly averages): ' + hourly(s.history, (h) => h.mem / 1024).join(' '));
    return L.join('\n');
  }

  function hourly(hist, f) {
    const b = {};
    hist.forEach((h) => { const k = Math.floor(h.t / 3600); (b[k] = b[k] || []).push(f(h)); });
    return Object.keys(b).sort().map((k) => (b[k].reduce((a, v) => a + v, 0) / b[k].length).toFixed(2));
  }

  document.getElementById('copyDiag').addEventListener('click', async (ev) => {
    if (!data) return;
    const btn = ev.currentTarget;
    const text = report();
    try { await navigator.clipboard.writeText(text); } catch (e) {
      const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
    }
    const old = btn.innerHTML;
    btn.innerHTML = '<i class="bi bi-check-lg me-1"></i>Copied';
    setTimeout(() => { btn.innerHTML = old; }, 1800);
  });

  // ---------------------------------------------------------------- load
  async function load() {
    if (!document.body.contains(root)) { clearInterval(window.__sysTimer); return; }
    try {
      const res = await fetch(root.dataset.url, { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(res.status);
      data = await res.json();
      render();
    } catch (e) {
      document.getElementById('sysUpdated').textContent = 'Could not load statistics (' + e.message + ').';
    }
  }
  load();
  window.__sysTimer = setInterval(load, 30000);
  let rt;
  window.addEventListener('resize', () => { clearTimeout(rt); rt = setTimeout(() => data && render(), 150); });
  new MutationObserver(() => data && render()).observe(document.documentElement, { attributes: true, attributeFilter: ['data-bs-theme'] });
})();
