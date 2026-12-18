// 在首屏渲染前恢复主题与强调色，避免暗色模式下先闪一下亮色。必须同步加载，不能加 defer。
// 主题偏好有三种：light、dark、system（跟随系统，也是没存过时的默认值）。
// <html data-theme-pref> 记偏好，<html data-theme> 记实际生效的明暗。
(function () {
  var root = document.documentElement;
  var preference = null;
  var accent = null;
  try {
    preference = window.localStorage.getItem("note-cue-theme");
    accent = window.localStorage.getItem("note-cue-accent");
  } catch (error) {
    // 浏览器禁用了本地存储：按系统偏好显示，不记忆选择
    preference = null;
  }
  if (preference !== "dark" && preference !== "light") {
    preference = "system";
  }
  var isSystemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  var theme = preference === "system" ? (isSystemDark ? "dark" : "light") : preference;
  root.setAttribute("data-theme-pref", preference);
  root.setAttribute("data-theme", theme);
  if (accent && /^[a-z]+$/.test(accent)) {
    root.setAttribute("data-accent", accent);
  }
})();
