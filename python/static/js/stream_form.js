/* Add / edit stream form: searchable timezone pickers, live delay preview, URL test, fallback previews. */
(function () {
  'use strict';
  const csrf = document.body.dataset.csrf;
  const srcSel = document.getElementById('source_tz');
  const tgtSel = document.getElementById('target_tz');
  const preview = document.getElementById('delayPreviewText');
  const previewBox = document.getElementById('delayPreview');

  const tsOpts = { create: false, maxOptions: 2000, allowEmptyOption: false, placeholder: 'Search a city…',
    sortField: [{ field: '$order' }], plugins: ['dropdown_input'] };
  new TomSelect(srcSel, tsOpts);
  const tgtTS = new TomSelect(tgtSel, tsOpts);

  // "Los Angeles", or "UTC-8" for a fixed offset (Etc/GMT+8: the Etc zones carry the POSIX sign).
  const city = (z) => {
    const m = /^Etc\/GMT([+-])(\d+)$/.exec(z);
    if (m) return 'UTC' + (m[1] === '+' ? '-' : '+') + m[2];
    return z.split('/').pop().replace(/_/g, ' ');
  };
  const place = (z, offset) => city(z) + (city(z) === offset ? '' : ' (' + offset + ')');

  async function updateDelay() {
    const s = srcSel.value, t = tgtSel.value;
    if (!s || !t) {
      preview.textContent = 'Pick both timezones to see the delay.';
      previewBox.className = 'alert alert-info d-flex gap-3 align-items-center mb-0';
      return;
    }
    try {
      const r = await fetch('/api/delay?source=' + encodeURIComponent(s) + '&target=' + encodeURIComponent(t));
      if (!r.ok) throw new Error('bad response');
      const d = await r.json();
      preview.innerHTML = 'Plays <strong>' + d.delay_text + '</strong> behind the live broadcast. ' +
        'Right now it is ' + d.source_now + ' in ' + place(s, d.source_offset) + ' and ' +
        d.listener_now + ' in ' + place(t, d.target_offset) + '; you would hear what aired at <strong>' +
        d.aired_at + '</strong> ' + city(s) + ' time.' +
        (s === t ? ' <br><span class="small">Same timezone: the stream replays yesterday\'s broadcast.</span>' : '');
      previewBox.className = 'alert alert-success d-flex gap-3 align-items-center mb-0';
    } catch (e) {
      preview.textContent = 'Could not compute the delay.';
    }
  }
  srcSel.addEventListener('change', updateDelay);
  tgtSel.addEventListener('change', updateDelay);
  updateDelay();

  document.getElementById('useMyTz').addEventListener('click', () => {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (tz && tgtTS.options[tz]) { tgtTS.setValue(tz); } else { showToast('Could not detect a matching timezone.', 'warning'); }
  });

  // Test URL
  const testBtn = document.getElementById('testUrl');
  const testOut = document.getElementById('testUrlResult');
  testBtn.addEventListener('click', async () => {
    const url = document.getElementById('stream_url').value.trim();
    if (!url) { testOut.textContent = 'Enter a URL first.'; return; }
    testBtn.disabled = true; testOut.textContent = 'Testing…'; testOut.className = 'form-text';
    try {
      const r = await fetch('/api/test-url', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: JSON.stringify({ url: url })
      });
      const d = await r.json();
      testOut.textContent = d.message || (d.ok ? 'Reachable.' : 'Failed.');
      testOut.className = 'form-text ' + (d.ok ? 'text-success' : 'text-danger');
    } catch (e) {
      testOut.textContent = 'Test failed.'; testOut.className = 'form-text text-danger';
    } finally { testBtn.disabled = false; }
  });

  // Fallback previews
  const player = document.getElementById('previewPlayer');
  document.querySelectorAll('.preview-audio').forEach((btn) => {
    btn.addEventListener('click', () => {
      const src = btn.dataset.src;
      if (!player.paused && player.dataset.src === src) { player.pause(); return; }
      player.src = src; player.dataset.src = src; player.play().catch(() => {});
    });
  });

  // Disk estimate
  const bitrate = document.getElementById('bitrate');
  const est = document.getElementById('diskEstimate');
  function updateEstimate() {
    const k = parseInt(bitrate.value, 10) || 128;
    est.textContent = Math.round(k * 1000 / 8 * 3600 * 1.04 / (1024 * 1024));
  }
  bitrate.addEventListener('change', updateEstimate); updateEstimate();
})();

