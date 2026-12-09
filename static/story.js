"use strict";
const csrf = document.querySelector('meta[name="csrf-token"]').content;
const SVG = "http://www.w3.org/2000/svg";
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const COLORS = { ac: "#404040", py: "#a6a6a6", good: "#8cb400", bad: "#e8251d" };
const $ = id => document.getElementById(id);
let current = null;
let previewOffset = 0;
let countdown = null;
let busy = false;
let positiveGood = true;
const tone = value => ((value >= 0) === positiveGood ? COLORS.good : COLORS.bad);

async function api(path, options = {}) {
  const init = { headers: { "X-CSRF-Token": csrf }, ...options };
  if (options.json !== undefined) {
    init.method = "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.json);
  }
  const response = await fetch(path, init);
  if (!response.headers.get("content-type")?.includes("application/json")) {
    throw new Error("The server did not return data. Reload the page and sign in again if prompted.");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Something went wrong. Please try again.");
  return data;
}

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function svg(tag, attrs = {}, text) {
  const node = document.createElementNS(SVG, tag);
  Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
  if (text !== undefined) node.textContent = text;
  return node;
}

function compact(value) {
  if (value === null || value === undefined || Number.isNaN(value)) return "–";
  const size = Math.abs(value);
  for (const [limit, suffix] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
    if (size >= limit) return `${(value / limit).toFixed(1)}${suffix}`;
  }
  return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(1);
}

function signed(value, digits = 1) {
  if (value === null || value === undefined) return "–";
  return `${value >= 0 ? "+" : ""}${value.toFixed(digits)}`;
}

function bytes(size) {
  if (!size) return "0 KB";
  return size >= 1048576 ? `${(size / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(size / 1024))} KB`;
}

function setBusy(value) {
  busy = value;
  document.querySelectorAll(".story-shell button, .story-shell select, .story-shell input").forEach(control => {
    control.disabled = value;
  });
  if (!value) {
    $("clean-ai").disabled = !current?.ai_available;
    $("domain-next").disabled = !current?.fields.measures.length;
    $("view-year").disabled = !$("view-year").options.length;
    $("view-month").disabled = !$("view-year").options.length;
  }
}

async function run(action) {
  if (busy) return;
  stopCountdown();
  setBusy(true);
  let stop = () => {};
  const progress = text => {
    stop();
    stop = SageProgress.start($("workflow-status"), text);
  };
  $("workflow-status").textContent = "";
  try {
    await action(progress);
  } catch (error) {
    $("workflow-status").textContent = error.message;
  } finally {
    stop();
    setBusy(false);
  }
}

function showStep(step) {
  ["upload", "domain", "quality", "volume"].forEach(name => { $(`step-${name}`).hidden = name !== step; });
  $("story-view").hidden = step !== "story";
  $("stepper").hidden = step === "story";
  const order = ["upload", "domain", "quality", "volume"];
  document.querySelectorAll("#stepper li").forEach(item => {
    const index = order.indexOf(item.dataset.step);
    const at = order.indexOf(step === "story" ? "volume" : step);
    item.className = index < at ? "done" : index === at ? "active" : "";
    if (item.dataset.step === "quality" && current && current.issues.length && !current.cleaned && index <= at) item.className += " warn";
  });
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setUrl(id) {
  const url = new URL(window.location.href);
  if (id) url.searchParams.set("id", id); else url.searchParams.delete("id");
  history.replaceState(null, "", url);
}

// ------------------------------------------------------------------ upload

async function loadFiles() {
  const list = $("story-files");
  const { files } = await api("/api/story/files");
  list.replaceChildren();
  if (!files.length) { list.append(el("li", "No files yet.", "muted")); return; }
  files.forEach(file => {
    const item = el("li");
    const open = el("button", file.filename, "link-button");
    open.type = "button";
    open.disabled = busy;
    open.addEventListener("click", () => openStory(file.id));
    const info = el("span", `${(file.rows || 0).toLocaleString()} rows · ${file.cleaned ? "cleaned" : "not cleaned"}`, "muted small");
    const remove = el("button", "Delete", "quiet small-button");
    remove.type = "button";
    remove.disabled = busy;
    remove.setAttribute("aria-label", `Delete ${file.filename}`);
    remove.addEventListener("click", async () => {
      if (busy) return;
      if (!confirm(`Delete ${file.filename}? This cannot be undone.`)) return;
      await run(async progress => {
        progress("Deleting the selected file");
        await api(`/api/story/${file.id}/delete`, { json: {} });
        if (current && current.id === file.id) { current = null; setUrl(null); showStep("upload"); }
        await loadFiles();
      });
    });
    item.append(open, info, remove);
    list.append(item);
  });
}

async function upload(file) {
  if (!file || busy) return;
  const status = $("upload-status");
  if (!/\.(csv|xlsx|xls)$/i.test(file.name)) { status.textContent = "Please choose a .csv, .xlsx, or .xls file."; return; }
  if (file.size > 50 * 1024 * 1024) { status.textContent = "Files can be at most 50 MB."; return; }
  const form = new FormData();
  form.append("file", file);
  await run(async progress => {
    status.textContent = "";
    progress(`Sage is reading ${file.name}`);
    let result = window.SageUpload?.shouldSend(file)
      ? await SageUpload.send(file, csrf, percent => progress(`Uploading ${file.name}: ${percent}%`), "story")
      : await api("/api/story/upload", { method: "POST", body: form });
    if (result.job) {
      const job = result.job;
      let stage = "";
      do {
        if ((result.stage || "Reading file") !== stage) {
          stage = result.stage || "Reading file";
          progress(`${file.name}: ${stage}`);
        }
        for (let attempt = 0; ; attempt += 1) {
          try { result = await api(`/api/story/jobs/${job}`); break; }
          catch (error) {
            // A dropped connection does not stop the server; keep asking for up to about 10 minutes.
            if (!/did not return data|Failed to fetch|NetworkError|Load failed/i.test(error.message) || attempt >= 60) throw error;
            await new Promise(resolve => setTimeout(resolve, Math.min(15000, 3000 + attempt * 1000)));
          }
        }
      } while (result.job);
    }
    current = result;
    setUrl(current.id);
    await continueUpload(progress);
    await loadFiles();
  });
  $("story-file").value = "";
}

async function offerActiveDataset() {
  // Zero re-upload: offer the dataset chat is already using instead of asking for the file again.
  const box = $("active-dataset");
  if (!box) return;
  let workspace;
  try { workspace = await api("/api/workspace"); } catch (error) { return; }
  const info = workspace.workbook;
  if (!info || !/^(upload|parquet|combined|excel):/.test(workspace.source || "")) { box.hidden = true; return; }
  $("active-dataset-name").textContent = `${info.filename} · ${info.sheet}`;
  $("active-dataset-meta").textContent = [
    info.rows !== null && info.rows !== undefined ? `${Number(info.rows).toLocaleString()} rows` : "",
    info.columns ? `${info.columns} columns` : "", "Status: Ready",
  ].filter(Boolean).join(" · ");
  box.hidden = false;
  $("active-dataset-open").onclick = () => run(async progress => {
    progress("Sage is preparing your active dataset");
    let result = await api("/api/datasets/story", { json: { source: workspace.source } });
    let stage = "";
    while (result.job) {
      if ((result.stage || "Reading file") !== stage) {
        stage = result.stage || "Reading file";
        progress(`Active dataset: ${stage}`);
      }
      result = await api(`/api/story/jobs/${result.job}`);
    }
    current = result;
    setUrl(current.id);
    box.hidden = true;
    await continueUpload(progress);
    await loadFiles();
  });
}

async function openStory(id) {
  await run(async progress => {
    progress("Sage is opening your file");
    current = await api(`/api/story/${id}`);
    setUrl(id);
    if (current.cleaned) { await startStory(progress); } else { await continueUpload(progress); }
    await loadFiles();
  });
}

async function continueUpload(progress) {
  renderDomain();
  showStep("domain");
  if ($("hands-free").checked && !current.automation_review.length) {
    await cleanData(current.ai_available ? "ai" : "rules", progress);
  } else if ($("hands-free").checked) {
    $("workflow-status").textContent = "Sage paused for the choices below. Confirm them once to continue automatically.";
  }
}

async function resetToUpload() {
  await run(async progress => {
    current = null;
    setUrl(null);
    $("upload-status").textContent = "";
    showStep("upload");
    progress("Loading your files");
    await loadFiles();
  });
}

// ------------------------------------------------------------------ domain

function fillSelect(select, values, selected, { blank, labels } = {}) {
  select.replaceChildren();
  if (blank) select.append(new Option(blank, ""));
  values.forEach(value => select.append(new Option(labels ? labels[value] : value, value)));
  select.value = selected || "";
}

function renderDomain() {
  const label = current.domains[current.domain];
  const hits = current.domain_hits.length ? ` (matched: ${current.domain_hits.slice(0, 5).join(", ")})` : "";
  const sheet = current.sheet ? ` from sheet “${current.sheet}”` : "";
  $("domain-text").textContent = `Sage read ${current.rows.toLocaleString()} rows and ${current.columns} columns${sheet}. This looks like ${label} data${hits}. Change anything that isn't right.`;
  $("settings-review").replaceChildren(...current.automation_review.map(reason => el("li", reason)));
  fillSelect($("set-domain"), Object.keys(current.domains), current.settings.domain, { labels: current.domains });
  fillSelect($("set-date"), current.fields.date_columns, current.settings.date_column, { blank: "No date column" });
  fillSelect($("set-measure"), current.fields.measures, current.settings.measure, { blank: "None" });
  fillSelect($("set-dimension"), current.fields.dimensions, current.settings.dimension, { blank: "None" });
  fillSelect($("set-second"), current.fields.measures, current.settings.second_measure, { blank: "None" });
}

async function saveDomain() {
  await run(async progress => {
    progress("Sage is checking your choices");
    current = await api(`/api/story/${current.id}/settings`, { json: {
      domain: $("set-domain").value, date_column: $("set-date").value, measure: $("set-measure").value,
      dimension: $("set-dimension").value, second_measure: $("set-second").value,
    } });
    if ($("hands-free").checked) {
      await cleanData(current.ai_available ? "ai" : "rules", progress);
    } else {
      renderQuality();
      showStep("quality");
      startCountdown();
    }
  });
}

// ------------------------------------------------------------------ quality

function renderQuality() {
  const issues = current.issues;
  const total = issues.length;
  $("quality-heading").textContent = total ? "Your data story is almost ready." : "Your data looks clean.";
  $("quality-text").textContent = total
    ? "A few data formatting adjustments are needed before we continue. Sage can apply these automatically, or you can upload a new file."
    : "No formatting problems were found. Sage will prepare the file for your story.";
  $("issue-details").hidden = !total;
  $("issue-summary").textContent = `${total} issue${total === 1 ? "" : "s"} found - See what will change`;
  const list = $("issue-list");
  list.replaceChildren();
  issues.forEach(issue => {
    const block = el("div", undefined, "issue");
    const head = el("p");
    head.append(el("strong", issue.title), document.createTextNode(issue.column ? ` in “${issue.column}”` : ""), el("span", ` · ${issue.count.toLocaleString()} affected`, "muted"));
    block.append(head, el("p", issue.change, "muted small"));
    if (issue.examples.length) {
      const table = el("table", undefined, "change-table");
      issue.examples.forEach(([before, after]) => {
        const row = el("tr");
        row.append(el("td", before, "before"), el("td", "→", "arrow"), el("td", after, "after"));
        table.append(row);
      });
      block.append(table);
    }
    list.append(block);
  });
  const warnings = $("warning-list");
  warnings.replaceChildren();
  current.warnings.forEach(warning => warnings.append(el("li", warning.text)));
  $("clean-ai").disabled = busy || !current.ai_available;
  $("ai-note").textContent = current.ai_available
    ? "Clean with AI sends only the distinct category labels (for example department names) to your Azure OpenAI service, never whole rows. Values like emails and names are excluded."
    : "Clean with AI needs Azure OpenAI settings on the server. Auto-clean still fixes formatting.";
  $("clean-status").textContent = "";
}

function startCountdown() {
  stopCountdown();
  const mode = current.ai_available ? "ai" : "rules";
  $("auto-clean-mode").textContent = current.ai_available ? "with Azure OpenAI" : "with local rules";
  let seconds = 3;
  $("auto-clean").hidden = false;
  $("auto-clean-seconds").textContent = seconds;
  countdown = setInterval(() => {
    seconds -= 1;
    $("auto-clean-seconds").textContent = seconds;
    if (seconds <= 0) { stopCountdown(); clean(mode); }
  }, 1000);
}

function stopCountdown() {
  if (countdown) clearInterval(countdown);
  countdown = null;
  $("auto-clean").hidden = true;
}

async function clean(mode) {
  await run(progress => cleanData(mode, progress));
}

async function cleanData(mode, progress) {
  renderQuality();
  showStep("quality");
  progress(mode === "ai" ? "Sage is cleaning a copy with Azure OpenAI" : "Sage is cleaning a copy with local rules");
  current = await api(`/api/story/${current.id}/clean`, { json: { mode } });
  renderVolume();
  showStep("volume");
  if ($("hands-free").checked) await startStory(progress);
}

// ------------------------------------------------------------------ volume

function renderVolume() {
  const log = $("clean-log");
  log.replaceChildren(el("li", current.ai_cleaned ? "Cleaned with AI:" : "Cleaned automatically:", "clean-log-title"));
  (current.clean_log.length ? current.clean_log : ["No changes were needed"]).forEach(line => log.append(el("li", line)));
  const checks = $("volume-checks");
  checks.replaceChildren();
  current.volume.checks.forEach(check => {
    const item = el("li", check.text, check.ok && !check.warn ? "ok" : "warn");
    checks.append(item);
  });
  checks.append(el("li", `${current.volume.columns} columns · ${current.volume.rows.toLocaleString()} rows after cleaning`, "ok"));
}

// ------------------------------------------------------------------ story

async function startStory(progress) {
  showStep("story");
  progress("Sage is preparing your preview, charts, and summary");
  previewOffset = 0;
  $("preview-table").replaceChildren();
  $("charts").replaceChildren();
  $("summary").replaceChildren();
  $("recommendations").replaceChildren();
  $("thought-list").replaceChildren();
  $("story-title").textContent = "";
  $("view-year").replaceChildren();
  $("view-month").replaceChildren();
  $("download-csv").href = `/api/story/${current.id}/download?format=csv`;
  $("download-xlsx").href = `/api/story/${current.id}/download?format=xlsx`;
  fillSelect($("view-measure"), current.fields.measures, current.settings.measure);
  fillSelect($("view-dimension"), current.fields.dimensions, current.settings.dimension, { blank: "None" });
  fillSelect($("view-second"), current.fields.measures, current.settings.second_measure, { blank: "None" });
  const results = await Promise.allSettled([loadPreview(false), loadView({})]);
  const failed = results.find(result => result.status === "rejected");
  if (failed) throw failed.reason;
}

async function loadPreview(append) {
  const data = await api(`/api/story/${current.id}/preview?offset=${previewOffset}`);
  const table = $("preview-table");
  $("preview-name").textContent = data.filename;
  if (!append) {
    table.replaceChildren();
    const head = el("thead");
    const row = el("tr");
    row.append(el("th", "#"));
    data.columns.forEach(column => {
      const cell = el("th", column);
      if (data.derived.includes(column)) {
        cell.append(el("span", " ⓘ", "derived-mark"));
        cell.title = "Added by Sage from the date column";
      }
      row.append(cell);
    });
    head.append(row);
    table.append(head, el("tbody"));
  }
  const body = table.querySelector("tbody");
  data.rows.forEach((values, index) => {
    const row = el("tr");
    row.append(el("td", String(data.offset + index + 1), "row-number"));
    values.forEach((value, column) => {
      const kind = data.types[data.columns[column]];
      row.append(el("td", value, kind === "number" ? "number" : undefined));
    });
    body.append(row);
  });
  previewOffset = data.offset + data.rows.length;
  $("preview-meta").textContent = `${bytes(data.bytes)} | ${data.columns.length} columns | ${data.total.toLocaleString()} rows`;
  $("more-rows").hidden = previewOffset >= data.total;
}

async function loadView(extra) {
  const options = {
    measure: $("view-measure").value, dimension: $("view-dimension").value,
    second_measure: $("view-second").value,
    period: document.querySelector('input[name="period"]:checked').value, ...extra,
  };
  if ($("view-year").value) options.year = Number($("view-year").value);
  if ($("view-month").value) options.month = Number($("view-month").value);
  const story = await api(`/api/story/${current.id}/view`, { json: options });
  renderStory(story);
}

function renderStory(story) {
  positiveGood = story.positive_is_good !== false;
  $("story-title").textContent = story.title;
  const years = story.years || [];
  fillSelect($("view-year"), years.map(String), story.year ? String(story.year) : "");
  $("view-year").disabled = busy || !years.length;
  fillSelect($("view-month"), MONTHS.map((_, index) => String(index + 1)), story.month ? String(story.month) : "", {
    labels: Object.fromEntries(MONTHS.map((name, index) => [String(index + 1), name])),
  });
  $("view-month").disabled = busy || !years.length;
  const charts = $("charts");
  charts.replaceChildren();
  story.charts.forEach(chart => {
    const card = el("article", undefined, "chart-card");
    card.append(el("h2", chart.title), el("p", chart.subtitle, "muted small"));
    if (chart.type === "trend") card.append(trendChart(chart));
    if (chart.type === "line") card.append(lineChart(chart));
    if (chart.type === "bars") card.append(barChart(chart));
    charts.append(card);
  });
  if (!story.charts.length) charts.append(el("p", "Choose a group-by column or add a date column to see charts.", "muted"));
  const thought = $("thought-list");
  thought.replaceChildren(...story.thought_process.map(step => el("li", step)));
  $("summary").replaceChildren(el("p", story.summary.join(" ")));
  $("recommendations").replaceChildren(...story.recommendations.map(tip => el("li", tip)));
}

function trendChart(chart) {
  const points = chart.points;
  const width = 560, height = 300, left = 46, right = 12;
  const pinTop = 26, pinBase = 96, pinRange = 56, colTop = 140, colBottom = 262;
  const step = (width - left - right) / Math.max(points.length, 1);
  const maxValue = Math.max(1, ...points.flatMap(point => [point.ac || 0, point.py || 0]));
  const maxPct = Math.max(1, ...points.map(point => Math.abs(point.delta_pct || 0)));
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart-svg", role: "img", "aria-label": chart.title });
  root.append(svg("text", { x: 0, y: pinBase + 4, class: "axis-label" }, "ΔPY%"));
  root.append(svg("line", { x1: left, x2: width - right, y1: pinBase, y2: pinBase, class: "baseline" }));
  root.append(svg("text", { x: 0, y: colBottom - 4, class: "axis-label" }, "AC"));
  root.append(svg("line", { x1: left, x2: width - right, y1: colBottom, y2: colBottom, class: "baseline" }));
  points.forEach((point, index) => {
    const center = left + step * index + step / 2;
    const barWidth = Math.min(34, step * 0.5);
    if (point.delta_pct !== null && point.delta_pct !== undefined) {
      const y = pinBase - (point.delta_pct / maxPct) * pinRange;
      const color = tone(point.delta_pct);
      root.append(svg("line", { x1: center, x2: center, y1: pinBase, y2: y, stroke: color, "stroke-width": 3 }));
      root.append(svg("circle", { cx: center, cy: y, r: 5, fill: color }));
      root.append(svg("text", { x: center, y: point.delta_pct >= 0 ? y - 9 : y + 17, class: "value-label", "text-anchor": "middle" }, `${signed(point.delta_pct)}%`));
    }
    if (point.py) {
      const h = (point.py / maxValue) * (colBottom - colTop);
      root.append(svg("rect", { x: center - barWidth / 2 - 5, y: colBottom - h, width: barWidth, height: h, fill: "none", stroke: COLORS.py, "stroke-width": 1.5 }));
    }
    if (point.ac) {
      const h = (point.ac / maxValue) * (colBottom - colTop);
      root.append(svg("rect", { x: center - barWidth / 2, y: colBottom - h, width: barWidth, height: h, fill: COLORS.ac }));
      root.append(svg("text", { x: center, y: colBottom - h - 5, class: "value-label", "text-anchor": "middle" }, compact(point.ac)));
    }
    root.append(svg("text", { x: center, y: colBottom + 18, class: "axis-label", "text-anchor": "middle" }, point.label));
  });
  return root;
}

function lineChart(chart) {
  const points = chart.points;
  const width = 560, height = 240, left = 34, right = 16, top = 26, bottom = 206;
  const values = points.flatMap(point => [point.ac, point.py]).filter(value => value !== null && value !== undefined);
  const max = Math.max(...values, 1), min = Math.min(...values, 0);
  const x = index => left + (index * (width - left - right)) / Math.max(points.length - 1, 1);
  const y = value => bottom - ((value - min) / Math.max(max - min, 1e-9)) * (bottom - top);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart-svg", role: "img", "aria-label": chart.title });
  [["py", COLORS.py], ["ac", COLORS.ac]].forEach(([key, color]) => {
    const coords = points.map((point, index) => (point[key] === null || point[key] === undefined ? null : `${x(index)},${y(point[key])}`)).filter(Boolean);
    if (coords.length > 1) root.append(svg("polyline", { points: coords.join(" "), fill: "none", stroke: color, "stroke-width": key === "ac" ? 3 : 2 }));
  });
  points.forEach((point, index) => {
    if (point.ac === null || point.ac === undefined) return;
    root.append(svg("circle", { cx: x(index), cy: y(point.ac), r: 4, fill: COLORS.ac }));
    root.append(svg("text", { x: x(index), y: y(point.ac) - 9, class: "value-label", "text-anchor": "middle" }, compact(point.ac)));
    root.append(svg("text", { x: x(index), y: bottom + 22, class: "axis-label", "text-anchor": "middle" }, point.label));
  });
  root.append(svg("text", { x: 0, y: bottom, class: "axis-label" }, "AC"));
  return root;
}

function barChart(chart) {
  const rows = chart.rows;
  const rowHeight = 28, top = 26, labelWidth = 150, barStart = 156, barWidth = 170;
  const deltaX = barStart + barWidth + 70, pctX = deltaX + 70, secondX = pctX + 64;
  const width = chart.second_label ? secondX + 40 : pctX + 50;
  const height = top + rows.length * rowHeight + 8;
  const max = Math.max(1, ...rows.map(row => Math.max(row.ac || 0, row.py || 0)));
  const maxPct = Math.max(1, ...rows.map(row => Math.min(Math.abs(row.delta_pct || 0), 300)));
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart-svg bars-svg", role: "img", "aria-label": chart.title });
  [["AC ↓", barStart], ["ΔPY", deltaX - 40], ["ΔPY%", pctX - 18]].forEach(([text, x]) => root.append(svg("text", { x, y: 14, class: "axis-label" }, text)));
  if (chart.second_label) root.append(svg("text", { x: secondX, y: 14, class: "axis-label" }, chart.second_label));
  root.append(svg("line", { x1: barStart, x2: barStart, y1: top - 4, y2: height - 4, class: "baseline" }));
  rows.forEach((row, index) => {
    const y = top + index * rowHeight;
    const mid = y + rowHeight / 2;
    root.append(svg("text", { x: labelWidth, y: mid + 4, class: "row-label", "text-anchor": "end" }, row.label.length > 22 ? row.label.slice(0, 21) + "…" : row.label));
    const acWidth = ((row.ac || 0) / max) * barWidth;
    root.append(svg("rect", { x: barStart, y: y + 5, width: Math.max(acWidth, 0), height: rowHeight - 10, fill: COLORS.ac }));
    if (row.delta !== null && row.delta !== undefined && row.py !== null) {
      const pyWidth = ((row.py || 0) / max) * barWidth;
      const from = Math.min(acWidth, pyWidth), size = Math.abs(acWidth - pyWidth);
      root.append(svg("rect", { x: barStart + from, y: y + 5, width: size, height: rowHeight - 10, fill: tone(row.delta) }));
      root.append(svg("text", { x: deltaX, y: mid + 4, class: "value-label", "text-anchor": "end" }, `${row.delta >= 0 ? "+" : ""}${compact(row.delta)}`));
    }
    if (row.delta_pct !== null && row.delta_pct !== undefined) {
      const radius = 2 + (Math.min(Math.abs(row.delta_pct), 300) / maxPct) * 8;
      root.append(svg("text", { x: pctX, y: mid + 4, class: "value-label", "text-anchor": "end" }, signed(row.delta_pct)));
      root.append(svg("circle", { cx: pctX + 16, cy: mid, r: radius, fill: tone(row.delta_pct) }));
    }
    if (chart.second_label) root.append(svg("text", { x: secondX + 30, y: mid + 4, class: "value-label", "text-anchor": "end" }, compact(row.second)));
    if (row.label === "Others") root.append(svg("line", { x1: 0, x2: width, y1: y, y2: y, class: "separator" }));
  });
  return root;
}

// ------------------------------------------------------------------ wiring

document.addEventListener("DOMContentLoaded", () => {
  $("story-file").addEventListener("change", event => upload(event.target.files[0]));
  const zone = $("dropzone");
  ["dragenter", "dragover"].forEach(name => zone.addEventListener(name, event => { event.preventDefault(); zone.classList.add("dragging"); }));
  ["dragleave", "drop"].forEach(name => zone.addEventListener(name, () => zone.classList.remove("dragging")));
  zone.addEventListener("drop", event => { event.preventDefault(); upload(event.dataTransfer.files[0]); });
  $("domain-next").addEventListener("click", saveDomain);
  $("upload-different-1").addEventListener("click", resetToUpload);
  $("upload-different-2").addEventListener("click", resetToUpload);
  $("auto-clean-stop").addEventListener("click", stopCountdown);
  $("clean-rules").addEventListener("click", () => clean("rules"));
  $("clean-ai").addEventListener("click", () => clean("ai"));
  $("volume-back").addEventListener("click", () => { renderQuality(); stopCountdown(); showStep("quality"); });
  $("build-story").addEventListener("click", () => run(startStory));
  $("review-settings").addEventListener("click", () => { if (!busy) { renderDomain(); showStep("domain"); } });
  $("review-cleaning").addEventListener("click", () => { if (!busy) { renderVolume(); showStep("volume"); } });
  $("more-rows").addEventListener("click", () => run(async progress => {
    progress("Sage is loading more rows");
    await loadPreview(true);
  }));
  const refresh = () => run(async progress => {
    progress("Sage is updating your charts and summary");
    await loadView({});
  });
  ["view-measure", "view-dimension", "view-second", "view-year", "view-month"].forEach(id => $(id).addEventListener("change", refresh));
  document.querySelectorAll('input[name="period"]').forEach(input => input.addEventListener("change", refresh));
  const id = new URLSearchParams(window.location.search).get("id");
  if (id) openStory(id); else run(async progress => {
    showStep("upload");
    progress("Loading your files");
    await loadFiles();
    await offerActiveDataset();
  });
});
