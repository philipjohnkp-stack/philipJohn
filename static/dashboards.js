"use strict";

(() => {
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const tabs = document.getElementById("dashboard-tabs");
  const statusLine = document.getElementById("dashboard-status");
  const refreshButton = document.getElementById("refresh-data");
  const refreshStatus = document.getElementById("refresh-status");
  const setup = document.getElementById("dashboard-setup");
  const frame = document.getElementById("report-frame");
  let current = null;
  let expiryTimer = null;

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

  function setActive(key) {
    tabs.querySelectorAll("button").forEach(button => {
      button.setAttribute("aria-pressed", String(button.dataset.key === key));
    });
  }

  async function load(key) {
    current = key;
    setActive(key);
    statusLine.textContent = "Loading report…";
    frame.hidden = true;
    clearTimeout(expiryTimer);
    try {
      const embed = await api(`/api/powerbi/embed/${encodeURIComponent(key)}`);
      if (current !== key) return;
      const models = window["powerbi-client"].models;
      window.powerbi.reset(frame);
      const report = window.powerbi.embed(frame, {
        type: "report", id: embed.report_id, embedUrl: embed.embed_url, accessToken: embed.token,
        tokenType: models.TokenType.Embed, permissions: models.Permissions.Read,
        settings: { panes: { filters: { visible: false } }, background: models.BackgroundType.Transparent },
      });
      report.on("loaded", () => { if (current === key) statusLine.textContent = ""; });
      report.on("error", () => { statusLine.textContent = "Power BI could not show this report. Try Refresh data or reopen the page."; });
      frame.hidden = false;
      // Embed tokens are short-lived: renew shortly before expiry without reloading the page.
      const wait = embed.expiration ? new Date(embed.expiration).getTime() - Date.now() - 120000 : 0;
      if (wait > 0) {
        expiryTimer = setTimeout(async () => {
          try {
            const renewed = await api(`/api/powerbi/embed/${encodeURIComponent(key)}`);
            if (current === key) await report.setAccessToken(renewed.token);
          } catch (error) { statusLine.textContent = "Your session expired. Reload the page to continue."; }
        }, wait);
      }
    } catch (error) {
      statusLine.textContent = error.message;
    }
  }

  async function checkRefresh() {
    if (!current) return;
    try {
      const data = await api(`/api/powerbi/refresh/${encodeURIComponent(current)}`);
      const latest = data.latest;
      refreshStatus.textContent = latest
        ? `Last refresh: ${latest.status}${latest.end ? " · " + new Date(latest.end).toLocaleString() : ""}`
        : "No refresh history yet.";
      return latest?.status;
    } catch (error) {
      refreshStatus.textContent = error.message;
    }
  }

  refreshButton.addEventListener("click", async () => {
    refreshButton.disabled = true;
    refreshStatus.textContent = "Requesting refresh…";
    try {
      const { results } = await api("/api/powerbi/refresh", { dashboard: current });
      refreshStatus.textContent = results.map(item => item.detail).join(" ");
      for (let attempt = 0; attempt < 12; attempt += 1) {
        await new Promise(resolve => setTimeout(resolve, 10000));
        const state = await checkRefresh();
        if (state && state !== "Unknown") break;
      }
    } catch (error) {
      refreshStatus.textContent = error.message;
    } finally {
      refreshButton.disabled = false;
    }
  });

  (async () => {
    try {
      const status = await api("/api/powerbi/status");
      if (!status.enabled) {
        statusLine.textContent = "";
        if (status.link) {
          document.getElementById("dashboard-link-title").textContent = status.link.title;
          document.getElementById("dashboard-link-open").href = status.link.url;
          document.getElementById("dashboard-link").hidden = false;
        } else {
          setup.hidden = false;
        }
        return;
      }
      status.dashboards.forEach(dashboard => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "quiet";
        button.dataset.key = dashboard.key;
        button.textContent = dashboard.title;
        button.setAttribute("aria-pressed", "false");
        button.addEventListener("click", () => { load(dashboard.key); checkRefresh(); });
        tabs.append(button);
      });
      refreshButton.disabled = false;
      await load(status.dashboards[0].key);
      checkRefresh();
    } catch (error) {
      statusLine.textContent = error.message;
    }
  })();
})();
