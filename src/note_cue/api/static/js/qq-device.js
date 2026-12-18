// QQ 接入页：账号密码登录进行中（登录中、等滑块、等新设备确认）时定时查询阶段，LLBot 自行推进后刷新页面。
// 没有 JS 时页面照常可用，只是需要手动刷新。
(function () {
  "use strict";

  var STATUS_URL = "/qq/password-login/status";
  var MILLIS_PER_SECOND = 1000;

  function initPasswordPolling() {
    var panel = document.querySelector("[data-password-poll]");
    if (!panel || !window.fetch) {
      return;
    }
    var phase = panel.getAttribute("data-phase");
    var intervalMillis = Number(panel.getAttribute("data-poll-seconds")) * MILLIS_PER_SECOND;
    if (!(intervalMillis > 0)) {
      return;
    }
    function scheduleNext() {
      window.setTimeout(poll, intervalMillis);
    }
    function poll() {
      window
        .fetch(STATUS_URL, { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (response) {
          return response.ok ? response.json() : null;
        })
        .then(function (data) {
          if (data && data.phase && data.phase !== phase) {
            window.location.reload();
            return;
          }
          scheduleNext();
        })
        .catch(scheduleNext);
    }
    scheduleNext();
  }

  initPasswordPolling();
})();
