// Triage page: selection (click, shift-click range, page / filter), 'not junk', and the viewer.
(function () {
  var bar = document.getElementById('selbar'), grid = document.getElementById('trigrid');
  if (!bar || !grid) return;
  var csrf = bar.dataset.csrf, last = null;
  function figs() { return Array.prototype.slice.call(grid.querySelectorAll('figure.t')); }
  function post(url, params) {
    var body = Object.keys(params).map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]); }).join('&');
    if (params._raw) body = params._raw;
    return fetch(url, {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded', 'X-CSRF-Token': csrf},
      body: body, credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) return r.text().then(function (t) { throw new Error(r.status + ' ' + t); });
      return r.json();
    }).then(function (d) {
      document.getElementById('seln').textContent = d.n.toLocaleString();
      document.getElementById('selgb').textContent = d.gb.toFixed(2);
      return d;
    }).catch(function (e) { alert('Could not save the selection: ' + e.message); throw e; });
  }
  function setOn(list, on) { list.forEach(function (f) { f.classList.toggle('on', on); }); }
  function ids(list) { return list.map(function (f) { return f.dataset.id; }).join(','); }

  grid.addEventListener('click', function (e) {
    var t = e.target, f = t.closest('figure.t');
    if (!f) return;
    if (t.classList.contains('tv')) {
      var lb = document.getElementById('lb'), img = document.getElementById('lbimg'), meta = document.getElementById('lbmeta');
      img.src = f.dataset.thumb + '?size=1024';
      var d = document.createElement('div'); d.textContent = f.dataset.path;
      meta.innerHTML = '<dt>Path</dt><dd>' + d.innerHTML + '</dd>';
      lb.hidden = false;
      return;
    }
    if (t.classList.contains('tk')) {
      post('/triage/keep', t.dataset.undo ? {ids: f.dataset.id, undo: '1'} : {ids: f.dataset.id}).then(function () { f.remove(); });
      return;
    }
    if (t.tagName === 'BUTTON' || t.tagName === 'A') return;
    var all = figs(), i = all.indexOf(f);
    if (e.shiftKey && last !== null && all[last]) {
      var lo = Math.min(last, i), hi = Math.max(last, i), want = !f.classList.contains('on');
      var range = all.slice(lo, hi + 1);
      post('/triage/select', {op: want ? 'add' : 'remove', ids: ids(range)}).then(function () { setOn(range, want); });
      document.getSelection && document.getSelection().removeAllRanges();
    } else {
      var now = !f.classList.contains('on');
      post('/triage/select', {op: now ? 'add' : 'remove', ids: f.dataset.id}).then(function () { setOn([f], now); });
    }
    last = i;
  });

  bar.addEventListener('click', function (e) {
    var b = e.target.closest('button[data-sel]');
    if (!b) return;
    var op = b.dataset.sel, all = figs();
    if (op === 'page') post('/triage/select', {op: 'add', ids: ids(all)}).then(function () { setOn(all, true); });
    else if (op === 'unpage') post('/triage/select', {op: 'remove', ids: ids(all)}).then(function () { setOn(all, false); });
    else if (op === 'clear') {
      if (!window.confirm('Clear the whole selection (all pages and tabs)?')) return;
      post('/triage/select', {op: 'clear'}).then(function () { setOn(all, false); });
    } else if (op === 'filter') {
      if (!window.confirm('Select all ' + Number(bar.dataset.n).toLocaleString() + ' files matching this tab and filter?')) return;
      var raw = (bar.dataset.filter ? bar.dataset.filter + '&' : '') + 'op=add_filter&expect=' + encodeURIComponent(bar.dataset.n);
      post('/triage/select', {_raw: raw}).then(function () { setOn(all, true); });
    } else if (op === 'keep') {
      var on = all.filter(function (f) { return f.classList.contains('on'); });
      if (!on.length) { alert('Select pictures on this page first.'); return; }
      if (!window.confirm('Mark ' + on.length + ' selected pictures on this page as not junk?')) return;
      post('/triage/keep', {ids: ids(on)}).then(function () { on.forEach(function (f) { f.remove(); }); });
    }
  });
})();
