/**
 * Embed mode for the SAFE UI (loaded by index.html after step4.js).
 *
 * Activated by  ?embed=1&parent_origin=<origin of the embedding page>.
 * - hides the page header
 * - adds a "Use this file in CKAN" button to Step 4 that posts the anonymized CSV to the parent window
 * Security: the page may only be framed by origins listed in SAFE_FRAME_ANCESTORS (CSP, set in api.py),
 * so the parent is trusted; the message is still addressed to an explicit origin, never "*".
 * Also fixes the API base URL when the service is served below a sub-path (e.g. /anonymize/).
 */
(function () {
  'use strict';

  // /anonymize/ui/index.html  ->  base "https://host/anonymize";  /ui/index.html -> "https://host"
  if (!window.API_BASE_URL) {
    window.API_BASE_URL = window.location.origin + window.location.pathname.replace(/\/ui\/[^\/]*$/, '');
  }

  var params = new URLSearchParams(window.location.search);
  var parentOrigin = params.get('parent_origin');
  if (params.get('embed') !== '1' || !parentOrigin || window.parent === window) { return; }

  document.documentElement.classList.add('embed');
  var style = document.createElement('style');
  style.textContent = '.embed .header{display:none}';
  document.head.appendChild(style);

  // --- session token (embed mode) --------------------------------------------------------
  // Every API call carries X-SAFE-Session. The token is requested once (parallel first calls
  // wait for it) and lives only in memory, so it works when SAFE is hosted on another domain
  // where third-party cookies are blocked. A 401 means the session expired -> a new one is created.
  var base = window.API_BASE_URL;
  var rawFetch = window.fetch.bind(window);
  var sid = null;
  var pending = null;

  function ensureSession() {
    if (!pending) {
      pending = rawFetch(base + '/api/session/new', { method: 'POST' })
        .then(function (r) { if (!r.ok) { throw new Error('session HTTP ' + r.status); } return r.json(); })
        .then(function (j) { sid = j.session_id; })
        .catch(function (e) { pending = null; throw e; });
    }
    return pending;
  }

  // --- PII scan summary -------------------------------------------------------------------
  // /api/scan returns every finding WITH the matched value and row number. We keep only what is safe to hand
  // over as metadata: counts and the PII types per column. Values never leave this page.
  var scans = [];
  function rememberScan(requestBody, response) {
    try {
      var req = JSON.parse(requestBody);
      response.json().then(function (data) {
        var types = {};
        (data.details || []).forEach(function (d) {
          var col = String(d.column);
          types[col] = types[col] || {};
          types[col][String(d.pii_type)] = true;
        });
        var byColumn = {};
        Object.keys(types).forEach(function (c) { byColumn[c] = Object.keys(types[c]).sort(); });
        var sum = data.summary || {};
        scans.push({
          headers: (req.headers || []).map(String),
          summary: { findings: sum.total || 0, columns_affected: sum.columns || 0, high_confidence: sum.highConfidence || 0, pii_types_by_column: byColumn }
        });
      }).catch(function () {});
    } catch (e) { /* not JSON: ignore */ }
  }
  function scanFor(columns) {   // latest scan of a table with exactly these columns (names compared trimmed)
    var want = columns.map(function (c) { return String(c).trim(); }).filter(Boolean).sort().join('\u0001');
    for (var i = scans.length - 1; i >= 0; i--) {
      var have = scans[i].headers.map(function (c) { return c.trim(); }).filter(Boolean).sort().join('\u0001');
      if (have === want) { return scans[i].summary; }
    }
    return null;
  }

  window.fetch = function (input, init) {
    if (typeof input !== 'string' || input.indexOf(base + '/api/') !== 0 || input === base + '/api/session/new') {
      return rawFetch(input, init);
    }
    return ensureSession().then(function () {
      var opts = Object.assign({}, init || {});
      var headers = new Headers(opts.headers || {});
      headers.set('X-SAFE-Session', sid);
      opts.headers = headers;
      return rawFetch(input, opts).then(function (res) {
        if (res.status === 401) {
          pending = null;
          sid = null;
          if (typeof window.showToast === 'function') { window.showToast('Session expired - please upload your file again.', 'error'); }
        }
        if (res.ok && input === base + '/api/scan' && typeof opts.body === 'string') { rememberScan(opts.body, res.clone()); }
        return res;
      });
    });
  };

  var actions = document.querySelector('#step4-actions > div');
  var downloadBtn = document.getElementById('btn-step4-download');
  if (!actions || !downloadBtn) { return; }

  var btn = document.createElement('button');
  btn.type = 'button';
  btn.id = 'btn-step4-send';
  btn.className = 'btn btn-primary';
  btn.textContent = 'Use this file in CKAN';
  actions.insertBefore(btn, downloadBtn);
  downloadBtn.className = 'btn btn-secondary';

  function toast(msg, type) { if (typeof window.showToast === 'function') { window.showToast(msg, type); } }

  btn.addEventListener('click', function () {
    var sel = document.getElementById('step4-table-select');
    var table = sel ? sel.value : '';
    if (!table) { toast('Please select a synthetic result first.', 'error'); return; }

    btn.disabled = true;
    fetch(window.API_BASE_URL + '/api/synthetic/' + encodeURIComponent(table), { credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok) { throw new Error('HTTP ' + res.status); }
        return res.text();
      })
      .then(function (csv) {   // metadata about the run; missing report must not block the hand-over
        return fetch(window.API_BASE_URL + '/api/report/' + encodeURIComponent(table))
          .then(function (r) { return r.ok ? r.json() : null; })
          .catch(function () { return null; })
          .then(function (report) { return { csv: csv, report: report }; });
      })
      .then(function (result) {
        var report = result.report && result.report.schema ? result.report : null;
        if (report) { report.pii_scan = scanFor(report.columns || []); }
        var buffer = new TextEncoder().encode(result.csv).buffer;
        window.parent.postMessage({
          type: 'safe:anonymized',
          filename: table + '_anonymized.csv',
          mimeType: 'text/csv',
          buffer: buffer,
          table: table,
          report: report
        }, parentOrigin, [buffer]);
        // the parent now owns the file: remove raw + synthetic data from the server
        return fetch(window.API_BASE_URL + '/api/session/clear', { method: 'POST', credentials: 'same-origin', keepalive: true });
      })
      .catch(function (err) { toast('Could not hand the file over: ' + (err.message || err), 'error'); })
      .finally(function () { btn.disabled = false; });
  });
})();
