// 在首屏渲染前恢复主题、强调色与排列密度，避免暗色模式下先闪一下亮色、列表先按默认密度排一遍。
// 必须同步加载，不能加 defer。
// 主题偏好有三种：light、dark、system（跟随系统，也是没存过时的默认值）。
// <html data-theme-pref> 记偏好，<html data-theme> 记实际生效的明暗。
// 排列密度：compact（紧凑）/ comfortable（适中，默认）/ spacious（宽敞），写到 <html data-density>。
(function () {
  var DENSITY_KEY = "note-cue-density";
  var DENSITY_VALUES = ["compact", "comfortable", "spacious"];
  var DEFAULT_DENSITY = "comfortable";
  // 强调色白名单，与设置页的色板一致；非法值回落默认色，设置页也就能标出选中项
  var ACCENT_VALUES = ["neutral", "blue", "violet", "cyan", "green", "amber", "orange", "rose"];
  var DEFAULT_ACCENT = "blue";
  var root = document.documentElement;
  var preference = null;
  var accent = null;
  var density = null;
  try {
    preference = window.localStorage.getItem("note-cue-theme");
    accent = window.localStorage.getItem("note-cue-accent");
    density = window.localStorage.getItem(DENSITY_KEY);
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
  root.setAttribute("data-accent", ACCENT_VALUES.indexOf(accent) >= 0 ? accent : DEFAULT_ACCENT);
  root.setAttribute("data-density", DENSITY_VALUES.indexOf(density) >= 0 ? density : DEFAULT_DENSITY);
})();
