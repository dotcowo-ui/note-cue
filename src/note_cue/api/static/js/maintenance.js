// 维护页的增强：重新整理进行中时定时刷新页面看进度。没有 JS 时手动刷新即可，功能不受影响。
(() => {
  "use strict";

  const SELECTOR = "[data-refresh-seconds]";
  const MILLIS_PER_SECOND = 1000;

  const panel = document.querySelector(SELECTOR);
  if (!panel) {
    return;
  }
  const seconds = Number.parseInt(panel.dataset.refreshSeconds ?? "", 10);
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return;
  }
  window.setTimeout(() => {
    window.location.reload();
  }, seconds * MILLIS_PER_SECOND);
})();