/* Station directory modal */
(function () {
  'use strict';
  const modalEl = document.getElementById('directoryModal');
  if (!modalEl) return;
  const input = document.getElementById('dirSearch');
  const results = document.getElementById('dirResults');
  const status = document.getElementById('dirStatus');
  let debounce = null, seq = 0;

  const esc = (s) => String(s || '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  async function search(q) {
    const mine = ++seq;
    status.textContent = 'Searching…';
    try {
      const r = await fetch('/api/directory?q=' + encodeURIComponent(q), { cache: 'no-store' });
      if (r.status === 401) { window.location.href = '/login'; return; }
      const d = await r.json();
      if (mine !== seq) return;
      render(d);
    } catch (e) {
      if (mine === seq) status.textContent = 'Search failed.';
    }
  }

  function render(d) {
    results.innerHTML = '';
    if (!d.results.length) {
      status.textContent = d.query ? 'No stations found for “' + d.query + '”.' : 'Type to search.';
    } else {
      status.textContent = d.results.length + ' station' + (d.results.length === 1 ? '' : 's') +
        (d.errors && d.errors['radio-browser'] ? ' (Radio Browser unavailable)' : '');
    }
    for (const st of d.results) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'list-group-item list-group-item-action';
      const meta = [st.country, st.state, st.codec ? (st.codec + (st.bitrate ? ' ' + st.bitrate + 'k' : '')) : ''].filter(Boolean).join(' · ');
      btn.innerHTML = '<div class="d-flex justify-content-between align-items-start gap-2">' +
        '<div class="min-w-0"><div class="fw-semibold text-truncate">' + esc(st.name) + '</div>' +
        '<div class="small text-body-secondary text-truncate">' + esc(meta) + (st.tags ? ' · ' + esc(String(st.tags).split(',').slice(0, 4).join(', ')) : '') + '</div></div>' +
        '<span class="badge ' + (st.source === 'bbc' ? 'text-bg-danger' : 'text-bg-secondary') + ' flex-shrink-0">' + (st.source === 'bbc' ? 'BBC' : 'Radio Browser') + '</span></div>';
      btn.addEventListener('click', () => pick(st));
      results.appendChild(btn);
    }
  }

  function pick(st) {
    const set = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined && v !== null) el.value = v; };
    set('stream_name', st.name);
    set('stream_url', st.url);
    const desc = document.getElementById('stream_description');
    if (desc && !desc.value) desc.value = (st.description || '').slice(0, 200);
    const src = document.getElementById('source_tz');
    if (st.timezone && src && src.tomselect) { src.tomselect.setValue(st.timezone); }
    const art = document.getElementById('artwork_url');
    if (art && st.favicon) { art.value = st.favicon; art.dispatchEvent(new Event('input')); }
    bootstrap.Modal.getOrCreateInstance(modalEl).hide();
    showToast('Filled in “' + st.name + '”' + (st.timezone ? ' (station timezone ' + st.timezone + ')' : ' — pick the station timezone'), 'success');
    document.getElementById('stream_name').focus();
  }

  input.addEventListener('input', () => { clearTimeout(debounce); debounce = setTimeout(() => search(input.value.trim()), 250); });
  document.querySelectorAll('.dir-quick').forEach((b) => b.addEventListener('click', () => { input.value = b.dataset.q; search(b.dataset.q); }));
  modalEl.addEventListener('shown.bs.modal', () => { input.focus(); if (!results.children.length) search(input.value.trim()); });
})();

/* Artwork preview */
(function () {
  const input = document.getElementById('artwork_url'), img = document.getElementById('artworkPreview');
  if (!input || !img) return;
  const sync = () => { const v = input.value.trim(); if (v) { img.src = v; img.classList.remove('d-none'); } else { img.classList.add('d-none'); } };
  input.addEventListener('input', sync);
  img.addEventListener('error', () => img.classList.add('d-none'));
})();

