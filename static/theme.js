"use strict";

(() => {
  const key = "sage-pilot-theme-mode";
  const root = document.documentElement;
  let storageError = false;
  let mode = "auto";
  const validMode = value => ["auto", "light", "dark"].includes(value) ? value : "auto";
  try {
    mode = validMode(localStorage.getItem(key));
  } catch (error) {
    storageError = true;
    console.warn("Theme preference could not be loaded:", error.name);
  }
  // Representative coordinates for Canadian time zones; elsewhere a mid-latitude estimate is used.
  const PLACES = {
    "America/Toronto": [43.7, -79.4], "America/Montreal": [45.5, -73.6], "America/Nipigon": [49.0, -88.3],
    "America/Halifax": [44.6, -63.6], "America/Moncton": [46.1, -64.8], "America/Glace_Bay": [46.2, -60.0],
    "America/St_Johns": [47.6, -52.7], "America/Winnipeg": [49.9, -97.1], "America/Regina": [50.4, -104.6],
    "America/Edmonton": [53.5, -113.5], "America/Vancouver": [49.3, -123.1], "America/Whitehorse": [60.7, -135.1],
    "America/Yellowknife": [62.5, -114.4], "America/Iqaluit": [63.7, -68.5],
  };
  const rad = degrees => degrees * Math.PI / 180;

  // Sunrise and sunset as minutes after local midnight, using the device's time zone and its daylight
  // saving rules (the clock shifts by an hour in spring and fall; the sun does not). No location permission.
  function sunTimes(date) {
    let zone = "";
    try { zone = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (error) { zone = ""; }
    const year = date.getFullYear();
    const standard = Math.max(new Date(year, 0, 1).getTimezoneOffset(), new Date(year, 6, 1).getTimezoneOffset());
    const [latitude, longitude] = PLACES[zone] || [45, -standard / 4];
    const day = Math.round((new Date(year, date.getMonth(), date.getDate()) - new Date(year, 0, 0)) / 86400000);
    const declination = rad(-23.44) * Math.cos(rad(360 / 365 * (day + 10)));
    const b = rad(360 / 365 * (day - 81));
    const equation = 9.87 * Math.sin(2 * b) - 7.53 * Math.cos(b) - 1.5 * Math.sin(b);
    const noon = 720 - 4 * longitude - equation - date.getTimezoneOffset();
    const cosine = (Math.sin(rad(-0.833)) - Math.sin(rad(latitude)) * Math.sin(declination)) /
      (Math.cos(rad(latitude)) * Math.cos(declination));
    if (cosine >= 1) return { rise: 1440, set: 1440 };   // polar night
    if (cosine <= -1) return { rise: 0, set: 1440 };      // midnight sun
    const half = 4 * Math.acos(cosine) * 180 / Math.PI;
    return { rise: noon - half, set: noon + half };
  }
  function isDaytime(date) {
    const { rise, set } = sunTimes(date);
    const minutes = date.getHours() * 60 + date.getMinutes() + date.getSeconds() / 60;
    return minutes >= rise && minutes < set;
  }
  function clock(minutes) {
    const time = new Date();
    time.setHours(0, Math.round(minutes), 0, 0);
    return time.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  function nextChange(now) {
    const today = sunTimes(now);
    const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const minutes = (now - midnight) / 60000;
    if (minutes < today.rise) return new Date(midnight.getTime() + today.rise * 60000);
    if (minutes < today.set) return new Date(midnight.getTime() + today.set * 60000);
    const tomorrow = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
    return new Date(tomorrow.getTime() + sunTimes(tomorrow).rise * 60000);
  }
  globalThis.SageTheme = { sunTimes, isDaytime };
  function applyTheme() {
    root.dataset.theme = mode === "auto" ? (isDaytime(new Date()) ? "light" : "dark") : mode;
  }
  applyTheme();

  document.addEventListener("DOMContentLoaded", () => {
    const selector = document.getElementById("theme-mode");
    const notice = document.getElementById("theme-status");
    let timer;
    function update() {
      applyTheme();
      selector.value = mode;
      selector.title = mode === "auto"
        ? (() => { const sun = sunTimes(new Date());
            return `Auto: ${root.dataset.theme} mode. Light from sunrise (${clock(sun.rise)}) to sunset (${clock(sun.set)}) today, following your time zone and daylight saving time.`; })()
        : `${mode === "light" ? "Light" : "Dark"} mode. Choose Auto for day/night switching.`;
      notice.textContent = storageError ? "Theme works for this page, but your browser could not save the preference." : "";
      clearTimeout(timer);
      if (mode === "auto") {
        const now = new Date();
        timer = setTimeout(update, Math.min(60000, Math.max(1, nextChange(now) - now)));
      }
    }
    update();
    selector.addEventListener("change", () => {
      mode = validMode(selector.value);
      try {
        localStorage.setItem(key, mode);
        storageError = false;
      } catch (error) {
        storageError = true;
        console.warn("Theme preference could not be saved:", error.name);
      }
      update();
    });
    window.addEventListener("storage", event => {
      if (event.key === key || event.key === null) {
        mode = validMode(event.newValue);
        update();
      }
    });
    document.addEventListener("visibilitychange", update);
    window.addEventListener("focus", update);
    window.addEventListener("pageshow", update);
    window.addEventListener("pagehide", () => clearTimeout(timer));
  });
})();
