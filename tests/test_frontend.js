"use strict";
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

class Node {
  constructor(text = "") {
    this.text = text;
    this.children = [];
    this.attributes = {};
    this.options = [];
    this.value = "";
    this.disabled = false;
  }
  append(...nodes) {
    for (const node of nodes) {
      node.parent = this;
      this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    this.children.forEach(node => { node.parent = null; });
    this.children = [];
    this.text = "";
    this.append(...nodes);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(node => node !== this);
    this.parent = null;
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  set textContent(value) { this.replaceChildren(); this.text = value; }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(""); }
}

function fixture() {
  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, new Node());
    return nodes.get(id);
  };
  get("hands-free").checked = true;
  const context = vm.createContext({
    document: {
      querySelector: () => ({ content: "test-csrf" }),
      querySelectorAll: () => [...nodes.values()],
      getElementById: get,
      createElement: () => new Node(),
      createTextNode: text => new Node(text),
      addEventListener() {},
    },
    FormData, URL, setInterval, clearInterval,
  });
  context.window = context;
  for (const file of ["progress.js", "story.js"]) {
    vm.runInContext(readFileSync(resolve(__dirname, "../static", file), "utf8"), context, { filename: file });
  }
  const data = {
    id: "fixture", cleaned: false, ai_available: true, automation_review: [],
    fields: { measures: ["Sales"], dimensions: ["Region"] },
    settings: { measure: "Sales", dimension: "Region", second_measure: null },
  };
  context.fixtureData = data;
  vm.runInContext("current = fixtureData", context);
  const requests = [];
  context.api = async (path, options) => {
    requests.push({ path, options });
    return path.endsWith("/clean") ? { ...data, cleaned: true } : data;
  };
  for (const name of ["renderDomain", "renderQuality", "renderVolume", "fillSelect", "setUrl", "showStep"]) {
    context[name] = () => {};
  }
  context.loadFiles = async () => {};
  return { context, get, data, requests, busy: () => vm.runInContext("busy", context) };
}

const file = () => new File(["Region,Sales\nEast,10\nWest,20"], "sales.csv", { type: "text/csv" });
const tick = () => new Promise(resolve => setImmediate(resolve));

test("seven dots stay active until stopped; old operations cannot clear new progress or errors", () => {
  const { context, get } = fixture();
  const target = get("workflow-status");
  const stopFirst = context.SageProgress.start(target, "First");
  assert.equal(target.children[1].children.length, 7);
  assert.equal(target.children[1].textContent, ".......");
  assert.equal(target.attributes["aria-busy"], "true");
  const stopSecond = context.SageProgress.start(target, "Second");
  stopFirst();
  assert.match(target.textContent, /Second/);
  target.textContent = "Visible failure";
  stopSecond();
  assert.equal(target.textContent, "Visible failure");
  assert.equal(target.attributes["aria-busy"], "false");
});

test("hands-free upload cleans with AI and waits for analysis before stopping the dots", async () => {
  const { context, get, requests, busy } = fixture();
  let finish;
  context.startStory = async progress => {
    progress("Building charts");
    await new Promise(resolve => { finish = resolve; });
  };
  const operation = context.upload(file());
  await tick();
  assert.deepEqual(requests.map(request => request.path), ["/api/story/upload", "/api/story/fixture/clean"]);
  assert.equal(requests[1].options.json.mode, "ai");
  assert.equal(busy(), true);
  assert.equal(get("workflow-status").children[1].children.length, 7);
  await context.upload(file());
  assert.equal(requests.length, 2, "A second upload must not race the active analysis");
  finish();
  await operation;
  assert.equal(busy(), false);
  assert.equal(get("workflow-status").textContent, "");
});

test("ambiguous data pauses; confirming choices continues the automatic analysis", async () => {
  const { context, data, requests, get } = fixture();
  data.automation_review = ["Choose a measure"];
  let stories = 0;
  context.startStory = async () => { stories += 1; };
  await context.upload(file());
  assert.equal(requests.length, 1);
  assert.match(get("workflow-status").textContent, /paused/);
  assert.equal(stories, 0);
  await context.saveDomain();
  assert.equal(requests[1].path, "/api/story/fixture/settings");
  assert.equal(requests[2].path, "/api/story/fixture/clean");
  assert.equal(stories, 1);
});

test("guided mode preserves the review step instead of automatically cleaning", async () => {
  const { context, get, requests } = fixture();
  get("hands-free").checked = false;
  await context.upload(file());
  assert.deepEqual(requests.map(request => request.path), ["/api/story/upload"]);
});

test("unconfigured AI uses explicit local rules", async () => {
  const { context, data, requests } = fixture();
  data.ai_available = false;
  context.startStory = async () => {};
  await context.upload(file());
  assert.equal(requests[1].options.json.mode, "rules");
});

