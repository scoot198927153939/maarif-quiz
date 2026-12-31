/* ملاءمة الجداول لعرض الشاشة حتى لا يحتاج أي جدول إلى إزاحة أفقية.
   لكل جدول: إن كان أعرض من مكانه يُصغَّر (fit-compact)، وإن بقي أعرض يُعرض كل سطر
   في بطاقة، وفي كل خانة اسم عمودها (fit-stack). الطباعة لا تتأثر (القواعد للشاشة فقط).
   لاستثناء جدول: أضف له الصنف no-fit. */
(function () {
  "use strict";

  function headerRows(table) {
    if (table.tHead && table.tHead.rows.length) return Array.prototype.slice.call(table.tHead.rows);
    var rows = [];
    var all = table.rows;
    for (var i = 0; i < all.length; i++) {
      var cells = all[i].cells;
      var onlyTh = cells.length > 0;
      for (var j = 0; j < cells.length; j++) if (cells[j].tagName !== "TH") { onlyTh = false; break; }
      if (!onlyTh) break;
      rows.push(all[i]);
    }
    return rows;
  }

  function cellText(c) {
    return (c.innerText || c.textContent || "").replace(/\s+/g, " ").trim();
  }

  // اسم كل عمود (مع مراعاة colspan و rowspan في سطور العناوين)
  function columnLabels(heads) {
    var grid = [];
    heads.forEach(function (row, r) {
      grid[r] = grid[r] || [];
      var col = 0;
      Array.prototype.forEach.call(row.cells, function (c) {
        while (grid[r][col] !== undefined) col++;
        var cs = c.colSpan || 1, rs = c.rowSpan || 1, t = cellText(c);
        for (var dr = 0; dr < rs; dr++) {
          grid[r + dr] = grid[r + dr] || [];
          for (var dc = 0; dc < cs; dc++) grid[r + dr][col + dc] = t;
        }
        col += cs;
      });
    });
    var labels = [], width = 0;
    grid.forEach(function (g) { width = Math.max(width, g.length); });
    for (var c = 0; c < width; c++) {
      var parts = [];
      grid.forEach(function (g) { var t = g[c]; if (t && parts.indexOf(t) < 0) parts.push(t); });
      labels.push(parts.join(" · "));
    }
    return labels;
  }

  function label(table) {
    if (table.dataset.fitLabelled) return;
    table.dataset.fitLabelled = "1";
    var heads = headerRows(table);
    heads.forEach(function (r) { r.classList.add("fit-head"); });
    var labels = columnLabels(heads);
    Array.prototype.forEach.call(table.rows, function (row) {
      if (heads.indexOf(row) >= 0) return;
      var col = 0;
      Array.prototype.forEach.call(row.cells, function (c) {
        var cs = c.colSpan || 1;
        if (!c.hasAttribute("data-label")) {
          var l = cs === 1 ? (labels[col] || "") : "";
          c.setAttribute("data-label", l);
        }
        col += cs;
      });
    });
  }

  function overflows(table) {
    var parent = table.parentElement;
    if (!parent) return false;
    var docW = document.documentElement.clientWidth;
    var rect = table.getBoundingClientRect();
    if (rect.width === 0) return false; // جدول مخفي (تبويب غير ظاهر)
    return table.scrollWidth > parent.clientWidth + 1 || rect.right > docW + 1 || rect.left < -1;
  }

  function fit(table) {
    if (table.classList.contains("no-fit") || table.closest(".no-fit")) return;
    table.classList.remove("fit-compact", "fit-stack");
    if (!overflows(table)) return;
    table.classList.add("fit-compact");
    if (!overflows(table)) return;
    label(table);
    table.classList.toggle("fit-ltr", getComputedStyle(table).direction === "ltr");
    table.classList.add("fit-stack");
  }

  function fitAll() {
    var tables = document.querySelectorAll("main table");
    for (var i = 0; i < tables.length; i++) fit(tables[i]);
  }

  var pending = false;
  function schedule() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(function () { pending = false; fitAll(); });
  }

  // يُعاد الحساب عند تغيّر العرض، أو ظهور تبويب مخفي، أو تحميل الخط
  var lastW = 0;
  function watch() {
    fitAll();
    lastW = document.documentElement.clientWidth;
    if (window.ResizeObserver) {
      var ro = new ResizeObserver(function () {
        var w = document.documentElement.clientWidth;
        if (w !== lastW) { lastW = w; schedule(); }
      });
      ro.observe(document.documentElement);
      // جدول يصبح ظاهراً (تبويب) يتغير عرض أبيه من 0
      var seen = new WeakMap();
      var po = new ResizeObserver(function (entries) {
        entries.forEach(function (e) {
          var w = Math.round(e.contentRect.width), old = seen.get(e.target);
          seen.set(e.target, w);
          if (old !== undefined && old !== w && (old === 0 || w === 0)) schedule();
        });
      });
      document.querySelectorAll("main table").forEach(function (t) { if (t.parentElement) po.observe(t.parentElement); });
    } else {
      window.addEventListener("resize", schedule);
    }
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(schedule);
    window.addEventListener("load", schedule);
  }

  window.fitTables = fitAll;
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", watch);
  else watch();
})();
