"use strict";
const csrf = document.querySelector('meta[name="csrf-token"]').content;
const status = document.getElementById("status");
let currentReport = null;
let emailReady = false;
let busy = false;
let recognition = null;

function showWorking(target, text) {
  return SageProgress.start(target, text);
}

function showSearching() {
  const bubble = document.createElement("article");
  bubble.className = "message assistant searching-bubble";
  bubble.setAttribute("role", "status");
  bubble.setAttribute("aria-label", "Sage is searching");
  const label = document.createElement("span");
  label.textContent = "Sage is searching";
  const dots = SageProgress.dots();
  bubble.append(label, dots);
  document.getElementById("messages").append(bubble);
  const welcome = document.getElementById("welcome");
  const welcomeWasHidden = welcome.hidden;
  welcome.hidden = true;
  document.body.classList.add("has-messages");
  bubble.scrollIntoView({ behavior: "smooth", block: "end" });
  return () => {
    if (!bubble.isConnected) return;
    bubble.remove();
    if (!document.querySelector("#messages .message")) {
      welcome.hidden = welcomeWasHidden;
      document.body.classList.toggle("has-messages", welcomeWasHidden);
    }
  };
}

function showRecentChats(data) {
  const list = document.getElementById("recent-chats");
  list.replaceChildren();
  if (!data.recent_chats.length) {
    list.append(element("p", "Your conversations will appear here.", "muted"));
  }
  data.recent_chats.forEach(chat => {
    const button = element("button", chat.title, "recent-chat");
    button.title = chat.title;
    if (chat.id === data.chat_id) button.setAttribute("aria-current", "page");
    button.addEventListener("click", async () => {
      if (busy) return;
      try {
        await api("/api/chat/switch", { chat_id: chat.id });
        location.reload();
      } catch (error) { status.textContent = error.message; }
    });
    list.append(button);
  });
}

