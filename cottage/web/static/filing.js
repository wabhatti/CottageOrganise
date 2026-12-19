// Filing page: tick pictures (click the tick box; shift-click ticks a range), tick all / none, count.
(function () {
  var grid = document.getElementById('filgrid'), form = document.getElementById('filform');
  if (!grid || !form) return;
  var last = null, out = document.getElementById('filn');
  function boxes() { return Array.prototype.slice.call(grid.querySelectorAll('input[type=checkbox][name=ids]')); }
  function count() { out.textContent = boxes().filter(function (b) { return b.checked; }).length; }
  grid.addEventListener('click', function (e) {
    var b = e.target;
    if (!(b.tagName === 'INPUT' && b.name === 'ids')) return;
    var all = boxes(), i = all.indexOf(b);
    if (e.shiftKey && last !== null && all[last]) {
      var lo = Math.min(last, i), hi = Math.max(last, i);
      for (var k = lo; k <= hi; k++) all[k].checked = b.checked;
    }
    last = i;
    count();
  });
  form.addEventListener('click', function (e) {
    var t = e.target.closest ? e.target.closest('button[data-fsel]') : null;
    if (!t) return;
    var on = t.dataset.fsel === 'all';
    boxes().forEach(function (b) { b.checked = on; });
    count();
  });
  form.addEventListener('submit', function (e) {
    var op = e.submitter && e.submitter.value;
    if (!boxes().some(function (b) { return b.checked; })) { alert('Tick pictures first.'); e.preventDefault(); return; }
    if ((op === 'set_year') && !form.elements.year.value) { alert('Enter a year first.'); e.preventDefault(); }
  });
  count();
})();
