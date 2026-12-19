// 日历页的增强（没有 JS 时 <details> 照样能点开卡片）：
// 同时只展开一张卡片；点卡片以外的地方或按 Esc 关闭；进入页面时把网格滚到当前时间附近。
(() => {
  "use strict";

  const POP_SELECTOR = "details.cal-pop";
  const SCROLL_ID = "cal-scroll";
  const NOW_ID = "cal-now";
  const ESCAPE_KEY = "Escape";
  const NOW_POSITION_RATIO = 1 / 3;

  const openPops = () => Array.from(document.querySelectorAll(`${POP_SELECTOR}[open]`));

  const closeAll = (except) => {
    openPops()
      .filter((pop) => pop !== except)
      .forEach((pop) => {
        pop.open = false;
      });
  };

  const handleToggle = (event) => {
    const target = event.target;
    if (target instanceof HTMLDetailsElement && target.matches(POP_SELECTOR) && target.open) {
      closeAll(target);
    }
  };

  const handleClick = (event) => {
    const isInsidePop = event.target instanceof Element && event.target.closest(POP_SELECTOR) !== null;
    if (!isInsidePop) {
      closeAll(null);
    }
  };

  const handleKeydown = (event) => {
    if (event.key !== ESCAPE_KEY) {
      return;
    }
    const pops = openPops();
    if (pops.length === 0) {
      return;
    }
    closeAll(null);
    pops[0].querySelector("summary")?.focus();
  };

  const scrollToNow = () => {
    const scroller = document.getElementById(SCROLL_ID);
    const marker = document.getElementById(NOW_ID);
    if (!scroller || !marker) {
      return;
    }
    const offset = marker.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += offset - scroller.clientHeight * NOW_POSITION_RATIO;
  };

  document.addEventListener("toggle", handleToggle, true);
  document.addEventListener("click", handleClick);
  document.addEventListener("keydown", handleKeydown);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", scrollToNow);
  } else {
    scrollToNow();
  }
})();