function configureVoice() {
  const voice = document.getElementById("voice-input");
  const notice = document.getElementById("voice-status");
  const timer = document.getElementById("voice-time");
  const voiceState = document.getElementById("voice-state");
  const readAloud = document.getElementById("read-aloud");
  const readAloudState = document.getElementById("read-aloud-state");
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const composerVoice = document.getElementById("composer-voice");
  if (composerVoice) composerVoice.addEventListener("click", () => voice.click());
  if (!("speechSynthesis" in window)) {
    readAloud.disabled = true;
    readAloud.checked = false;
    readAloud.parentElement.title = "Speech playback is not supported in this browser.";
  }
  readAloudState.textContent = readAloud.checked ? "ON" : "OFF";
  readAloud.addEventListener("change", () => {
    readAloudState.textContent = readAloud.checked ? "ON" : "OFF";
    if (!readAloud.checked && "speechSynthesis" in window) window.speechSynthesis.cancel();
  });
  if (!Recognition) {
    voice.disabled = true;
    if (composerVoice) {
      composerVoice.disabled = true;
      composerVoice.title = "Voice input is not supported in this browser.";
    }
    notice.textContent = "Voice input is not supported in this browser.";
    return;
  }
  recognition = new Recognition();
  recognition.lang = "en-US";
  recognition.interimResults = true;
  recognition.continuous = false;
  let active = false;
  let interval;
  let prefix = "";
  function setRecording(recording) {
    active = recording;
    voice.disabled = false;
    voice.classList.toggle("recording", recording);
    voice.setAttribute("aria-pressed", String(recording));
    voice.setAttribute("aria-label", recording ? "Stop voice input" : "Start voice input");
    voiceState.textContent = recording ? "ON" : "OFF";
    if (composerVoice) {
      composerVoice.classList.toggle("recording", recording);
      composerVoice.setAttribute("aria-pressed", String(recording));
    }
    if (!recording) clearInterval(interval);
  }
  voice.addEventListener("click", () => {
    if (active) { recognition.stop(); return; }
    if (busy) { notice.textContent = "Wait for the current answer before recording."; return; }
    prefix = document.getElementById("question").value.trim();
    notice.textContent = "Your browser may use an online speech recognition service.";
    voice.disabled = true;
    try { recognition.start(); }
    catch (error) {
      setRecording(false);
      notice.textContent = "Voice input could not start. Please try again.";
      console.error("Voice input could not start:", error.name);
    }
  });
  recognition.onstart = () => {
    setRecording(true);
    timer.textContent = "00:00";
    const started = Date.now();
    interval = setInterval(() => {
      const seconds = Math.floor((Date.now() - started) / 1000);
      timer.textContent = `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
    }, 1000);
  };
  recognition.onresult = event => {
    const transcript = Array.from(event.results).map(result => result[0].transcript).join(" ");
    document.getElementById("question").value = (prefix ? prefix + " " : "") + transcript;
  };
  recognition.onerror = event => {
    setRecording(false);
    notice.textContent = event.error === "not-allowed" ? "Microphone access was not allowed. You can still type your question." : "Voice input stopped. Please try again or type your question.";
  };
  recognition.onend = () => {
    setRecording(false);
    if (!notice.textContent.includes("stopped") && !notice.textContent.includes("not allowed")) {
      notice.textContent = "Review your question, then select Run.";
    }
  };
  window.addEventListener("pagehide", () => {
    recognition.abort();
    setRecording(false);
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
  });
}

async function api(path, body) {
  const controller = new AbortController();
  // Large workbooks can take minutes to transfer; stay under App Service's 230-second request limit.
  const timer = setTimeout(() => controller.abort(), body instanceof FormData ? 225000 : 60000);
  const response = await fetch(path, {
    signal: controller.signal,
    method: body === undefined ? "GET" : "POST",
    headers: body === undefined ? {} : body instanceof FormData
      ? { "X-CSRF-Token": csrf } : { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: body === undefined ? undefined : body instanceof FormData ? body : JSON.stringify(body)
  }).catch(error => {
    throw new Error(error.name === "AbortError" ? "The server took too long to respond. Please try again." : "Could not reach the server. Please try again.");
  }).finally(() => clearTimeout(timer));
  if (!response.headers.get("content-type")?.includes("application/json")) {
    throw new Error("The server could not complete the request. Please try again.");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "The request could not be completed.");
  return data;
}

async function configurePrivateWorkspace(data) {
  const selector = document.getElementById("private-source");
  if (!selector) return;
  const remove = document.getElementById("delete-workbook");
  const sources = await api("/api/sources");
  selector.replaceChildren();
  sources.sources.forEach(source => {
    const option = element("option", source.label);
    option.value = source.id;
    selector.append(option);
  });
  selector.value = data.source === "none" ? "general" : data.source;
  if (!selector.value) selector.value = "general";
  selector.disabled = false;
  remove.disabled = !/^(upload|parquet):/.test(selector.value);
  document.getElementById("database-status").textContent = sources.database_enabled
    ? "Database connected (read-only)."
    : "No database connected; General / SQL help explains SQL without running queries.";

  selector.addEventListener("change", async () => {
    if (busy) {
      selector.value = data.source;
      status.textContent = "Wait for the current operation before changing sources.";
      return;
    }
    busy = true;
    selector.disabled = true;
    try { await selectSource(selector.value); }
    catch (error) {
      status.textContent = error.message;
      selector.value = data.source;
      selector.disabled = false;
      busy = false;
    }
  });
  remove.addEventListener("click", async () => {
    if (busy || !/^(upload|parquet):/.test(selector.value)) return;
    if (!confirm("Delete this workbook, all its worksheets, and saved analyses? This cannot be undone.")) return;
    busy = true;
    remove.disabled = true;
    try {
      await api("/api/uploads/delete", { source: selector.value, confirm: true });
      location.reload();
    } catch (error) {
      status.textContent = error.message;
      busy = false;
      remove.disabled = false;
    }
  });
}

async function selectSource(source) {
  await api("/api/new", { source });
  location.reload();
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function section(card, title, values) {
  if (!values.length) return;
  card.append(element("h3", title));
  const list = element("ul");
  values.forEach(value => list.append(element("li", value)));
  card.append(list);
}

const STATUS_ICON = { pass: "✓", warn: "⚠", fail: "✕", info: "ℹ" };

function performanceSummary(performance) {
  const parts = [];
  if (performance.query_ms !== undefined) parts.push(`Query ${Math.round(performance.query_ms).toLocaleString()} ms`);
  if (performance.rows_returned !== undefined) parts.push(`${performance.rows_returned.toLocaleString()} rows returned`);
  if (performance.total_ms !== undefined) parts.push(`Total ${(performance.total_ms / 1000).toFixed(1)} s`);
  if (performance.ai_calls !== undefined) parts.push(`${performance.ai_calls} AI call${performance.ai_calls === 1 ? "" : "s"}`);
  return parts.join(" · ");
}

function renderReportSections(card, report) {
  const checks = report.validation;
  const wrap = element("div", undefined, "report-sections");
  if (checks?.tests?.length) {
    const scored = checks.confidence !== null && checks.confidence !== undefined;
    const tone = !scored ? "info" : checks.tests.some(test => test.status === "fail") ? "fail"
      : checks.confidence >= 85 ? "pass" : "warn";
    const details = element("details", undefined, `validation validation-${tone}`);
    const summary = element("summary");
    summary.append(element("span", scored ? `Validated · ${checks.label} confidence ${checks.confidence}%` : "Validation: not applicable", "validation-badge"));
    if (scored) summary.append(element("span", ` ${checks.passed} of ${checks.total} checks passed`, "muted"));
    details.append(summary);
    const table = element("table", undefined, "validation-table");
    const head = element("tr");
    ["Test", "Status", "Details"].forEach(text => head.append(element("th", text)));
    table.append(head);
    checks.tests.forEach(test => {
      const row = element("tr", undefined, `status-${test.status}`);
      row.append(element("td", test.name), element("td", `${STATUS_ICON[test.status] || ""} ${test.status.toUpperCase()}`), element("td", test.detail));
      table.append(row);
    });
    details.append(table);
    wrap.append(details);
  }
  if (report.sql) {
    const details = element("details", undefined, "sql-used");
    details.append(element("summary", "SQL used"));
    details.append(element("pre", report.sql, "sql-code"));
    wrap.append(details);
  }
  const meta = element("dl", undefined, "report-meta");
  const sources = report.sources?.length ? report.sources.join(", ") : "None (general help; no data accessed)";
  meta.append(element("dt", "Data sources"), element("dd", sources));
  if (report.trend) {
    const projection = report.trend.forecast.map(item => `${item.label}: ${Number(item.value).toLocaleString()}`).join(" · ");
    meta.append(element("dt", "Trend & forecast"), element("dd",
      `${report.trend.direction} (R² ${report.trend.r_squared.toFixed(2)}); next periods ${projection}. Linear projection, indicative only.`));
  }
  if (report.performance) meta.append(element("dt", "Performance"), element("dd", performanceSummary(report.performance)));
  wrap.append(meta);
  card.append(wrap);
}

function renderPendingQuery(pending) {
  const card = element("article", undefined, "message assistant pending-query");
  card.append(element("p", "Review the SQL before it runs. Nothing has been executed yet.", "message-text"));
  const label = element("label", "Generated SQL (read-only; you can edit it)", "pending-label");
  const editor = element("textarea", undefined, "sql-editor");
  editor.value = pending.sql;
  editor.rows = Math.min(14, Math.max(4, pending.sql.split("\n").length + 1));
  editor.spellcheck = false;
  editor.setAttribute("aria-label", "Generated SQL");
  label.append(editor);
  card.append(label);
  if (pending.sources?.length) card.append(element("p", `Data sources: ${pending.sources.join(", ")}`, "muted"));
  const actions = element("div", undefined, "pending-actions");
  const run = element("button", "Run query");
  run.type = "button";
  const cancel = element("button", "Cancel", "quiet");
  cancel.type = "button";
  const note = element("p", "", "pending-status");
  note.setAttribute("role", "status");
  actions.append(run, cancel);
  card.append(actions, note);
  document.getElementById("messages").append(card);
  card.scrollIntoView({ behavior: "smooth", block: "end" });
  setTimeout(() => editor.focus(), 0);
  const finish = text => {
    editor.readOnly = true;
    run.disabled = cancel.disabled = true;
    actions.remove();
    note.textContent = text;
  };
  run.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    run.disabled = cancel.disabled = true;
    document.getElementById("submit").disabled = true;
    const stop = showWorking(note, "Running the approved query and validating the results");
    try {
      const result = await api("/api/chat/run", { pending_id: pending.id, sql: editor.value });
      stop();
      card.remove();
      await renderMessage(result.message);
      refreshWorkspace();
    } catch (error) {
      stop();
      note.textContent = `${error.message} You can edit the SQL and run it again.`;
      run.disabled = cancel.disabled = false;
    } finally {
      busy = false;
      document.getElementById("submit").disabled = false;
    }
  });
  cancel.addEventListener("click", async () => {
    if (busy) return;
    try { await api("/api/chat/cancel", { pending_id: pending.id }); } catch (error) { /* expired queries are already gone */ }
    finish("Cancelled. The query was not run.");
  });
}

function updateMode() {
  const analysis = document.querySelector('input[name="mode"]:checked').value === "analysis";
  document.getElementById("messages").hidden = false;
  document.getElementById("executive-dashboard").hidden = !analysis;
  document.getElementById("welcome").hidden = analysis || document.getElementById("messages").children.length > 0;
  document.body.classList.toggle("has-messages", document.getElementById("welcome").hidden);
}

async function preview(id) {
  status.textContent = "";
  const snapshot = await api(`/api/reports/${id}`);
  const report = snapshot.document;
  await api(`/api/reports/${id}/preview`, {});
  currentReport = id;
  const selector = document.getElementById("pdf-chart");
  selector.value = "none";
  Array.from(selector.options).forEach(option => { option.disabled = option.value !== "none" && !report.chart; });
  document.getElementById("chart-status").textContent = report.chart ? "Choose a chart to include in your PDF." : "Charts need at least two comparable numeric values.";
  document.getElementById("recipient-email").value = "";
  const paper = document.getElementById("report-preview");
  paper.replaceChildren();
  paper.append(element("h2", report.title.toUpperCase()), element("p", report.created_at.slice(0, 10), "muted"),
    element("p", report.question), element("p", report.summary));
  section(paper, "Findings", report.findings);
  section(paper, "Suggested business actions", report.actions);
  section(paper, "Limitations", report.limitations);
  if (report.chart) {
    const chart = element("img");
    chart.id = "pdf-chart-preview";
    chart.hidden = true;
    chart.alt = report.chart.title; chart.className = "chart";
    paper.append(chart);
  }
  document.getElementById("download-report").href = `/api/reports/${id}/pdf?download=1&chart=none`;
  const excelDownload = document.getElementById("download-excel");
  excelDownload.hidden = !report.excel;
  if (report.excel) {
    excelDownload.href = `/api/reports/${id}/xlsx`;
    excelDownload.textContent = report.excel_filename ? `Download ${report.excel_filename}` : "Download Excel results";
  } else {
    excelDownload.removeAttribute("href");
  }
  const send = document.getElementById("email-report");
  if (send) send.disabled = !emailReady || ["sent", "sending", "unknown"].includes(snapshot.mail_status);
  document.getElementById("mail-status").textContent = !emailReady
    ? "Email delivery is unavailable. Please contact the site owner or download the PDF."
    : { sent: "This report has already been sent.", sending: "This report is being sent.", unknown: "Delivery could not be confirmed. Check your inbox before contacting the site owner." }[snapshot.mail_status] || "";
  document.getElementById("report-modal").showModal();
}

let pendingSnip = null;
let snipText = "";
let snipVersion = 0;
let readingSnip = false;
let stopSnipProgress = () => {};

function clearSnip() {
  stopSnipProgress();
  snipVersion += 1;
  pendingSnip = null;
  snipText = "";
  readingSnip = false;
  const box = document.getElementById("snip-preview");
  if (!box) return;
  box.replaceChildren();
  box.hidden = true;
}

// Thumbnail that opens full size in a new tab so text in the snip stays readable.
function snipImage(src) {
  const link = document.createElement("a");
  link.href = src;
  link.target = "_blank";
  link.rel = "noopener";
  link.title = "Click to view full size";
  const img = document.createElement("img");
  img.src = src;
  img.alt = "Pasted snip";
  img.className = "snip-thumb";
  link.append(img);
  return link;
}

function createExcelButton(reportId, report) {
  const link = element("a", undefined, "button report-button excel-icon");
  link.href = `/api/reports/${reportId}/xlsx`;
  link.setAttribute("download", report.excel_filename || "Sage Analysis.xlsx");
  const labelText = report.excel_filename ? `Download ${report.excel_filename}` : "Download Excel";
  link.title = labelText;
  link.setAttribute("aria-label", labelText);
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("width", "20");
  icon.setAttribute("height", "20");
  icon.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M4 3h16v18H4z M4 9h16 M4 15h16 M10 3v18");
  path.setAttribute("fill", "none");
  path.setAttribute("stroke", "currentColor");
  path.setAttribute("stroke-width", "1.7");
  icon.append(path);
  link.append(icon, element("span", labelText));
  return link;
}

async function renderMessage(message) {
  const card = element("article", undefined, `message ${message.role}`);
  card.append(element("p", message.content, "message-text"));
  document.getElementById("messages").append(card);
  document.getElementById("welcome").hidden = true;
  if (message.report_id) {
    const { document: report } = await api(`/api/reports/${message.report_id}`);
    if (report.processing) card.append(element("p", report.processing, "muted"));
    section(card, "Findings", report.findings);
    const advice = [...report.actions, ...((report.validation?.tests || []).map(test => test.recommendation).filter(Boolean))];
    section(card, "Recommendations", [...new Set(advice)]);
    renderReportSections(card, report);
    const details = element("details");
    details.append(element("summary", "Limitations"));
    section(details, "Scope", report.limitations);
    if (report.limitations.length) card.append(details);
    const button = element("button", undefined, "report-button pdf-icon");
    button.title = "PDF options: download, charts, and email";
    button.setAttribute("aria-label", "PDF options: download, charts, and email");
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("width", "22");
    icon.setAttribute("height", "22");
    icon.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "M6 2h8l4 4v16H6z M14 2v5h4 M9 12h6 M9 16h6");
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.7");
    icon.append(path);
    button.append(icon);
    button.addEventListener("click", () => preview(message.report_id).catch(error => { status.textContent = error.message; }));
    card.append(button);
    const email = button.cloneNode(true);
    email.classList.add("email-icon");
    email.title = "Email PDF";
    email.setAttribute("aria-label", "Email PDF");
    email.querySelector("path").setAttribute("d", "M3 5h18v14H3z M3 5l9 7 9-7");
    const openEmail = () => preview(message.report_id)
      .then(() => document.getElementById("recipient-email").focus())
      .catch(error => { status.textContent = error.message; });
    email.addEventListener("click", openEmail);
    card.append(email);
    const excelBtn = report.excel ? createExcelButton(message.report_id, report) : null;
    if (excelBtn) card.append(excelBtn);
    if (report.display_mode === "analysis") {
      const dashboard = element("article", undefined, "executive-report");
      dashboard.append(element("p", "EXECUTIVE DASHBOARD", "eyebrow"), element("h2", report.title.toUpperCase()),
        element("p", report.question, "muted"), element("p", report.summary, "message-text"));
      if (report.chart) {
        const chart = element("img");
        chart.src = `/api/reports/${message.report_id}/chart.svg`;
        chart.alt = report.chart.title;
        chart.className = "chart";
        dashboard.append(chart);
        addInsightChart(message.report_id, report.chart.title);
      }
      section(dashboard, "Key findings", report.findings);
      section(dashboard, "Suggested actions", report.actions);
      if (report.limitations.length) dashboard.append(details.cloneNode(true));
      const pdf = button.cloneNode(true);
      pdf.addEventListener("click", () => preview(message.report_id).catch(error => { status.textContent = error.message; }));
      dashboard.append(pdf);
      const dashboardEmail = email.cloneNode(true);
      dashboardEmail.addEventListener("click", openEmail);
      dashboard.append(dashboardEmail);
      if (excelBtn) dashboard.append(excelBtn.cloneNode(true));
      document.getElementById("executive-dashboard").replaceChildren(dashboard);
    }
  }
  updateMode();
}

const ownerForm = document.getElementById("owner-form");
if (ownerForm) {
  ownerForm.addEventListener("submit", async event => {
    event.preventDefault();
    const input = document.getElementById("owner-password");
    try {
      await api("/api/owner/login", { password: input.value });
      location.assign("/");
    } catch (error) {
      status.textContent = error.message;
    } finally {
      input.value = "";
    }
  });
} else {
  configureVoice();
  const externalAI = document.getElementById("allow-external-ai");
  const clearHistory = document.getElementById("clear-history");
  const historyModal = document.getElementById("history-modal");
  const confirmClear = document.getElementById("confirm-clear-history");
  const cancelClear = document.getElementById("cancel-clear-history");
  const historyStatus = document.getElementById("history-status");
  clearHistory.addEventListener("click", () => {
    if (busy) return;
    historyStatus.textContent = "";
    historyModal.showModal();
  });
  cancelClear.addEventListener("click", () => historyModal.close());
  historyModal.addEventListener("cancel", event => {
    if (busy) event.preventDefault();
  });
  confirmClear.addEventListener("click", async () => {
    if (busy) return;
    busy = true;
    clearHistory.disabled = confirmClear.disabled = cancelClear.disabled = true;
    document.getElementById("submit").disabled = document.getElementById("new-chat").disabled = true;
    if (recognition) recognition.abort();
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    historyStatus.textContent = "Deleting session history...";
    try {
      await api("/api/history/clear", { confirm: true });
      location.reload();
    } catch (error) {
      historyStatus.textContent = error.message;
      busy = false;
      clearHistory.disabled = confirmClear.disabled = cancelClear.disabled = false;
      document.getElementById("submit").disabled = document.getElementById("new-chat").disabled = false;
    }
  });
  document.querySelectorAll('input[name="mode"]').forEach(input => input.addEventListener("change", updateMode));
  document.getElementById("sidebar-toggle").addEventListener("click", event => {
    const collapsed = document.body.classList.toggle("sidebar-collapsed");
    event.currentTarget.setAttribute("aria-expanded", String(!collapsed));
    event.currentTarget.setAttribute("aria-label", collapsed ? "Expand sidebar" : "Collapse sidebar");
    event.currentTarget.textContent = collapsed ? "\u203a" : "\u2039";
  });
  api("/api/state").then(async data => {
    const excelSource = data.source.startsWith("excel:") || data.source.startsWith("upload:");
    const externalAIOption = document.getElementById("external-ai-option");
    if (externalAIOption) externalAIOption.hidden = !excelSource && !data.private_mode;
    const disclosure = document.getElementById("ai-disclosure");
    if (disclosure) {
      disclosure.hidden = !data.private_mode && !excelSource;
      disclosure.textContent = data.private_mode
        ? "AI service: Azure OpenAI, using the deployment configured for this app, may process your question, recent chat, source structure, and relevant results; simple Excel calculations run locally and the original file is not sent."
        : excelSource
        ? "AI service: Azure OpenAI, using the deployment configured for this app. Simple Excel calculations run locally; more complex questions may send your question, recent chat, source structure, and relevant results to Azure OpenAI. The original workbook is not uploaded."
        : "";
    }
    emailReady = data.email_ready;
    showRecentChats(data);
    for (const message of data.messages) await renderMessage(message);
    if (data.private_mode) await configurePrivateWorkspace(data);
    setSqlTab(data);
    refreshWorkspace();
  }).catch(error => { status.textContent = error.message; }).finally(() => { clearHistory.disabled = busy; });
  document.getElementById("question-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (busy) return;
    const input = document.getElementById("question");
    const typed = input.value.trim();
    if (readingSnip) {
      status.textContent = "Wait for the snip to finish reading, or remove it before sending.";
      return;
    }
    if (pendingSnip && !snipText) {
      status.textContent = "The snip could not be read. Paste the original text, try a clearer image, or remove the snip.";
      return;
    }
    if (!typed && !snipText) {
      status.textContent = "Enter or paste a question before selecting Run.";
      return;
    }
    const question = snipText
      ? `${typed || "Explain this snip."}\n\nText from snip:\n${snipText}`.slice(0, 4000)
      : typed;
    busy = true;
    const snip = pendingSnip;
    if (recognition) recognition.abort();
    document.getElementById("submit").disabled = true;
    document.getElementById("new-chat").disabled = true;
    clearHistory.disabled = true;
    if (externalAI) externalAI.disabled = true;
    input.value = "";
    const stopWorking = showWorking(status, "Working on your question");
    const stopSearching = showSearching();
    let submitted = false;
    try {
      const result = await api("/api/chat", {
        question, mode: document.querySelector('input[name="mode"]:checked').value,
        allow_external_ai: externalAI?.checked || false
      });
      submitted = true;
      clearSnip();
      await renderMessage({ role: "user", content: result.question });
      if (snip) document.querySelector("#messages .message.user:last-of-type")?.append(snipImage(snip));
      if (result.pending) {
        stopSearching();
        renderPendingQuery(result.pending);
        showRecentChats(await api("/api/state"));
        status.textContent = "";
        return;
      }
      await renderMessage(result.message);
      showRecentChats(await api("/api/state"));
      refreshWorkspace();
      stopSearching();
      if (document.getElementById("read-aloud").checked && "speechSynthesis" in window) {
        window.speechSynthesis.cancel();
        const speech = new SpeechSynthesisUtterance(result.message.content);
        speech.lang = "en-US";
        speech.onerror = event => {
          if (event.error !== "canceled" && event.error !== "interrupted") {
            document.getElementById("voice-status").textContent = "Speech playback failed. You can still read the answer on screen.";
          }
        };
        window.speechSynthesis.speak(speech);
      }
      status.textContent = "";
      document.getElementById("question-form").scrollIntoView({ behavior: "smooth", block: "end" });
    } catch (error) {
      if (!submitted && !input.value) input.value = snip ? typed : question;
      status.textContent = error.message;
    } finally {
      stopSearching();
      stopWorking();
      if (externalAI) {
        externalAI.disabled = false;
      }
      busy = false;
      document.getElementById("submit").disabled = false;
      document.getElementById("new-chat").disabled = false;
      clearHistory.disabled = false;
      input.focus();
    }
  });
  const snipPreview = document.getElementById("snip-preview");
  document.getElementById("question").addEventListener("paste", event => {
    if (busy) {
      event.preventDefault();
      status.textContent = "Wait for the current answer before pasting another question.";
      return;
    }
    if (event.clipboardData?.getData("text/plain").trim()) {
      clearSnip();
      status.textContent = "";
      return;
    }
    const file = [...(event.clipboardData?.files || [])].find(f => f.type.startsWith("image/"));
    if (!file) return;
    event.preventDefault();
    if (!snipPreview) {
      status.textContent = "Reload the chat page before pasting a snip.";
      return;
    }
    if (file.type !== "image/png") { status.textContent = "Please paste a PNG snip."; return; }
    if (file.size > 2 * 1024 * 1024) { status.textContent = "Snip is too large (max 2 MB)."; return; }
    clearSnip();
    const version = snipVersion;
    readingSnip = true;
    const stopReading = showWorking(status, "Reading text in snip");
    stopSnipProgress = stopReading;
    const reader = new FileReader();
    reader.onerror = () => {
      stopReading();
      if (snipVersion !== version) return;
      readingSnip = false;
      status.textContent = "The pasted image could not be loaded. Please paste it again.";
    };
    reader.onload = () => {
      if (snipVersion !== version) { stopReading(); return; }
      pendingSnip = reader.result;
      snipPreview.replaceChildren(snipImage(pendingSnip), element("button", "Remove", "snip-remove"));
      snipPreview.querySelector("button").type = "button";
      snipPreview.querySelector("button").addEventListener("click", () => {
        clearSnip();
        status.textContent = "";
      });
      snipPreview.hidden = false;
      const current = pendingSnip;
      api("/api/ocr", { image: current }).then(result => {
        if (snipVersion !== version) return;
        snipText = result.text.trim();
        status.textContent = snipText ? "Snip text ready; it will be sent with your question." : "No readable text found. Paste the original text or try a larger, clearer image.";
      }).catch(error => {
        if (snipVersion === version) status.textContent = error.message;
      }).finally(() => {
        stopReading();
        if (snipVersion === version) readingSnip = false;
      });
    };
    reader.readAsDataURL(file);
  });
  document.getElementById("question").addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      document.getElementById("question-form").requestSubmit();
    }
  });
  document.getElementById("new-chat").addEventListener("click", async () => {
    if (busy) return;
    try { await api("/api/new", {}); location.reload(); }
    catch (error) { status.textContent = error.message; }
  });
  document.getElementById("close-report").addEventListener("click", () => document.getElementById("report-modal").close());
  document.getElementById("pdf-chart").addEventListener("change", event => {
    const kind = event.target.value;
    document.getElementById("download-report").href = `/api/reports/${currentReport}/pdf?download=1&chart=${kind}`;
    const chart = document.getElementById("pdf-chart-preview");
    if (chart) {
      chart.hidden = kind === "none";
      if (kind !== "none") chart.src = `/api/reports/${currentReport}/chart.svg?chart=${kind}`;
    }
  });
  document.getElementById("client-email-form").addEventListener("submit", async event => {
    event.preventDefault();
    const input = document.getElementById("recipient-email");
    const recipient = input.value.trim();
    if (!input.reportValidity()) return;
    if (/[\r\n]/.test(recipient) || !/^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$/.test(recipient)) {
      document.getElementById("mail-status").textContent = "Enter one valid recipient email address.";
      return;
    }
    const send = document.getElementById("email-report");
    if (send) {
      send.disabled = true;
      const notice = document.getElementById("mail-status");
      notice.textContent = "Sending PDF attachment...";
      try {
        const result = await api(`/api/reports/${currentReport}/email`, {
          recipient, chart: document.getElementById("pdf-chart").value
        });
        notice.textContent = result.message;
      } catch (error) {
        notice.textContent = error.message;
        try {
          const snapshot = await api(`/api/reports/${currentReport}`);
          send.disabled = !emailReady || ["sent", "sending", "unknown"].includes(snapshot.mail_status);
        } catch (refreshError) {
          notice.textContent += ` ${refreshError.message} Reopen PDF options before retrying.`;
        }
      }
      return;
    }
  });
}

async function loadUploadedFiles() {
  const list = document.getElementById("uploaded-files");
  if (!list) return;
  const response = await fetch("/api/story/files", { headers: { "X-CSRF-Token": csrf } });
  if (!response.ok) return;
  const { files } = await response.json();
  list.replaceChildren();
  if (!files.length) {
    list.append(element("li", "No uploaded files.", "muted"));
    return;
  }
  files.forEach(file => {
    const item = element("li");
    const link = element("a", file.filename, "uploaded-link");
    link.href = `/story?id=${encodeURIComponent(file.id)}`;
    link.title = `${file.filename} · ${(file.rows || 0).toLocaleString()} rows`;
    const remove = element("button", "\u00d7", "quiet uploaded-delete");
    remove.type = "button";
    remove.setAttribute("aria-label", `Delete ${file.filename}`);
    remove.addEventListener("click", async () => {
      if (!confirm(`Delete ${file.filename}? This cannot be undone.`)) return;
      remove.disabled = true;
      try {
        await api(`/api/story/${file.id}/delete`, {});
      } catch (error) {
        status.textContent = error.message;
      }
      loadUploadedFiles();
    });
    item.append(link, remove);
    list.append(item);
  });
}

function relativeTime(seconds) {
  if (!seconds) return "–";
  const elapsed = Math.max(0, Date.now() / 1000 - seconds);
  if (elapsed < 60) return "Just now";
  const units = [[86400, "day"], [3600, "hour"], [60, "minute"]];
  for (const [size, name] of units) {
    if (elapsed >= size) {
      const count = Math.floor(elapsed / size);
      return `${count} ${name}${count === 1 ? "" : "s"} ago`;
    }
  }
  return "Just now";
}

function setText(id, value) {
  const node = document.getElementById(id);
  if (node) node.textContent = value;
}

function fillList(id, entries) {
  const list = document.getElementById(id);
  if (!list) return;
  list.replaceChildren();
  entries.forEach(([term, value]) => list.append(element("dt", term), element("dd", value)));
}

function addInsightChart(reportId, title) {
  const charts = document.getElementById("insight-charts");
  if (!charts || charts.querySelector(`[data-report="${reportId}"]`)) return;
  charts.querySelector("p")?.remove();
  const image = element("img");
  image.src = `/api/reports/${reportId}/chart.svg`;
  image.alt = title || "Generated chart";
  image.title = "Open report preview";
  image.dataset.report = reportId;
  image.addEventListener("click", () => preview(reportId).catch(error => { status.textContent = error.message; }));
  charts.prepend(image);
  while (charts.children.length > 3) charts.lastElementChild.remove();
}

async function refreshWorkspace() {
  if (!document.getElementById("insights")) return;
  let data;
  try { data = await api("/api/workspace"); } catch (error) { return; }
  const latest = data.files[0];
  const source = data.source || "general";
  const sourceLabel = data.workbook
    ? `${data.workbook.filename} · ${data.workbook.sheet}`
    : source === "mysql" ? "Configured database"
    : ["general", "none"].includes(source) ? "General help (no data access)" : "Selected data source";
  // Only the chat source counts as the active workbook; Data Story files are shown separately.
  const active = data.workbook
    ? { name: sourceLabel, rows: data.workbook.rows, columns: data.workbook.columns,
        sheets: data.workbook.sheets, uploaded: data.workbook.uploaded,
        kind: source.startsWith("combined:") ? "Combined with databases"
          : data.workbook.format === "parquet" ? `Parquet · ${fileSize(data.workbook.source_bytes)} → ${fileSize(data.workbook.parquet_bytes)}`
          : "Chat data source" }
    : null;
  const toStory = document.getElementById("bar-to-story");
  if (toStory) {
    toStory.hidden = !source.startsWith("parquet:");
    toStory.onclick = () => datasetToStory(source, toStory);
  }
  const storyBar = document.getElementById("bar-story");
  if (storyBar) {
    storyBar.hidden = !latest || Boolean(data.workbook);
    if (latest) {
      setText("bar-story-name", `${latest.filename} (${Number(latest.rows || 0).toLocaleString()} rows)`);
      const toChat = document.getElementById("bar-story-chat");
      if (toChat) toChat.onclick = () => storyToChat(latest, toChat);
    }
  }
  const count = value => (value === null || value === undefined ? "–" : Number(value).toLocaleString());
  const rows = active ? count(active.rows) : "–";
  setText("bar-file", sourceLabel);
  setText("bar-rows", rows);
  setText("bar-sheets", active ? String(active.sheets) : "–");
  setText("bar-uploaded", active ? relativeTime(active.uploaded) : "–");
  setText("widget-rows", rows);
  setText("widget-workbook", active ? active.name : "None (General help)");
  setText("widget-analysis", data.last_analysis ? relativeTime(data.last_analysis) : "Not yet");
  fillList("workbook-info", active ? [
    ["File", active.name], ["Type", active.kind], ["Rows", rows],
    ["Columns", count(active.columns)], ["Sheets", String(active.sheets)],
    ["Uploaded", relativeTime(active.uploaded)],
  ] : [["Chat source", sourceLabel], ...(latest ? [["Data Story file", latest.filename]] : [])]);
  fillList("quick-stats", [
    ["Conversations", String(data.stats.conversations)], ["Reports", String(data.stats.reports)],
    ["Uploaded files", String(data.stats.files)],
    ["Database", !data.database_enabled ? "Not enabled" : !data.database ? "Not checked" : data.database.ok ? `Connected (${data.database.tables} tables)` : "Connection failed"],
  ]);
  const tips = [];
  if (!active && latest) tips.push(`Chat has no data access right now. Use “Ask questions about it” to query “${latest.filename}”, or pick a source.`);
  if (!active && !latest) tips.push("Upload a workbook with 📎 or drag it onto the prompt bar to start.");
  if (data.workbook) tips.push("Try “Show the total by category” or “How many records are there?”.");
  if (active && active.rows > 50000) tips.push("Large file: use Hands-free cleaning, charts, and summaries for a full data story.");
  if (latest && !latest.cleaned) tips.push(`“${latest.filename}” is not cleaned yet. Open it in Data Story to clean and chart it.`);
  if (!data.stats.reports) tips.push("Switch to Analyze Data for an executive dashboard with KPIs and charts.");
  tips.push("Use SQL Assistant to write, explain, or review SQL queries.");
  const list = document.getElementById("recommendations");
  if (list) list.replaceChildren(...tips.slice(0, 4).map(tip => element("li", tip)));
}

async function datasetToStory(source, button) {
  if (busy) return;
  busy = true;
  button.disabled = true;
  const stop = showWorking(status, "Opening the dataset in Data Story");
  try {
    const result = await api("/api/datasets/story", { source });
    stop();
    await openUploadResult(result, "Dataset");
  } catch (error) {
    stop();
    status.textContent = error.message;
    busy = false;
    button.disabled = false;
  }
}

async function storyToChat(file, button) {
  if (busy) return;
  busy = true;
  button.disabled = true;
  const stop = showWorking(status, `Preparing ${file.filename} for questions`);
  try {
    const result = await api(`/api/story/${encodeURIComponent(file.id)}/to-chat`, {});
    stop();
    await selectSource(result.sources[0].id);
  } catch (error) {
    stop();
    status.textContent = error.message;
    busy = false;
    button.disabled = false;
  }
}

function setSqlTab(data) {
  const tab = document.getElementById("sql-tab");
  if (!tab) return;
  let wanted = false;
  try { wanted = sessionStorage.getItem("sage-sql-tab") === "1"; } catch (error) { wanted = false; }
  const pressed = wanted;
  tab.setAttribute("aria-pressed", String(pressed));
  if (pressed) document.getElementById("question").placeholder = "Ask an SQL question or paste a query to review...";
}

async function openSqlAssistant() {
  const question = document.getElementById("question");
  document.querySelector('input[name="mode"][value="chat"]').checked = true;
  updateMode();
  try { sessionStorage.setItem("sage-sql-tab", "1"); } catch (error) { /* tab state is optional */ }
  const selector = document.getElementById("private-source");
  // Keep the selected file or database; only move off General help when a database is available.
  if (selector && !busy && selector.value === "general" && [...selector.options].some(option => option.value === "mysql")) {
    busy = true;
    try { await selectSource("mysql"); return; }
    catch (error) { status.textContent = error.message; busy = false; }
  }
  setSqlTab({ source: selector ? selector.value : "mysql" });
  question.focus();
}

function focusQuestion(placeholder) {
  const question = document.getElementById("question");
  question.placeholder = placeholder;
  question.focus();
}

function chooseMode(mode, placeholder) {
  const input = document.querySelector(`input[name="mode"][value="${mode}"]`);
  input.checked = true;
  input.dispatchEvent(new Event("change", { bubbles: true }));
  focusQuestion(placeholder);
}

function parquetSaving(parquet) {
  if (!parquet) return "";
  const saved = parquet.source_bytes ? Math.max(0, Math.round((1 - parquet.parquet_bytes / parquet.source_bytes) * 100)) : 0;
  return `Optimized to Parquet: ${fileSize(parquet.source_bytes)} → ${fileSize(parquet.parquet_bytes)} (${saved}% smaller). Analysis ready.`;
}

async function pollJob(data, name) {
  // The server keeps working if the connection drops; remember the job and keep asking.
  try { sessionStorage.setItem("sage-pending-job", JSON.stringify({ job: data.job, name })); } catch (error) { /* optional */ }
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await api(`/api/story/jobs/${encodeURIComponent(data.job)}`);
    } catch (error) {
      if (!/reach the server|took too long|could not complete/i.test(error.message) || attempt >= 60) throw error;
      await new Promise(resolve => setTimeout(resolve, Math.min(15000, 3000 + attempt * 1000)));
    }
  }
}

async function resumePendingJob() {
  let pending = null;
  try { pending = JSON.parse(sessionStorage.getItem("sage-pending-job") || "null"); } catch (error) { pending = null; }
  if (!pending?.job || busy) return;
  busy = true;
  try {
    await openUploadResult({ job: pending.job, stage: "Resuming" }, pending.name || "Your file");
  } catch (error) {
    status.textContent = `${error.message} Your file was not lost if processing finished; check the source list.`;
  } finally {
    busy = false;
  }
}

async function openUploadResult(data, name) {
  // Chat-ready workbooks and Parquet datasets become the conversation source; everything else opens in Data Story.
  let stop = () => {};
  let stage = "";
  try {
    while (data.job) {
      const next = data.stage || "Scanning file";
      if (next !== stage) {
        stop();
        stage = next;
        stop = showWorking(status, `${name}: ${stage}`);
      }
      data = await pollJob(data, name);
    }
  } finally {
    stop();
    try { sessionStorage.removeItem("sage-pending-job"); } catch (error) { /* optional */ }
  }
  if (data.sources) {
    if (data.parquet) {
      try { sessionStorage.setItem("sage-parquet-note", `${name}: ${parquetSaving(data.parquet)}`); } catch (error) { /* optional */ }
    }
    await selectSource(data.sources[0].id);
    return;
  }
  window.location.href = `/story?id=${encodeURIComponent(data.id)}`;
}

function fileSize(bytes) {
  if (bytes >= 1048576) return `${(bytes / 1048576).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

async function configureDesktop() {
  const section = document.getElementById("desktop-section");
  if (!section) return;
  const statusLine = document.getElementById("desktop-status");
  const list = document.getElementById("desktop-suggestions");
  const permission = document.getElementById("desktop-permission");
  const browser = document.getElementById("desktop-browser");
  const rows = document.getElementById("desktop-rows");
  const filter = document.getElementById("desktop-filter");
  const browserStatus = document.getElementById("desktop-browser-status");
  const buttons = { browse: "desktop-browse", rescan: "desktop-rescan", ask: "desktop-ask" };
  Object.keys(buttons).forEach(key => { buttons[key] = document.getElementById(buttons[key]); });
  let state = null;

  async function load(entry, note) {
    if (busy) return;
    if (entry.action === "catalog") {
      note.textContent = `${entry.type} files are listed for reference but cannot be analysed yet. Export them to Excel or CSV.`;
      return;
    }
    const confirmSensitive = entry.sensitive
      ? confirm(`“${entry.name}” may contain sensitive information. Open it in Sage?`)
      : false;
    if (entry.sensitive && !confirmSensitive) return;
    busy = true;
    const stop = showWorking(note, `Loading ${entry.name}`);
    try {
      const result = await api("/api/desktop/load", { id: entry.id, confirm_sensitive: confirmSensitive });
      stop();
      browser.open && browser.close();
      await openUploadResult(result, entry.name);
    } catch (error) {
      stop();
      note.textContent = error.message;
      busy = false;
    }
  }

  function describe(entry) {
    const where = entry.action === "chat" ? "Ask questions" : entry.action === "story" ? "Clean & chart" : "Listed only";
    return `${entry.type} · ${fileSize(entry.bytes)} · ${where}${entry.sensitive ? " · confirm first" : ""}`;
  }

  function renderRows() {
    const term = filter.value.trim().toLowerCase();
    rows.replaceChildren();
    const files = state.files.filter(entry => !term || `${entry.path} ${entry.type}`.toLowerCase().includes(term));
    files.slice(0, 300).forEach(entry => {
      const row = element("tr");
      const name = element("td");
      name.append(element("strong", entry.name), element("div", entry.folder || "Desktop", "muted"));
      const action = element("td");
      if (entry.action !== "catalog") {
        const button = element("button", entry.action === "chat" ? "Load" : "Open", "quiet small-button");
        button.type = "button";
        button.addEventListener("click", () => load(entry, browserStatus));
        action.append(button);
      } else {
        action.append(element("span", "Listed only", "muted"));
      }
      row.append(name, element("td", entry.type + (entry.sensitive ? " ⚠" : "")), element("td", fileSize(entry.bytes)),
        element("td", new Date(entry.modified * 1000).toLocaleDateString()), action);
      rows.append(row);
    });
    browserStatus.textContent = `${files.length.toLocaleString()} file${files.length === 1 ? "" : "s"}${files.length > 300 ? " (first 300 shown; filter to narrow)" : ""}${state.truncated ? ". The scan stopped early; very large Desktops are partially listed." : "."}`;
  }

  function render(data) {
    state = data;
    list.replaceChildren();
    buttons.ask.hidden = data.permission === "granted";
    buttons.browse.hidden = buttons.rescan.hidden = data.permission !== "granted";
    if (data.permission !== "granted") {
      statusLine.textContent = data.permission === "denied"
        ? "Desktop access is off. Sage will not read your Desktop."
        : "Sage has not been given Desktop access.";
      return;
    }
    const byId = Object.fromEntries(data.files.map(entry => [entry.id, entry]));
    statusLine.textContent = `${data.files.length.toLocaleString()} data file${data.files.length === 1 ? "" : "s"} found. Suggested:`;
    data.suggestions.map(id => byId[id]).filter(Boolean).forEach(entry => {
      const item = element("li");
      const button = element("button", entry.name, "link-button desktop-file");
      button.type = "button";
      button.title = `${entry.path}\n${describe(entry)}`;
      button.addEventListener("click", () => load(entry, statusLine));
      item.append(button, element("span", entry.type, "muted"));
      list.append(item);
    });
    if (!data.suggestions.length) list.append(element("li", "No analysable files found yet.", "muted"));
    document.getElementById("desktop-root").textContent = `Folder: ${data.root}`;
  }

  async function setPermission(allow) {
    statusLine.textContent = allow ? "Scanning your Desktop…" : "";
    try { render(await api("/api/desktop/permission", { allow })); }
    catch (error) { statusLine.textContent = error.message; }
  }

  document.getElementById("desktop-allow").addEventListener("click", () => { permission.close(); setPermission(true); });
  document.getElementById("desktop-deny").addEventListener("click", () => { permission.close(); setPermission(false); });
  buttons.ask.addEventListener("click", () => permission.showModal());
  buttons.browse.addEventListener("click", () => { renderRows(); browser.showModal(); filter.focus(); });
  buttons.rescan.addEventListener("click", async () => {
    statusLine.textContent = "Rescanning your Desktop…";
    try { render(await api("/api/desktop/scan", {})); } catch (error) { statusLine.textContent = error.message; }
  });
  filter.addEventListener("input", renderRows);
  document.getElementById("desktop-close").addEventListener("click", () => browser.close());
  document.getElementById("desktop-revoke").addEventListener("click", async () => { browser.close(); await setPermission(false); });
  try {
    const data = await api("/api/desktop");
    render(data);
    if (!data.permission) permission.showModal();
  } catch (error) {
    statusLine.textContent = error.message;
  }
}

async function testConnection() {
  const button = document.getElementById("db-test");
  const line = document.getElementById("db-status");
  if (!button) return;
  button.disabled = true;
  line.textContent = "Database: testing…";
  try {
    const result = await api("/api/database/test", {});
    line.textContent = result.ok
      ? `Database: connected · ${result.tables} tables · ${Math.round(result.ms)} ms · read-only verified`
      : `Database: ${result.error} ${result.fix}`;
    line.classList.toggle("db-ok", result.ok);
    line.classList.toggle("db-error", !result.ok);
  } catch (error) {
    line.textContent = `Database: ${error.message}`;
    line.classList.add("db-error");
  } finally {
    button.disabled = false;
    refreshWorkspace();
  }
}

async function uploadFile(file) {
  const button = document.getElementById("attach-button");
  const barUpload = document.getElementById("bar-upload");
  if (!file || busy) return;
  if (!/\.(csv|xlsx|xls)$/i.test(file.name)) { status.textContent = "Please choose a .csv, .xlsx, or .xls file."; return; }
  if (file.size > 50 * 1024 * 1024) { status.textContent = "Files can be at most 50 MB."; return; }
  button.disabled = true;
  if (barUpload) barUpload.disabled = true;
  setText("bar-file", `Uploading ${file.name}…`);
  let stopWorking = showWorking(status, `Uploading ${file.name}`);
  const form = new FormData();
  form.append("file", file);
  try {
    // Private workspaces send .xlsx to chat; the server hands oversized workbooks to charts and summaries.
    const chatWorkbook = document.getElementById("private-source") && /\.xlsx$/i.test(file.name) && file.size <= 20 * 1024 * 1024;
    let data;
    if (SageUpload.shouldSend(file)) {
      data = await SageUpload.send(file, csrf, percent => {
        stopWorking();
        stopWorking = showWorking(status, `Uploading ${file.name}: ${percent}%`);
      });
    } else {
      const response = await fetch(chatWorkbook ? "/api/uploads" : "/api/story/upload", { method: "POST", headers: { "X-CSRF-Token": csrf }, body: form });
      data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || "The upload failed. Please try again.");
    }
    stopWorking();
    stopWorking = () => {};
    await openUploadResult(data, file.name);
  } catch (error) {
    stopWorking();
    status.textContent = error.message;
    button.disabled = false;
    if (barUpload) barUpload.disabled = false;
    refreshWorkspace();
  }
}

(function setUpWorkspace() {
  const button = document.getElementById("attach-button");
  const input = document.getElementById("attach-file");
  if (!button || !input) return;
  button.addEventListener("click", () => input.click());
  document.getElementById("bar-upload")?.addEventListener("click", () => input.click());
  input.addEventListener("change", () => {
    const file = input.files[0];
    input.value = "";
    uploadFile(file);
  });
  const form = document.getElementById("question-form");
  let depth = 0;
  const hasFile = event => [...(event.dataTransfer?.types || [])].includes("Files");
  form.addEventListener("dragenter", event => { if (!hasFile(event)) return; event.preventDefault(); depth += 1; form.classList.add("dragging"); });
  form.addEventListener("dragover", event => { if (hasFile(event)) event.preventDefault(); });
  form.addEventListener("dragleave", () => { depth = Math.max(0, depth - 1); if (!depth) form.classList.remove("dragging"); });
  form.addEventListener("drop", event => {
    if (!hasFile(event)) return;
    event.preventDefault();
    depth = 0;
    form.classList.remove("dragging");
    uploadFile(event.dataTransfer.files[0]);
  });

  // Zero re-upload: Data Story links open the dataset chat is already using.
  document.addEventListener("click", async event => {
    const link = event.target.closest('a[href="/story"]');
    if (!link || !link.closest(".workspace")) return;
    const source = document.getElementById("private-source")?.value || "";
    if (!/^(upload|parquet|combined|excel):/.test(source)) return;
    event.preventDefault();
    if (busy) return;
    busy = true;
    const stop = showWorking(status, "Opening your active dataset for hands-free analysis");
    try {
      const result = await api("/api/datasets/story", { source });
      stop();
      await openUploadResult(result, "Active dataset");
    } catch (error) {
      stop();
      status.textContent = error.message;
      busy = false;
    }
  });
  document.getElementById("sql-tab")?.addEventListener("click", openSqlAssistant);
  document.querySelectorAll('input[name="mode"]').forEach(radio => radio.addEventListener("change", () => {
    try { sessionStorage.removeItem("sage-sql-tab"); } catch (error) { /* optional */ }
    document.getElementById("sql-tab")?.setAttribute("aria-pressed", "false");
    focusQuestion(radio.value === "analysis" ? "Ask for totals, trends, or comparisons..." : "Ask a question about your data...");
  }));
  document.querySelectorAll("[data-action]").forEach(card => card.addEventListener("click", () => {
    const action = card.dataset.action;
    if (action === "sql") openSqlAssistant();
    else if (action === "dashboard") chooseMode("analysis", "Describe the dashboard you need, e.g. key totals by category...");
    else chooseMode("analysis", "Ask for totals, trends, or comparisons...");
  }));
  document.querySelectorAll(".prompt-chip").forEach(chip => chip.addEventListener("click", () => {
    const question = document.getElementById("question");
    question.value = chip.textContent;
    question.focus();
  }));

  const profile = document.getElementById("profile-menu");
  const theme = document.getElementById("theme-mode");
  document.getElementById("settings-shortcut")?.addEventListener("click", () => {
    document.body.classList.remove("menu-open");
    document.getElementById("sidebar-backdrop").hidden = true;
    if (profile) profile.open = true;
    theme?.focus();
  });
  document.getElementById("profile-theme")?.addEventListener("click", () => {
    if (profile) profile.open = false;
    theme?.focus();
  });
  document.addEventListener("click", event => {
    if (profile?.open && !profile.contains(event.target) && event.target.id !== "settings-shortcut") profile.open = false;
  });

  async function initFeatureNav() {
    const nav = document.getElementById("feature-nav");
    if (!nav) return;
    const setState = (gate, enabled, hint) => {
      for (const item of nav.querySelectorAll(`[data-gate="${gate}"]`)) {
        item.classList.toggle("feature-off", !enabled);
        item.setAttribute("aria-disabled", String(!enabled));
        if (enabled) { item.removeAttribute("tabindex"); item.removeAttribute("title"); }
        else { item.setAttribute("tabindex", "-1"); item.title = hint; }
        const chip = item.querySelector(".feature-state");
        if (chip) chip.textContent = enabled ? "ON" : "OFF";
      }
    };
    nav.addEventListener("click", event => {
      const item = event.target.closest(".feature-link");
      if (item && item.getAttribute("aria-disabled") === "true") event.preventDefault();
    });
    document.getElementById("feature-analyze")?.addEventListener("click", () => {
      const radio = document.querySelector('input[name="mode"][value="analysis"]');
      if (radio && !radio.checked) { radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); }
      document.getElementById("question")?.focus();
    });
    const admin = document.getElementById("feature-admin");
    admin?.addEventListener("click", () => {
      if (admin.getAttribute("aria-disabled") !== "true") window.location.assign("/owner");
    });
    api("/api/state").then(data => {
      setState("admin", Boolean(data.owner), "Available after the owner signs in.");
    }).catch(() => {});
    setState("dashboard", nav.dataset.powerbi === "1", "Configure the Power BI settings (PBI_*) to enable dashboards.");
    const gated = ["models", "optimize", "explain", "connectors", "scheduler"];
    try {
      const response = await fetch("/api/predict/capabilities");
      if (!response.ok) throw new Error("unavailable");
      const caps = await response.json();
      setState("models", Boolean(caps.gpu), "Install PyTorch to enable deep learning models.");
      setState("optimize", Boolean(caps.gpu), "Install PyTorch to enable hyperparameter search.");
      setState("explain", Boolean(caps.explanations), "Set ML_SHAP_ENABLED=true (with the shap library installed) to enable SHAP explanations.");
      setState("connectors", Array.isArray(caps.connectors) && caps.connectors.length > 0, "No data connectors configured; set PREDICT_DATA_SOURCES.");
      setState("scheduler", Boolean(caps.scheduling), "Scheduling is unavailable in this deployment.");
    } catch (error) {
      for (const gate of gated) setState(gate, false, "Feature status is unavailable right now.");
    }
  }

  const menu = document.getElementById("menu-toggle");
  const backdrop = document.getElementById("sidebar-backdrop");
  const setMenu = open => {
    document.body.classList.toggle("menu-open", open);
    backdrop.hidden = !open;
    menu.setAttribute("aria-expanded", String(open));
    menu.setAttribute("aria-label", open ? "Close menu" : "Open menu");
  };
  menu?.addEventListener("click", () => setMenu(!document.body.classList.contains("menu-open")));
  backdrop?.addEventListener("click", () => setMenu(false));
  document.addEventListener("keydown", event => { if (event.key === "Escape") { setMenu(false); if (profile) profile.open = false; } });

  document.getElementById("db-test")?.addEventListener("click", testConnection);
  try {
    const note = sessionStorage.getItem("sage-parquet-note");
    if (note) { status.textContent = note; sessionStorage.removeItem("sage-parquet-note"); }
  } catch (error) { /* optional */ }
  loadUploadedFiles().catch(() => {});
  initFeatureNav().catch(() => {});
  configureDesktop();
  testConnection();
  resumePendingJob();
  setInterval(() => { if (!document.hidden) refreshWorkspace(); }, 60000);
})();