test("cleaning failures remain visible and do not silently fall back or build a story", async () => {
  const { context, data, get, busy } = fixture();
  const requests = [];
  context.api = async path => {
    requests.push(path);
    if (path.endsWith("/clean")) throw new Error("AI is unavailable; retry or select local rules.");
    return data;
  };
  context.startStory = async () => { assert.fail("Cannot analyse a failed clean"); };
  await context.upload(file());
  assert.match(get("workflow-status").textContent, /AI is unavailable/);
  assert.equal(busy(), false);
  assert.equal(requests.length, 2);
  assert.equal(get("workflow-status").attributes["aria-busy"], "false");
});

test("slow uploads keep polling the background job until the file is ready, then continue", async () => {
  const { context, data, get, busy } = fixture();
  const paths = [];
  let polls = 0;
  context.api = async path => {
    paths.push(path);
    if (path === "/api/story/upload") return { job: "a".repeat(32), status: "processing" };
    if (path.startsWith("/api/story/jobs/")) {
      polls += 1;
      return polls < 3 ? { job: "a".repeat(32), status: "processing" } : data;
    }
    return path.endsWith("/clean") ? { ...data, cleaned: true } : data;
  };
  context.startStory = async () => {};
  await context.upload(file());
  assert.deepEqual(paths, [
    "/api/story/upload",
    `/api/story/jobs/${"a".repeat(32)}`, `/api/story/jobs/${"a".repeat(32)}`, `/api/story/jobs/${"a".repeat(32)}`,
    "/api/story/fixture/clean",
  ]);
  assert.equal(busy(), false);
  assert.equal(get("workflow-status").textContent, "");
});

test("a background processing failure is shown and stops polling", async () => {
  const { context, get, busy } = fixture();
  context.api = async path => {
    if (path === "/api/story/upload") return { job: "b".repeat(32), status: "processing" };
    throw new Error("The file is too large to analyse.");
  };
  await context.upload(file());
  assert.match(get("workflow-status").textContent, /too large/);
  assert.equal(busy(), false);
});

test("a failed chart request does not stop progress while the preview is still running", async () => {
  const { context, get, busy } = fixture();
  let finish;
  context.loadPreview = async () => new Promise(resolve => { finish = resolve; });
  context.loadView = async () => { throw new Error("Chart failed"); };
  const operation = context.run(context.startStory);
  await tick();
  assert.equal(busy(), true);
  assert.equal(get("workflow-status").attributes["aria-busy"], "true");
  finish();
  await operation;
  assert.equal(busy(), false);
  assert.equal(get("workflow-status").textContent, "Chart failed");
});

test("auto dark mode follows sunrise and sunset, including the fall clock change", () => {
  const original = process.env.TZ;
  const load = zone => {
    process.env.TZ = zone;
    const context = vm.createContext({
      document: { documentElement: { dataset: {} }, addEventListener() {} },
      localStorage: { getItem: () => null }, console, Intl, Date, Math, globalThis: {},
    });
    context.globalThis = context;
    vm.runInContext(readFileSync(resolve(__dirname, "../static/theme.js"), "utf8"), context);
    return context.SageTheme;
  };
  try {
    const toronto = load("America/Toronto");
    const clock = minutes => `${Math.floor(minutes / 60)}:${String(Math.round(minutes % 60)).padStart(2, "0")}`;
    const nov = toronto.sunTimes(new Date(2026, 10, 15, 12));
    assert.ok(nov.set > 16 * 60 + 40 && nov.set < 17 * 60 + 10, `November sunset ${clock(nov.set)}`);
    assert.ok(nov.rise > 6 * 60 + 40 && nov.rise < 7 * 60 + 20, `November sunrise ${clock(nov.rise)}`);
    const july = toronto.sunTimes(new Date(2026, 6, 1, 12));
    assert.ok(july.set > 20 * 60 + 45 && july.set < 21 * 60 + 15, `July sunset ${clock(july.set)}`);
    // Clocks go back on 1 Nov 2026: the same sun now sets about an hour earlier on the clock.
    const before = toronto.sunTimes(new Date(2026, 9, 31, 12)).set;
    const after = toronto.sunTimes(new Date(2026, 10, 2, 12)).set;
    assert.ok(before - after > 55, `sunset moved ${before - after} minutes`);
    assert.equal(toronto.isDaytime(new Date(2026, 10, 15, 15, 0)), true);
    assert.equal(toronto.isDaytime(new Date(2026, 10, 15, 17, 30)), false);   // the old 7 PM rule said light
    assert.equal(toronto.isDaytime(new Date(2026, 10, 15, 6, 0)), false);
    // Compared in UTC so the check holds whatever clock offset the installed time-zone data gives BC after 2026.
    const vancouver = load("America/Vancouver").sunTimes(new Date(2026, 10, 15, 12));
    const utc = vancouver.set + new Date(2026, 10, 15, 12).getTimezoneOffset();
    assert.ok(utc > 24 * 60 + 10 && utc < 24 * 60 + 50, `Vancouver sunset ${clock(utc)} UTC`);
  } finally {
    if (original === undefined) delete process.env.TZ; else process.env.TZ = original;
  }
});