/* Programme guide settings: provider toggling and the weekly schedule editor */
(function () {
  'use strict';
  const provider = document.getElementById('guide_provider');
  if (!provider) return;
  const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const list = document.getElementById('manualShows');
  const hidden = document.getElementById('manual_schedule');
  let shows = [];
  try { shows = JSON.parse(hidden.value || '[]'); } catch (e) { shows = []; }

  const serviceBox = document.querySelector('.guide-service');
  let help = {};
  try { help = JSON.parse(serviceBox.dataset.help || '{}'); } catch (e) { help = {}; }
  function sync() {
    const v = provider.value;
    const h = help[v];
    serviceBox.classList.toggle('d-none', !h);
    if (h) {
      document.getElementById('guide_service_label').textContent = h[0];
      document.getElementById('guide_service').placeholder = h[1];
      document.getElementById('guide_service_help').textContent = 'Leave blank to detect it from the stream URL where possible. ' + h[1];
    }
    document.querySelectorAll('.guide-manual').forEach((el) => el.classList.toggle('d-none', v !== 'manual'));
  }
  function serialize() { hidden.value = JSON.stringify(shows); }
  function render() {
    list.innerHTML = '';
    if (!shows.length) {
      list.innerHTML = '<div class="form-text">No shows yet. Add the ones you care about, e.g. “Breakfast” 06:30–09:30 on weekdays.</div>';
    }
    shows.forEach((show, idx) => {
      const row = document.createElement('div');
      row.className = 'show-row border rounded p-2';
      row.innerHTML =
        '<div class="d-flex flex-wrap gap-2 align-items-center">' +
        '<input type="text" class="form-control form-control-sm show-title" placeholder="Show title" style="flex: 2 1 160px">' +
        '<input type="text" class="form-control form-control-sm show-subtitle" placeholder="Presenter (optional)" style="flex: 2 1 140px">' +
        '<input type="time" class="form-control form-control-sm show-start" style="flex: 0 0 110px">' +
        '<span class="text-body-secondary">to</span>' +
        '<input type="time" class="form-control form-control-sm show-end" style="flex: 0 0 110px">' +
        '<button type="button" class="btn btn-sm btn-outline-danger show-remove" title="Remove"><i class="bi bi-x-lg"></i></button>' +
        '</div><div class="d-flex flex-wrap gap-1 mt-2 show-days"></div>';
      row.querySelector('.show-title').value = show.title || '';
      row.querySelector('.show-subtitle').value = show.subtitle || '';
      row.querySelector('.show-start').value = show.start || '';
      row.querySelector('.show-end').value = show.end || '';
      const daysEl = row.querySelector('.show-days');
      DAYS.forEach((name, d) => {
        const id = 'show' + idx + 'day' + d;
        const on = (show.days || []).includes(d);
        daysEl.insertAdjacentHTML('beforeend',
          '<input type="checkbox" class="btn-check" id="' + id + '" data-day="' + d + '"' + (on ? ' checked' : '') + '>' +
          '<label class="btn btn-sm btn-outline-secondary" for="' + id + '">' + name + '</label>');
      });
      const update = () => {
        show.title = row.querySelector('.show-title').value;
        show.subtitle = row.querySelector('.show-subtitle').value;
        show.start = row.querySelector('.show-start').value;
        show.end = row.querySelector('.show-end').value;
        show.days = Array.from(daysEl.querySelectorAll('input:checked')).map((i) => parseInt(i.dataset.day, 10));
        serialize();
      };
      row.querySelectorAll('input').forEach((i) => i.addEventListener('input', update));
      row.querySelectorAll('input').forEach((i) => i.addEventListener('change', update));
      row.querySelector('.show-remove').addEventListener('click', () => { shows.splice(idx, 1); serialize(); render(); });
      list.appendChild(row);
    });
  }
  document.getElementById('addShow').addEventListener('click', () => {
    shows.push({ title: '', subtitle: '', start: '06:00', end: '09:00', days: [0, 1, 2, 3, 4] });
    serialize(); render();
    const last = list.querySelector('.show-row:last-child .show-title');
    if (last) last.focus();
  });
  provider.addEventListener('change', sync);
  sync(); render();
})();

/* Shared recording: lock the recording's fields to the chosen stream, and suggest sharing when the
   URL is one that another stream already records. */
(function () {
  'use strict';
  const sel = document.getElementById('record_from');
  if (!sel || sel.disabled) return;
  const url = document.getElementById('stream_url');
  const testBtn = document.getElementById('testUrl');
  const src = document.getElementById('source_tz');
  const bitrate = document.getElementById('bitrate');
  const mode = document.getElementById('recording_mode');
  const help = document.getElementById('recordFromHelp');
  const defaultHelp = help.innerHTML;
  const own = { url: url.value, tz: src.value, bitrate: bitrate.value, mode: mode.value };
  const isNew = location.pathname.endsWith('/new');

  function apply() {
    const opt = sel.selectedOptions[0];
    const shared = !!sel.value;
    if (shared) {
      url.value = opt.dataset.url;
      if (src.tomselect) { src.tomselect.setValue(opt.dataset.tz); src.tomselect.disable(); }
      bitrate.value = opt.dataset.bitrate;
      mode.value = opt.dataset.mode;
      bitrate.dispatchEvent(new Event('change'));
      help.innerHTML = 'Plays the recording of “' + opt.dataset.name.replace(/[<>&]/g, '') + '”: station, timezone, quality and programme guide follow that stream, and its description and artwork are used where you leave them blank here. Only the MP3 relay for this timezone runs for this one.';
    } else {
      if (src.tomselect) src.tomselect.enable();
      help.innerHTML = defaultHelp;
    }
    [url, testBtn, bitrate, mode].forEach((el) => { el.disabled = shared; });
  }

  function suggest() {
    if (sel.value || !isNew) return;
    const v = url.value.trim();
    const match = Array.from(sel.options).find((o) => o.dataset.url && o.dataset.url === v);
    if (match) {
      sel.value = match.value;
      apply();
      if (window.showToast) showToast('“' + match.dataset.name + '” already records this station, so this stream will share its recording. Choose “Record this station” to record it again.', 'info');
    }
  }

  sel.addEventListener('change', () => {
    if (!sel.value) { url.value = own.url; bitrate.value = own.bitrate; mode.value = own.mode; if (src.tomselect && own.tz) src.tomselect.setValue(own.tz); }
    apply();
  });
  url.addEventListener('change', suggest);
  url.addEventListener('input', suggest);
  // The station browser sets the URL directly; check after it closes.
  const modal = document.getElementById('directoryModal');
  if (modal) modal.addEventListener('hidden.bs.modal', suggest);
  apply();
})();
