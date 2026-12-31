/* صفحات السحب (الطباعة): على الشاشة الضيقة تُصغَّر الورقة كلها لتظهر كاملة دون إزاحة أفقية.
   الطباعة نفسها لا تتأثر (يُزال التصغير قبل السحب). */
(function () {
  "use strict";
  function blocks() { return Array.prototype.slice.call(document.body.children).filter(function (e) {
    return e.tagName !== "SCRIPT" && e.tagName !== "STYLE"; }); }
  function reset() { blocks().forEach(function (e) { e.style.zoom = ""; }); }
  function fit() {
    reset();
    var avail = document.body.clientWidth;
    var cs = getComputedStyle(document.body);
    avail -= (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
    blocks().forEach(function (e) {
      var w = Math.max(e.scrollWidth, e.getBoundingClientRect().width);
      if (w > avail + 1) e.style.zoom = String(Math.max(0.3, avail / w));
    });
  }
  var t;
  function later() { clearTimeout(t); t = setTimeout(fit, 120); }
  window.addEventListener("resize", later);
  window.addEventListener("load", fit);
  window.addEventListener("beforeprint", reset);
  window.addEventListener("afterprint", fit);
  if (window.matchMedia) {
    var mq = window.matchMedia("print");
    if (mq.addEventListener) mq.addEventListener("change", function (m) { if (m.matches) reset(); else fit(); });
  }
  if (document.readyState !== "loading") fit(); else document.addEventListener("DOMContentLoaded", fit);
})();
