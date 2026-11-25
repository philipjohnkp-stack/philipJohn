"use strict";

window.SageProgress = (() => {
  const active = new WeakMap();

  function dots() {
    const node = document.createElement("span");
    node.className = "running-dots";
    node.setAttribute("aria-hidden", "true");
    for (let index = 0; index < 7; index += 1) {
      const dot = document.createElement("span");
      dot.textContent = ".";
      node.append(dot);
    }
    return node;
  }

  function start(target, message) {
    const label = document.createTextNode(message + " ");
    const indicator = dots();
    active.set(target, indicator);
    target.replaceChildren(label, indicator);
    target.setAttribute("aria-busy", "true");
    return () => {
      if (active.get(target) !== indicator) return;
      active.delete(target);
      label.remove();
      indicator.remove();
      target.setAttribute("aria-busy", "false");
    };
  }

  return { dots, start };
})();
