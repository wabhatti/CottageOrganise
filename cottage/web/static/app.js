(function () {
  function esc(s) { var d = document.createElement('div'); d.textContent = s; return d.innerHTML; }
  var lb = document.getElementById('lb'), img = document.getElementById('lbimg'), meta = document.getElementById('lbmeta');
  function close() { lb.hidden = true; img.src = ''; }
  document.getElementById('lbx').onclick = close;
  lb.onclick = function (e) { if (e.target === lb) close(); };
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
  document.addEventListener('click', function (e) {
    var t = e.target;
    if (t.classList && t.classList.contains('cp')) {
      var txt = t.getAttribute('data-copy');
      var done = function () { var o = t.textContent; t.textContent = 'copied'; setTimeout(function () { t.textContent = o; }, 1000); };
      if (navigator.clipboard) { navigator.clipboard.writeText(txt).then(done); }
      else { var ta = document.createElement('textarea'); ta.value = txt; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); done(); }
      return;
    }
    if (t.classList && t.classList.contains('th')) {
      var f = t.closest('figure'); if (!f) return;
      var d = f.dataset;
      img.src = d.hash ? '/thumb/' + d.hash + '?size=1024' : t.src.replace('size=256', 'size=1024');
      var rows = [['Role', d.role], ['Location', d.loc], ['Path', d.path], ['Quarantine path', d.qpath], ['Kept copy', d.keeper],
        ['Filed / proposed as', d.dest], ['Size', d.size], ['Captured', d.date], ['Dimensions', d.dims], ['Duration', d.dur], ['Reason', d.reason], ['Hash', d.hash]];
      meta.innerHTML = rows.filter(function (r) { return r[1]; }).map(function (r) { return '<dt>' + esc(r[0]) + '</dt><dd>' + esc(r[1]) + '</dd>'; }).join('');
      lb.hidden = false;
    }
  });
})();

// ---- Phase B controls: adjust buttons, dialogs, confirmations, job log polling
(function () {
  document.addEventListener('click', function (e) {
    var t = e.target;
    if (!t.closest) return;
    var adj = t.closest('button.adj');
    if (adj) {
      var f = document.getElementById('adj');
      if (!f) return;
      var d = adj.dataset;
      if (d.confirm && !window.confirm(d.confirm)) return;
      ['op', 'group_hash', 'location', 'folder', 'file_id', 'override_id'].forEach(function (k) {
        f.elements[k].value = d[k] || '';
      });
      adj.disabled = true;
      f.submit();
      return;
    }
    var op = t.closest('[data-open]');
    if (op && !op.disabled) {
      var dlg = document.getElementById(op.getAttribute('data-open'));
      if (dlg && dlg.showModal) dlg.showModal();
      return;
    }
    if (t.classList.contains('dlg-close')) {
      var dl = t.closest('dialog'); if (dl) dl.close();
      return;
    }
  });
  document.addEventListener('submit', function (e) {
    var b = e.submitter;
    if (b && b.dataset && b.dataset.confirm && !window.confirm(b.dataset.confirm)) { e.preventDefault(); return; }
    if (b) setTimeout(function () { b.disabled = true; }, 0);  // no double submits
  });
  document.addEventListener('input', function (e) {
    var t = e.target;
    if (t.dataset && t.dataset.must !== undefined) {
      var form = t.form, btn = form && form.querySelector('button[type=submit]');
      if (btn) btn.disabled = t.value.trim() !== t.dataset.must;
    }
  });

  var log = document.getElementById('joblog');
  if (!log) return;
  var id = log.dataset.job, off = 0;
  var st = document.getElementById('jobstatus'), sm = document.getElementById('jobsummary');
  var cancel = document.getElementById('jobcancel');
  function poll() {
    fetch('/jobs/' + id + '/log?since=' + off, {cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (d) {
      if (d.text) {
        var atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
        log.textContent += d.text;
        if (log.textContent.length > 400000) log.textContent = log.textContent.slice(-300000);
        if (atEnd) log.scrollTop = log.scrollHeight;
      }
      off = d.offset;
      st.textContent = d.status; st.className = 'st ' + d.status;
      sm.textContent = d.summary || '';
      if (!d.active && cancel) { cancel.remove(); cancel = null; }
      if (d.active || d.text) setTimeout(poll, d.text && d.text.length > 30000 ? 50 : 2000);
    }).catch(function () { setTimeout(poll, 4000); });
  }
  poll();
})();
