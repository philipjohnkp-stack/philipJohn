"use strict";

(() => {
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const $ = id => document.getElementById(id);
  const SVG = "http://www.w3.org/2000/svg";
  let caps = null;
  let columns = [];
  let currentRun = null;
  let lastConnectorQuery = null;

  async function api(path, body) {
    const response = await fetch(path, {
      method: body === undefined ? "GET" : "POST",
      headers: body === undefined ? {} : { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: body === undefined ? undefined : JSON.stringify(body),
    }).catch(() => { throw new Error("Could not reach the server. Please try again."); });
    if (!response.headers.get("content-type")?.includes("application/json")) {
      throw new Error("The server could not complete the request. Please try again.");
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "The request could not be completed.");
    return data;
  }

  async function uploadRequest(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "X-CSRF-Token": csrf },
      body,
    }).catch(() => { throw new Error("Could not reach the server. Please try again."); });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "The upload could not be completed.");
    return data;
  }

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }

  function format(value) {
    if (value === null || value === undefined || value === "") return "–";
    if (typeof value === "number") {
      if (!Number.isFinite(value)) return "–";
      const abs = Math.abs(value);
      if (abs >= 1e6) return (value / 1e6).toFixed(2) + "M";
      if (abs >= 1e4) return Math.round(value).toLocaleString();
      return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(abs < 1 ? 3 : 2);
    }
    return String(value);
  }

  const METRIC_LABELS = {
    rmse: "RMSE", mae: "MAE", mape: "MAPE %", r2: "R²", accuracy: "Accuracy", precision: "Precision", recall: "Recall",
    f1: "F1 score", roc_auc: "ROC-AUC", averaging: "Averaging", clusters: "Groups", silhouette: "Silhouette",
    anomalies: "Anomalies", anomaly_rate: "Anomaly rate", segments: "Segments", customers: "Customers",
  };

  function fillTable(table, headers, rows) {
    table.replaceChildren();
    const head = el("thead");
    const tr = el("tr");
    headers.forEach(h => tr.append(el("th", h)));
    head.append(tr);
    const bodyNode = el("tbody");
    rows.forEach(row => {
      const line = el("tr");
      row.forEach(cell => line.append(cell instanceof Node ? wrapCell(cell) : el("td", format(cell))));
      bodyNode.append(line);
    });
    table.append(head, bodyNode);
  }

  function wrapCell(node) {
    const td = el("td");
    td.append(node);
    return td;
  }

  // ---------------------------------------------------------------- setup
  function showFields() {
    const task = $("task").value;
    const deep = $("model-engine").value === "deep";
    document.querySelectorAll("[data-for]").forEach(node => {
      node.hidden = !node.dataset.for.split(" ").includes(task);
    });
    $("device-field").hidden = !deep || !$("device-field").dataset.for.split(" ").includes(task);
    $("trials").closest("label").hidden = !deep || !["regression", "classification", "forecast", "anomaly"].includes(task);
    $("epochs").closest("label").hidden = !deep || !["regression", "classification", "forecast", "anomaly"].includes(task);
    $("tune").closest("label").hidden = deep || !["regression", "classification"].includes(task);
    $("three-model-workflow").closest("label").hidden = deep || task !== "classification";
    $("deep-architectures").hidden = !deep || task !== "forecast";
  }

  function fillSelect(select, items, preferred) {
    select.replaceChildren(...items.map(c => {
      const option = el("option", `${c.name} (${c.type})`);
      option.value = c.name;
      return option;
    }));
    if (preferred && items.some(c => c.name === preferred)) select.value = preferred;
  }

  async function loadColumns() {
    const id = $("dataset").value;
    $("train").disabled = true;
    if (!id) return;
    $("train-status").textContent = "Reading columns…";
    try {
      const data = await api(`/api/predict/datasets/${id}/columns`);
      columns = data.columns;
      const numbers = columns.filter(c => c.type === "number");
      const dates = columns.filter(c => c.type === "date");
      fillSelect($("target"), columns, data.suggested.measure);
      fillSelect($("value_column"), numbers, data.suggested.measure);
      fillSelect($("date_column"), dates, data.suggested.date_column);
      fillSelect($("customer_column"), columns.filter(c => c.type === "text"));
      $("exclude").replaceChildren(...columns.map(c => {
        const label = el("label");
        const box = el("input");
        box.type = "checkbox";
        box.value = c.name;
        label.append(box, " " + c.name);
        return label;
      }));
      $("train-status").textContent = `${data.rows.toLocaleString()} rows, ${columns.length} columns ready.`;
      $("train").disabled = !caps.permissions.includes("train");
      loadHistory();
    } catch (error) {
      $("train-status").textContent = error.message;
    }
  }

  async function loadDatasets(selectedId = "") {
    const { datasets } = await api("/api/predict/datasets");
    const ready = datasets.filter(d => d.cleaned);
    const select = $("dataset");
    select.replaceChildren(...(ready.length ? ready : [{ id: "", filename: "No files ready yet: upload a CSV or Excel file above" }]).map(d => {
      const option = el("option", d.id ? `${d.filename} (${(d.rows || 0).toLocaleString()} rows)` : d.filename);
      option.value = d.id;
      return option;
    }));
    if (selectedId && ready.some(d => d.id === selectedId)) select.value = selectedId;
    await loadColumns();
  }

  async function waitForStoryJob(result) {
    let stage = "";
    while (result.job) {
      if ((result.stage || "Reading file") !== stage) {
        stage = result.stage || "Reading file";
        $("upload-status").textContent = `${stage}…`;
      }
      result = await api(`/api/story/jobs/${result.job}`);
    }
    return result;
  }

  async function uploadDataset() {
    const input = $("predict-file");
    const file = input.files[0];
    if (!file) {
      $("upload-status").textContent = "Choose a CSV or Excel file first.";
      return;
    }
    if (!/\.(csv|xlsx|xls)$/i.test(file.name)) {
      $("upload-status").textContent = "Please choose a .csv, .xlsx, or .xls file.";
      return;
    }
    if (file.size > 50 * 1024 * 1024) {
      $("upload-status").textContent = "Files can be at most 50 MB.";
      return;
    }
    const button = $("upload-predict-file");
    button.disabled = true;
    input.disabled = true;
    $("upload-status").textContent = `Uploading ${file.name}…`;
    try {
      let result;
      if (window.SageUpload?.shouldSend(file)) {
        result = await window.SageUpload.send(file, csrf, percent => {
          $("upload-status").textContent = `Uploading ${file.name}: ${percent}%`;
        }, "story");
      } else {
        const form = new FormData();
        form.append("file", file);
        result = await uploadRequest("/api/story/upload", form);
      }
      result = await waitForStoryJob(result);
      $("upload-status").textContent = "Cleaning the uploaded data…";
      result = await api(`/api/story/${result.id}/clean`, { mode: "rules" });
      await loadDatasets(result.id);
      $("upload-status").textContent = `${result.filename} is cleaned and ready for analysis.`;
      input.value = "";
    } catch (error) {
      $("upload-status").textContent = error.message;
    } finally {
      button.disabled = false;
      input.disabled = false;
    }
  }

  function params() {
    const task = $("task").value;
    const engine = $("model-engine").value;
    const body = {
      story_id: $("dataset").value, task, name: $("run-name").value.trim(), ai: $("use-ai").checked,
      engine, tune: $("tune").checked,
    };
    if (task === "classification" && engine === "classic") body.three_model_workflow = $("three-model-workflow").checked;
    const visible = id => !$(id).closest("[data-for]")?.hidden;
    ["target", "customer_column", "date_column", "value_column", "aggregate", "frequency"].forEach(id => {
      if (visible(id) && $(id).value) body[id] = $(id).value;
    });
    ["horizon", "k"].forEach(id => { if (visible(id) && $(id).value) body[id] = Number($(id).value); });
    if (visible("contamination")) body.contamination = Number($("contamination").value);
    if (engine === "deep") {
      body.device = $("device").value;
      body.trials = Number($("trials").value);
      body.epochs = Number($("epochs").value);
      if (task === "forecast") {
        body.model_types = [...document.querySelectorAll('input[name="model-type"]:checked')].map(input => input.value);
      }
    }
    if (!$("exclude").closest("details").hidden) {
      body.exclude = [...$("exclude").querySelectorAll("input:checked")].map(box => box.value);
    }
    return body;
  }

  async function train() {
    $("train").disabled = true;
    $("train-status").textContent = "Training and testing models. Large files can take up to a minute…";
    const started = Date.now();
    try {
      const run = await api("/api/predict/runs", params());
      $("train-status").textContent = `Finished in ${Math.round((Date.now() - started) / 1000)} s.`;
      render(run);
      loadHistory();
    } catch (error) {
      $("train-status").textContent = error.message;
    } finally {
      $("train").disabled = false;
    }
  }

  // ---------------------------------------------------------------- report
  function render(run) {
    currentRun = run;
    const result = run.result;
    $("report").hidden = false;
    $("report-meta").textContent = `${run.name} · version ${run.version} · ${result.model || run.task} · ${run.filename}`;
    $("kpis").replaceChildren(...run.kpis.map(k => {
      const card = el("div", null, "kpi");
      card.append(el("span", k.label), el("strong", k.value));
      return card;
    }));
    const story = $("narrative");
    story.replaceChildren(el("h3", "Management summary"), el("p", run.narrative.summary));
    if (result.task === "classification") {
      story.append(el("h3", "Technical summary"),
        el("p", `${result.train_rows} training rows; ${result.test_rows} held-out test rows. Models were selected by training cross-validation weighted F1. ${result.metrics.averaging}.`, "muted small"));
    }
    [["Key findings", "drivers"], ["Recommended actions", "recommendations"], ["Caveats", "caveats"]].forEach(([title, key]) => {
      const items = run.narrative[key] || [];
      if (!items.length) return;
      const list = el("ul");
      items.forEach(item => list.append(el("li", item)));
      story.append(el("h3", title), list);
    });
    if (run.narrative.ai_note) story.append(el("p", run.narrative.ai_note, "muted small"));
    $("warnings").replaceChildren(...(result.warnings || []).map(w => el("p", w, "predict-warning")));
    const quality = run.data_quality || {};
    const cleaning = el("details");
    cleaning.append(el("summary", "Data preparation and cleaning"));
    cleaning.append(el("p", `Original duplicate rows: ${quality.original_duplicate_rows || 0}. Missing cells after cleaning: ${quality.missing_cells || 0}.`, "muted small"));
    const changes = el("ul");
    (quality.original_missing || []).forEach(item => changes.append(el("li", `${item.column}: ${item.count} originally missing`)));
    (quality.clean_steps || []).forEach(item => changes.append(el("li", item)));
    const features = result.features || {};
    changes.append(el("li", `${features.training_input_missing_cells || 0} missing feature cells in training rows and ${features.test_input_missing_cells || 0} in test rows; numeric values are imputed with training medians. Categorical variables are one-hot encoded. Logistic regression inputs are scaled using training data.`));
    cleaning.append(changes);
    if (result.task === "classification") $("warnings").append(cleaning);

    const metrics = Object.entries(run.metrics || {});
    fillTable($("metrics"), ["Metric", "Value"], metrics.map(([k, v]) => [METRIC_LABELS[k] || k, v]));
    const candidates = result.candidates || [];
    $("candidates").replaceChildren();
    if (candidates.length) {
      const table = el("table", null, "predict-table");
      const keys = Object.keys(candidates[0]).filter(k => k !== "confusion_matrix");
      fillTable(table, keys.map(k => METRIC_LABELS[k] || k.replace(/_/g, " ")), candidates.map(c => keys.map(k => c[k])));
      if (result.task === "classification") {
        table.querySelectorAll("tbody tr").forEach((row, index) => {
          if (candidates[index].model === result.model) row.classList.add("selected-model");
        });
      }
      $("candidates").append(el("h3", "Models compared"), table);
      if (result.task === "classification") {
        $("candidates").append(el("p", `${result.model} is highlighted because it had the highest weighted F1 in training cross-validation. Accuracy, precision, recall, F1 and ROC-AUC are measured on the held-out test set.`, "muted small"));
      }
    }
    renderImportance(result.shap_importance || result.importance || []);
    const explanationNote = result.explanation?.status === "available"
      ? "SHAP explanations: global contributions shown below; per-row explanations are available when scoring."
      : "Explainability: " + (result.explanation?.fallback || "permutation importance on held-out rows.");
    $("importance-method").textContent = explanationNote;
    renderChart(result);
    renderConfusion(result.confusion_matrix, candidates);
    renderEda(result.eda);
    renderClassificationVisuals(result);
    const table = result.table || { columns: [], rows: [] };
    fillTable($("detail"), table.columns, table.rows.slice(0, 200));

    $("exports").replaceChildren(...(caps.permissions.includes("export") ? ["pptx", "pdf", "xlsx", "csv", ...(result.task === "classification" && run.params.engine !== "deep" ? ["py"] : [])] : []).map(kind => {
      const link = el("a", kind.toUpperCase(), "button quiet");
      link.href = `/api/predict/runs/${run.id}/export?format=${kind}`;
      link.setAttribute("download", "");
      return link;
    }));
    $("score-box").hidden = !(run.can_predict && caps.permissions.includes("predict"));
    $("score-output").textContent = "";
    $("report").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderImportance(items) {
    $("importance-box").hidden = !items.length;
    $("importance").replaceChildren(...items.slice(0, 10).map(item => {
      const row = el("div", null, "bar-row");
      const bar = el("span", null, "bar");
      bar.style.width = `${Math.max(1, Math.round((item.share || 0) * 100))}%`;
      const track = el("span", null, "bar-track");
      track.append(bar);
      row.append(el("span", item.feature, "bar-label"), track, el("span", `${Math.round((item.share || 0) * 100)}%`, "bar-value"));
      return row;
    }));
  }

  function renderConfusion(confusion, candidates) {
    const box = $("confusion");
    box.replaceChildren();
    const matrices = candidates.filter(c => c.confusion_matrix).map(c => [c.model, c.confusion_matrix]);
    if (!matrices.length && confusion) matrices.push(["Selected model", confusion]);
    matrices.forEach(([name, matrix]) => {
      const table = el("table", null, "predict-table confusion");
      fillTable(table, ["Actual \\ Predicted", ...matrix.labels], matrix.matrix.map((row, i) => [matrix.labels[i], ...row]));
      box.append(el("h3", `Confusion matrix: ${name}`), table);
    });
  }

  function renderEda(eda) {
    const box = $("eda");
    box.replaceChildren();
    if (!eda) return;
    box.append(el("h3", "Exploratory analysis"), el("p", eda.note, "muted small"));
    const stats = el("table", null, "predict-table");
    fillTable(stats, eda.statistics.columns, eda.statistics.rows);
    box.append(stats);
    const corr = eda.correlation;
    if (corr.labels.length) {
      const table = el("table", null, "predict-table");
      fillTable(table, ["Correlation", ...corr.labels], corr.matrix.map((row, i) => [corr.labels[i], ...row]));
      table.querySelectorAll("tbody tr").forEach((row, i) => {
        [...row.cells].slice(1).forEach((cell, j) => {
          const value = corr.matrix[i][j];
          if (typeof value === "number") {
            const alpha = Math.abs(value) * 0.3;
            cell.style.backgroundColor = value >= 0 ? `rgba(181, 72, 52, ${alpha})` : `rgba(31, 58, 95, ${alpha})`;
          }
        });
      });
      box.append(el("h3", "Numeric correlation matrix"), table);
    }
  }

  function svg(tag, attrs) {
    const node = document.createElementNS(SVG, tag);
    Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, String(v)));
    return node;
  }

  function renderClassificationVisuals(result) {
    const box = $("classification-visuals");
    box.replaceChildren();
    if (result.task !== "classification") return;
    const metrics = ["accuracy", "precision", "recall", "f1", "roc_auc"];
    const colors = ["#1f3a5f", "#b54834", "#c7a46a", "#547c63", "#8465a8"];
    const candidates = result.candidates || [];
    if (candidates.length) {
      box.append(el("h3", "Held-out model comparison"));
      const width = 900, left = 160, right = 28, rowHeight = 38;
      const height = 48 + candidates.length * rowHeight;
      const chart = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img",
        "aria-label": "Grouped horizontal bar chart comparing accuracy, precision, recall, F1 and ROC-AUC across models" });
      metrics.forEach((metric, i) => {
        const x = left + i * 145;
        const legend = svg("rect", { x, y: 8, width: 10, height: 10, fill: colors[i] });
        const label = svg("text", { x: x + 15, y: 17, class: "chart-muted" });
        label.textContent = METRIC_LABELS[metric];
        chart.append(legend, label);
      });
      candidates.forEach((candidate, row) => {
        const y = 44 + row * rowHeight;
        const label = svg("text", { x: left - 12, y: y + 22, "text-anchor": "end", class: "chart-label" });
        label.textContent = candidate.model;
        chart.append(label);
        chart.append(svg("line", { x1: left, y1: y + 30, x2: width - right, y2: y + 30, class: "chart-grid" }));
        metrics.forEach((metric, i) => {
          const value = candidate[metric];
          if (typeof value !== "number" || !Number.isFinite(value)) return;
          const x = left + i * 145;
          const bar = svg("rect", { x, y: y + 4, width: Math.max(1, value * 132), height: 12,
            rx: 3, fill: colors[i], "aria-label": `${METRIC_LABELS[metric]} ${(value * 100).toFixed(1)}%` });
          const title = svg("title", {});
          title.textContent = `${candidate.model} · ${METRIC_LABELS[metric]}: ${(value * 100).toFixed(1)}%`;
          bar.append(title);
          chart.append(bar);
        });
      });
      box.append(chart);
    }
    const eda = result.eda;
    if (!eda?.correlation?.labels?.length) return;
    box.append(el("h3", "Numeric correlation heatmap"));
    const labels = eda.correlation.labels;
    const values = eda.correlation.matrix;
    const cell = Math.min(42, Math.max(30, Math.floor(420 / labels.length)));
    const left = 150, top = 140, width = left + labels.length * cell + 24, height = top + labels.length * cell + 20;
    const heatmap = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img",
      "aria-label": `Correlation heatmap for ${labels.length} numeric columns; red is positive and blue is negative` });
    labels.forEach((label, index) => {
      const rowLabel = svg("text", { x: left - 8, y: top + index * cell + cell * 0.68,
        "text-anchor": "end", class: "chart-label" });
      rowLabel.textContent = label;
      const columnLabel = svg("text", { x: left + index * cell + cell * 0.68, y: top - 8,
        transform: `rotate(-55 ${left + index * cell + cell * 0.68} ${top - 8})`,
        "text-anchor": "start", class: "chart-label" });
      columnLabel.textContent = label;
      heatmap.append(rowLabel, columnLabel);
      labels.forEach((_, column) => {
        const value = values[index][column];
        if (typeof value !== "number" || !Number.isFinite(value)) return;
        const opacity = 0.12 + Math.abs(value) * 0.78;
        const fill = value >= 0 ? `rgba(181,72,52,${opacity})` : `rgba(31,58,95,${opacity})`;
        const rect = svg("rect", { x: left + column * cell, y: top + index * cell,
          width: cell - 1, height: cell - 1, fill });
        const title = svg("title", {});
        title.textContent = `${labels[index]} × ${labels[column]}: ${value.toFixed(3)}`;
        rect.append(title);
        heatmap.append(rect);
      });
    });
    box.append(heatmap, el("p", "Red indicates positive correlation; blue indicates negative correlation. Correlation is descriptive, not causal.", "muted small"));
  }

  function renderChart(result) {
    const box = $("chart");
    box.replaceChildren();
    if (!result.forecast || !result.history) return;
    const history = result.history.values.slice(-60);
    const dates = result.history.dates.slice(-60).concat(result.forecast.dates);
    const fc = result.forecast;
    const all = history.concat(fc.values, fc.lower || [], fc.upper || []).filter(Number.isFinite);
    const min = Math.min(...all), max = Math.max(...all);
    const W = 900, H = 280, pad = 44;
    const x = i => pad + (i / Math.max(dates.length - 1, 1)) * (W - pad * 2);
    const y = v => H - pad - ((v - min) / ((max - min) || 1)) * (H - pad * 2);
    const chart = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${result.value_column || "Value"} history and forecast` });
    const path = (values, offset) => values.map((v, i) => `${i ? "L" : "M"}${x(i + offset).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
    if (fc.lower && fc.upper) {
      const start = history.length;
      const band = fc.upper.map((v, i) => `${i ? "L" : "M"}${x(start + i)},${y(v)}`).join(" ") + " " +
        fc.lower.map((v, i) => `L${x(start + i)},${y(v)}`).reverse().join(" ") + " Z";
      chart.append(svg("path", { d: band, class: "band" }));
    }
    chart.append(svg("path", { d: path(history, 0), class: "history" }));
    chart.append(svg("path", { d: path([history[history.length - 1], ...fc.values], history.length - 1), class: "forecast" }));
    [[min, y(min)], [max, y(max)]].forEach(([v, top]) => {
      const label = svg("text", { x: 4, y: top + 4, class: "axis" });
      label.textContent = format(v);
      chart.append(label);
    });
    [[0, dates[0]], [dates.length - 1, dates[dates.length - 1]]].forEach(([i, d], n) => {
      const label = svg("text", { x: x(i), y: H - 12, class: "axis", "text-anchor": n ? "end" : "start" });
      label.textContent = d;
      chart.append(label);
    });
    box.append(el("h3", "History and forecast"), chart, el("p", "Navy: history. Terracotta: forecast with a ~95% range from back-testing.", "muted small"));
  }

  async function score() {
    let rows;
    try {
      rows = JSON.parse($("score-rows").value);
    } catch {
      $("score-output").textContent = "The rows are not valid JSON.";
      return;
    }
    try {
      const data = await api(`/api/predict/runs/${currentRun.id}/predict`, { rows: Array.isArray(rows) ? rows : [rows] });
      $("score-output").textContent = JSON.stringify(data, null, 2);
    } catch (error) {
      $("score-output").textContent = error.message;
    }
  }

  async function loadConnector() {
    const button = $("load-connector");
    const query = { datasource: $("connector-source").value, sql: $("connector-sql").value.trim() };
    if (!query.datasource || !query.sql) {
      $("connector-status").textContent = "Choose a datasource and enter a SELECT query.";
      return;
    }
    button.disabled = true;
    $("connector-status").textContent = "Reading the configured datasource…";
    try {
      const result = await api("/api/predict/connectors/load", query);
      lastConnectorQuery = { query, storyId: result.id };
      await loadDatasets(result.id);
      $("connector-status").textContent =
        `${result.rows.toLocaleString()} cleaned rows loaded${result.truncated ? " (the query limit was reached)" : ""}.`;
    } catch (error) {
      $("connector-status").textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  async function loadSchedules() {
    try {
      const { schedules } = await api("/api/predict/schedules");
      fillTable($("schedules"), ["Operation", "Schedule (UTC)", "Next run", "Status", "Retries", ""], schedules.map(item => {
        const actions = el("span", null, "row-actions");
        const toggle = el("button", item.enabled ? "Pause" : "Enable", "quiet");
        toggle.type = "button";
        toggle.addEventListener("click", async () => {
          await api(`/api/predict/schedules/${item.id}`, { enabled: !item.enabled })
            .catch(error => { $("schedule-status").textContent = error.message; });
          loadSchedules();
        });
        const remove = el("button", "Delete", "quiet");
        remove.type = "button";
        remove.addEventListener("click", async () => {
          if (!window.confirm("Delete this predictive schedule?")) return;
          await api(`/api/predict/schedules/${item.id}/delete`, { confirm: true })
            .catch(error => { $("schedule-status").textContent = error.message; });
          loadSchedules();
        });
        actions.append(toggle, remove);
        return [
          item.operation, item.schedule, new Date(item.next_run_at * 1000).toLocaleString(),
          item.enabled ? item.status : "paused", `${item.retry_count}/${item.max_retries}`, actions,
        ];
      }));
      if (!schedules.length) {
        $("schedules").append(el("tbody"));
      }
    } catch (error) {
      $("schedule-status").textContent = error.message;
    }
  }

  async function createSchedule() {
    if (!$("dataset").value) {
      $("schedule-status").textContent = "Choose or upload a dataset first.";
      return;
    }
    const operation = $("schedule-operation").value;
    if (operation === "refresh" && !lastConnectorQuery) {
      $("schedule-status").textContent = "Load a connected query on this page first to schedule its refresh.";
      return;
    }
    if (operation === "refresh" && lastConnectorQuery.storyId !== $("dataset").value) {
      $("schedule-status").textContent = "Select the dataset created by the connected query before scheduling its refresh.";
      return;
    }
    $("create-schedule").disabled = true;
    try {
      const payload = { training: params() };
      if (lastConnectorQuery && operation === "refresh") {
        payload.connector_query = lastConnectorQuery.query;
        payload.connector_story_id = lastConnectorQuery.storyId;
      }
      await api("/api/predict/schedules", {
        operation, schedule: $("schedule-cron").value.trim(), source_ref: { kind: "story", id: $("dataset").value },
        payload, max_retries: Number($("schedule-retries").value), enabled: true,
      });
      $("schedule-status").textContent = "Schedule created. It will run automatically when scheduling is enabled on the server.";
      loadSchedules();
    } catch (error) {
      $("schedule-status").textContent = error.message;
    } finally {
      $("create-schedule").disabled = false;
    }
  }

  async function runDueSchedules() {
    $("run-schedules").disabled = true;
    $("schedule-status").textContent = "Checking due jobs…";
    try {
      const data = await api("/api/predict/schedules/run-due", {});
      $("schedule-status").textContent = `Completed ${data.jobs.length} due job(s).`;
      loadSchedules();
      loadHistory();
    } catch (error) {
      $("schedule-status").textContent = error.message;
    } finally {
      $("run-schedules").disabled = false;
    }
  }

  // ---------------------------------------------------------------- history, audit
  async function loadHistory() {
    try {
      const { runs } = await api("/api/predict/runs");
      fillTable($("history"), ["", "Run", "Version", "Task", "Key metrics", "Created", ""], runs.map(run => {
        const box = el("input");
        box.type = "checkbox";
        box.value = run.id;
        box.setAttribute("aria-label", `Select ${run.name} v${run.version}`);
        box.addEventListener("change", () => {
          $("compare").disabled = $("history").querySelectorAll("input:checked").length < 2;
        });
        const actions = el("span", null, "row-actions");
        const open = el("button", "Open", "quiet");
        open.type = "button";
        open.addEventListener("click", async () => render(await api(`/api/predict/runs/${run.id}`)));
        actions.append(open);
        if (caps.permissions.includes("delete")) {
          const remove = el("button", "Delete", "quiet");
          remove.type = "button";
          remove.addEventListener("click", async () => {
            if (!window.confirm(`Delete ${run.name} version ${run.version}?`)) return;
            await api(`/api/predict/runs/${run.id}/delete`, { confirm: true }).catch(error => window.alert(error.message));
            loadHistory();
          });
          actions.append(remove);
        }
        const key = Object.entries(run.metrics).filter(([, v]) => typeof v === "number").slice(0, 3)
          .map(([k, v]) => `${METRIC_LABELS[k] || k} ${format(v)}`).join(" · ");
        return [box, run.name, run.version, run.task, key, new Date(run.created * 1000).toLocaleString(), actions];
      }));
      $("compare").disabled = true;
    } catch (error) {
      $("history").replaceChildren(el("caption", error.message));
    }
  }

  async function compare() {
    const ids = [...$("history").querySelectorAll("input:checked")].map(box => box.value);
    const runs = await Promise.all(ids.map(id => api(`/api/predict/runs/${id}`)));
    const keys = [...new Set(runs.flatMap(r => Object.keys(r.metrics)))];
    const table = el("table", null, "predict-table");
    fillTable(table, ["Metric", ...runs.map(r => `${r.name} v${r.version}`)],
      [["Model", ...runs.map(r => r.result.model || r.task)], ...keys.map(k => [METRIC_LABELS[k] || k, ...runs.map(r => r.metrics[k])])]);
    $("comparison").replaceChildren(table);
  }

  async function loadAudit() {
    if (!caps.permissions.includes("audit")) return;
    try {
      const data = await api("/api/predict/audit");
      $("audit-panel").hidden = false;
      $("audit-integrity").textContent = data.integrity.ok
        ? `Integrity verified: ${data.integrity.checked} records, hash chain unbroken.`
        : `Warning: the audit chain is broken at record ${data.integrity.broken_at}.`;
      $("audit-integrity").className = data.integrity.ok ? "small ok" : "small predict-warning";
      fillTable($("audit"), ["Time", "Actor", "Role", "Action", "Status", "Details"], data.events.slice(0, 50).map(e => [
        new Date(e.ts * 1000).toLocaleString(), e.actor, e.role, e.action, e.status, JSON.stringify(e.detail).slice(0, 160),
      ]));
    } catch (error) {
      $("audit-integrity").textContent = error.message;
    }
  }

  async function init() {
    try {
      caps = await api("/api/predict/capabilities");
      $("role-line").textContent = `Your role: ${caps.role}. Training uses up to ${caps.limits.train_rows.toLocaleString()} rows (sampled above that), CPU only.`;
      $("ai-option").hidden = !caps.ai_available;
      $("predict-upload").hidden = !caps.permissions.includes("train");
      if (caps.deferred?.length) $("deferred").replaceChildren(...caps.deferred.map(d => el("li", `${d.feature}: ${d.today}`)));
      $("connector-panel").hidden = !caps.connectors.length;
      $("connector-source").replaceChildren(...caps.connectors.map(name => {
        const option = el("option", name);
        option.value = name;
        return option;
      }));
      showFields();
      await loadDatasets();
      loadHistory();
      loadAudit();
      loadSchedules();
    } catch (error) {
      $("train-status").textContent = error.message;
    }
  }

  $("task").addEventListener("change", showFields);
  $("model-engine").addEventListener("change", showFields);
  $("dataset").addEventListener("change", loadColumns);
  $("upload-predict-file").addEventListener("click", uploadDataset);
  $("predict-file").addEventListener("change", () => { $("upload-status").textContent = ""; });
  $("train").addEventListener("click", train);
  $("score").addEventListener("click", score);
  $("compare").addEventListener("click", compare);
  $("load-connector").addEventListener("click", loadConnector);
  $("create-schedule").addEventListener("click", createSchedule);
  $("run-schedules").addEventListener("click", runDueSchedules);
  init();
})();
