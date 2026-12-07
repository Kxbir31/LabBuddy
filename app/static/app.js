"use strict";

const state = {
  token: sessionStorage.getItem("labbuddy_token") || null,
  user: null,
  currentView: "dashboard",
  selectedReportId: null,
  selectedExplanationId: null,
  generatingReportId: null,
  uploadingReport: false,
  selectedTestId: null,
};

function esc(value) {
  const div = document.createElement("div");
  div.textContent = value == null ? "" : String(value);
  return div.innerHTML;
}

async function apiFetch(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.token) {
    headers.set("Authorization", `Bearer ${state.token}`);
  }
  const res = await fetch(path, { ...options, headers });
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  if (!res.ok || (payload && payload.success === false)) {
    const msg =
      (payload && (payload.message || (payload.error && payload.error.detail))) ||
      `Request failed (${res.status})`;
    if (res.status === 401 && state.token && !path.startsWith("/api/v1/auth/login")) {
      clearSession();
    }
    throw new Error(msg);
  }
  return payload ? payload.data : null;
}

function showBanner(message, type = "info") {
  const el = document.getElementById("global-banner");
  el.className = `alert ${type}`;
  el.textContent = message;
  el.classList.remove("hidden");
}

function hideBanner() {
  document.getElementById("global-banner").classList.add("hidden");
}

function setSession(token, user) {
  state.token = token;
  state.user = user;
  sessionStorage.setItem("labbuddy_token", token);
  document.getElementById("user-badge").textContent = user.email;
  document.getElementById("auth-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");
  switchView("dashboard");
}

function clearSession() {
  state.token = null;
  state.user = null;
  sessionStorage.removeItem("labbuddy_token");
  document.getElementById("app-shell").classList.add("hidden");
  document.getElementById("auth-screen").classList.remove("hidden");
}

async function switchView(view) {
  state.currentView = view;
  hideBanner();
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === view);
  });
  document.querySelectorAll(".view").forEach((sec) => sec.classList.add("hidden"));
  const target = document.getElementById(`view-${view}`);
  target.classList.remove("hidden");
  target.innerHTML = `<div class="panel">Loading...</div>`;

  try {
    if (view === "dashboard") await renderDashboard(target);
    else if (view === "upload") renderUpload(target);
    else if (view === "reports") await renderReports(target);
    else if (view === "results") await renderResults(target);
    else if (view === "explanations") await renderExplanations(target);
    else if (view === "analytics") await renderAnalytics(target);
    else if (view === "history") await renderHistory(target);
    else if (view === "settings") await renderSettings(target);
  } catch (err) {
    target.innerHTML = `<div class="alert error">${esc(err.message)}</div>`;
  }
}

function renderDashboardBucket(title, items, emptyText) {
  return `
    <div class="panel">
      <h2>${esc(title)} (${items.length})</h2>
      ${
        items.length === 0
          ? `<p class="subtitle">${esc(emptyText)}</p>`
          : `<table><thead><tr><th>Test</th><th>Value</th><th>Reference</th><th>Status</th><th>Date</th></tr></thead><tbody>
              ${items
                .map(
                  (r) => `<tr>
                    <td>${esc(r.test_name)}</td>
                    <td>${esc(r.value_text)} ${esc(r.unit)}</td>
                    <td>${esc(r.ref_original_text || "Not provided")}</td>
                    <td><span class="badge ${esc(r.status)}">${esc(r.status)}</span></td>
                    <td>${esc(r.report_date)}</td>
                  </tr>`
                )
                .join("")}
            </tbody></table>`
      }
    </div>
  `;
}

async function renderDashboard(el) {
  const data = await apiFetch("/api/v1/analytics/dashboard");
  const highResults = data.high_results || [];
  const lowResults = data.low_results || [];
  const otherResults = data.other_results || [];
  const normalResults = data.normal_results || [];

  el.innerHTML = `
    <div class="page-header">
      <h1>Dashboard</h1>
      <button class="btn primary" id="dash-upload-btn">Upload Report</button>
    </div>
    <div class="grid-4">
      <div class="panel"><div class="stat-label">Total Reports</div><div class="stat-value">${data.total_reports}</div></div>
      <div class="panel"><div class="stat-label">Latest Report Date</div><div class="stat-value">${esc(data.latest_report_date || "None")}</div></div>
      <div class="panel"><div class="stat-label">Tracked Tests</div><div class="stat-value">${data.tracked_tests_count}</div></div>
      <div class="panel"><div class="stat-label">Explanations (Stale)</div><div class="stat-value">${data.explanations_total} (${data.explanations_stale})</div></div>
    </div>
    ${renderDashboardBucket("High Results", highResults, "No HIGH results recorded in active reports.")}
    ${renderDashboardBucket("Low Results", lowResults, "No LOW results recorded in active reports.")}
    ${otherResults.length > 0 ? renderDashboardBucket("Other Findings", otherResults, "") : ""}
    ${renderDashboardBucket("Normal Results", normalResults, "No NORMAL results recorded in active reports.")}
    <div class="panel">
      <h2>Available Historical Trends</h2>
      ${
        data.available_trends.length === 0
          ? `<p class="subtitle">Upload a digital laboratory PDF to begin tracking trends.</p>`
          : `<table><thead><tr><th>Test</th><th>Observations</th><th>Current Status</th><th>Watch State</th><th>Explanation</th></tr></thead><tbody>
              ${data.available_trends
                .map(
                  (t) => `<tr>
                    <td><button class="btn small secondary trend-link" data-test="${esc(t.test_id)}">${esc(t.test_name)}</button></td>
                    <td>${t.times_seen}</td>
                    <td><span class="badge ${esc(t.current_status)}">${esc(t.current_status)}</span></td>
                    <td>${esc(t.watch_state)}</td>
                    <td>${t.has_stale_explanation ? `<span class="badge stale">Stale</span>` : "Up to date"}</td>
                  </tr>`
                )
                .join("")}
            </tbody></table>`
      }
    </div>
  `;
  document.getElementById("dash-upload-btn").onclick = () => switchView("upload");
  el.querySelectorAll(".trend-link").forEach((btn) => {
    btn.onclick = () => {
      state.selectedTestId = btn.dataset.test;
      switchView("analytics");
    };
  });
}

function renderUpload(el) {
  el.innerHTML = `
    <div class="page-header"><h1>Upload Laboratory Report</h1></div>
    <div class="panel">
      <p class="subtitle">Upload a digital laboratory PDF. Scanned images and non-PDF files are rejected.</p>
      <form id="upload-form" class="stack">
        <label>Laboratory PDF<input type="file" id="pdf-file" accept=".pdf,application/pdf" required /></label>
        <label>Report Date (optional override, YYYY-MM-DD)<input type="date" id="pdf-date" /></label>
        <div><button type="submit" id="upload-submit" class="btn primary">Upload &amp; Process</button></div>
      </form>
      <div id="upload-result" class="hidden" style="margin-top:16px;"></div>
    </div>
  `;
  document.getElementById("upload-form").onsubmit = async (e) => {
    e.preventDefault();
    if (state.uploadingReport) return;
    const fileInput = document.getElementById("pdf-file");
    const dateInput = document.getElementById("pdf-date");
    const btn = document.getElementById("upload-submit");
    const out = document.getElementById("upload-result");
    if (!fileInput.files.length) return;

    const formData = new FormData();
    formData.append("file", fileInput.files[0]);
    if (dateInput.value) formData.append("report_date", dateInput.value);

    state.uploadingReport = true;
    btn.disabled = true;
    btn.textContent = "Processing...";
    out.classList.add("hidden");
    try {
      const res = await apiFetch("/api/v1/reports/upload", { method: "POST", body: formData });
      state.selectedReportId = res.report.id;
      out.className = "alert success";
      out.innerHTML = `Processed <strong>${esc(res.report.file_name)}</strong> (${res.extracted_count} results extracted, date ${esc(res.report.report_date)}).
        <button class="btn small secondary" id="view-uploaded-btn">View Results</button>`;
      out.classList.remove("hidden");
      document.getElementById("view-uploaded-btn").onclick = () => switchView("results");
    } catch (err) {
      out.className = "alert error";
      out.textContent = err.message;
      out.classList.remove("hidden");
    } finally {
      state.uploadingReport = false;
      btn.disabled = false;
      btn.textContent = "Upload & Process";
    }
  };
}

async function renderReports(el) {
  const data = await apiFetch("/api/v1/reports?page=1&page_size=50");
  el.innerHTML = `
    <div class="page-header">
      <h1>My Reports</h1>
      <button class="btn primary" id="rep-upload-btn">Upload Report</button>
    </div>
    <div class="panel">
      ${
        data.items.length === 0
          ? `<p class="subtitle">No reports uploaded yet.</p>`
          : `<table><thead><tr><th>File</th><th>Report Date</th><th>Lab</th><th>Results</th><th>Status</th><th>Actions</th></tr></thead><tbody>
              ${data.items
                .map(
                  (r) => `<tr>
                    <td>${esc(r.file_name)}</td>
                    <td>${esc(r.report_date)}</td>
                    <td>${esc(r.lab_name || "Unknown")}</td>
                    <td>${r.result_count} (${r.abnormal_count} abnormal)</td>
                    <td>${r.is_excluded ? `<span class="badge stale">Excluded</span>` : `<span class="badge NORMAL">Active</span>`}</td>
                    <td class="row-actions">
                      <button class="btn small secondary view-rep-btn" data-id="${r.id}">Results</button>
                      <button class="btn small secondary excl-rep-btn" data-id="${r.id}" data-excl="${!r.is_excluded}">${r.is_excluded ? "Include" : "Exclude"}</button>
                      <button class="btn small danger del-rep-btn" data-id="${r.id}">Delete</button>
                    </td>
                  </tr>`
                )
                .join("")}
            </tbody></table>`
      }
    </div>
  `;
  document.getElementById("rep-upload-btn").onclick = () => switchView("upload");
  el.querySelectorAll(".view-rep-btn").forEach((btn) => {
    btn.onclick = () => {
      state.selectedReportId = Number(btn.dataset.id);
      switchView("results");
    };
  });
  el.querySelectorAll(".excl-rep-btn").forEach((btn) => {
    btn.onclick = async () => {
      try {
        await apiFetch(`/api/v1/reports/${btn.dataset.id}/exclude`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ excluded: btn.dataset.excl === "true" }),
        });
        await renderReports(el);
      } catch (err) {
        showBanner(err.message, "error");
      }
    };
  });
  el.querySelectorAll(".del-rep-btn").forEach((btn) => {
    btn.onclick = async () => {
      if (!confirm("Delete this report and its derived records?")) return;
      try {
        await apiFetch(`/api/v1/reports/${btn.dataset.id}`, { method: "DELETE" });
        if (state.selectedReportId === Number(btn.dataset.id)) state.selectedReportId = null;
        await renderReports(el);
      } catch (err) {
        showBanner(err.message, "error");
      }
    };
  });
}

function renderReportExplanationPanel(reportId, reportLabel, isExcluded, activeNote, history) {
  const isGenerating = state.generatingReportId === reportId;
  const latestId = history.length > 0 ? history[0].id : null;
  const isHistoricalView = activeNote && latestId && activeNote.id !== latestId;

  return `
    <div class="panel" id="report-explanation-panel">
      <div class="page-header" style="margin-bottom:8px;">
        <div>
          <h2>Report-Level AI Explanation — ${esc(reportLabel)}</h2>
          <span class="stat-label">AI-generated interpretation grounded in verified report measurements</span>
        </div>
        ${
          isExcluded
            ? `<span class="badge stale">Excluded Report</span>`
            : `<button class="btn primary gen-rep-btn" data-id="${reportId}" ${isGenerating ? "disabled" : ""}>${
                isGenerating
                  ? "Generating..."
                  : activeNote
                    ? activeNote.is_stale
                      ? "Regenerate Stale Explanation"
                      : "Regenerate Explanation"
                    : "Generate Explanation"
              }</button>`
        }
      </div>
      ${
        history.length > 1
          ? `<div class="filter-bar" style="margin-top:8px;">
              <label>Explanation Version
                <select class="exp-version-select" data-report-id="${reportId}">
                  ${history
                    .map(
                      (v, idx) =>
                        `<option value="${v.id}" ${activeNote && v.id === activeNote.id ? "selected" : ""}>${
                          idx === 0 ? "Latest" : `Historical v${history.length - idx}`
                        } — ${esc(v.created_at)} (${esc(v.source)})</option>`
                    )
                    .join("")}
                </select>
              </label>
            </div>`
          : ""
      }
      ${
        !activeNote
          ? `<p class="subtitle">No report-level explanation exists yet. Click "Generate Explanation" to analyze this report.</p>`
          : `<div style="margin-top:10px;">
              <span class="badge source">${esc(activeNote.source === "DETERMINISTIC_FALLBACK" ? "Deterministic Reference Summary" : "Verified AI Explanation")}</span>
              ${isHistoricalView ? `<span class="badge UNKNOWN">Historical Version</span>` : `<span class="badge NORMAL">Latest Version</span>`}
              ${activeNote.is_stale ? `<span class="badge stale">Stale — Source data changed</span>` : ""}
              <span class="stat-label" style="margin-left:8px;">${activeNote.source === "DETERMINISTIC_FALLBACK" ? "Verified Facts & Reference Guide" : `Validation: ${esc(activeNote.validation_status)}`} | Generated: ${esc(activeNote.created_at)}</span>
              <pre style="white-space:pre-wrap;font-family:inherit;margin-top:12px;">${esc(activeNote.summary_text)}</pre>
              ${activeNote.patient_limitations && activeNote.patient_limitations.length ? `<div class="alert info">Notes & Limitations: ${esc(activeNote.patient_limitations.join(" "))}</div>` : ""}
              <p class="disclaimer-note">${esc(activeNote.disclaimer)}</p>
            </div>`
      }
    </div>
  `;
}

function bindReportExplanationActions(el, onRefresh) {
  el.querySelectorAll(".gen-rep-btn").forEach((btn) => {
    btn.onclick = async () => {
      const rid = Number(btn.dataset.id);
      if (state.generatingReportId === rid) return;
      state.generatingReportId = rid;
      state.selectedReportId = rid;
      state.selectedExplanationId = null;
      btn.disabled = true;
      btn.textContent = "Generating...";
      try {
        await apiFetch(`/api/v1/reports/${rid}/explanations/generate`, { method: "POST" });
        showBanner("Report explanation generated and validated.", "success");
        state.generatingReportId = null;
        await onRefresh();
      } catch (err) {
        state.generatingReportId = null;
        showBanner(err.message, "error");
        btn.disabled = false;
        btn.textContent = "Generate Explanation";
      }
    };
  });
  el.querySelectorAll(".exp-version-select").forEach((sel) => {
    sel.onchange = async (e) => {
      const rid = Number(sel.dataset.reportId);
      const expId = Number(e.target.value);
      state.selectedReportId = rid;
      state.selectedExplanationId = expId;
      await onRefresh();
    };
  });
}

async function renderResults(el) {
  const reports = await apiFetch("/api/v1/explanations/reports");
  if (reports.length === 0) {
    el.innerHTML = `<div class="page-header"><h1>Laboratory Results</h1></div><div class="panel">Upload a report first to inspect extracted results.</div>`;
    return;
  }
  const activeId = state.selectedReportId && reports.some((r) => r.report_id === state.selectedReportId)
    ? state.selectedReportId
    : reports[0].report_id;
  if (state.selectedReportId !== activeId) {
    state.selectedReportId = activeId;
    state.selectedExplanationId = null;
  }
  const activeMeta = reports.find((r) => r.report_id === activeId);
  const [detail, expHistory] = await Promise.all([
    apiFetch(`/api/v1/reports/${activeId}`),
    apiFetch(`/api/v1/reports/${activeId}/explanations`),
  ]);

  let activeNote = expHistory.length > 0 ? expHistory[0] : null;
  if (state.selectedExplanationId && expHistory.some((h) => h.id === state.selectedExplanationId)) {
    activeNote = await apiFetch(`/api/v1/reports/${activeId}/explanations/${state.selectedExplanationId}`);
  }

  el.innerHTML = `
    <div class="page-header"><h1>Laboratory Results</h1></div>
    <div class="filter-bar">
      <label>Select Report
        <select id="result-report-select">
          ${reports.map((r) => `<option value="${r.report_id}" ${r.report_id === activeId ? "selected" : ""}>${esc(r.report_label)} — ${esc(r.report_date)} (${esc(r.file_name)})</option>`).join("")}
        </select>
      </label>
    </div>
    <div class="panel">
      <h2>Original Extracted Measurements (${esc(activeMeta.report_label)} — ${esc(detail.report.report_date)})</h2>
      <table><thead><tr><th>Test</th><th>Value</th><th>Unit</th><th>Reference Range</th><th>Status</th><th>History</th><th>Derived Profile</th></tr></thead><tbody>
        ${detail.extracted_results
          .map(
            (res) => `<tr>
              <td><strong>${esc(res.display_name)}</strong><br/><span class="stat-label">${esc(res.original_name)}</span></td>
              <td>${esc(res.value_text)}</td>
              <td>${esc(res.unit)}</td>
              <td>${esc(res.ref_original_text || "Not provided")}</td>
              <td><span class="badge ${esc(res.status)}">${esc(res.status)}</span></td>
              <td>${res.has_history ? `${res.history_count} reports` : "Single report"}</td>
              <td>${res.derived_watch_state ? `${esc(res.derived_watch_state)} (streak ${res.derived_streak_length})` : "—"}</td>
            </tr>`
          )
          .join("")}
      </tbody></table>
    </div>
    ${renderReportExplanationPanel(activeId, activeMeta.report_label, detail.report.is_excluded, activeNote, expHistory)}
    ${
      detail.explanations.length > 0
        ? `<div class="panel">
            <h2>Legacy Individual-Test Notes</h2>
            ${detail.explanations
              .map(
                (ex) => `<div style="margin-bottom:10px;">
                  <strong>${esc(ex.test_id)}</strong>
                  <span class="badge source">${esc(ex.source)}</span>
                  ${ex.is_stale ? `<span class="badge stale">Stale</span>` : ""}
                  <p>${esc(ex.narrative)}</p>
                </div>`
              )
              .join("")}
          </div>`
        : ""
    }
  `;
  document.getElementById("result-report-select").onchange = (e) => {
    state.selectedReportId = Number(e.target.value);
    state.selectedExplanationId = null;
    renderResults(el);
  };
  bindReportExplanationActions(el, () => renderResults(el));
}

function renderReportFindingsSection(title, items) {
  if (!items || items.length === 0) return "";
  return `
    <div class="panel">
      <h3>${esc(title)} (${items.length})</h3>
      <table><thead><tr><th>Test</th><th>Value</th><th>Reference</th><th>Status</th><th>Prior Comparison</th></tr></thead><tbody>
        ${items
          .map(
            (f) => `<tr>
              <td><strong>${esc(f.test_name)}</strong></td>
              <td>${esc(f.value_text)} ${esc(f.unit)}</td>
              <td>${esc(f.ref_original_text || "Not provided")}</td>
              <td><span class="badge ${esc(f.status)}">${esc(f.status)}</span></td>
              <td>${f.previous_value != null ? `${esc(f.previous_value)} (${esc(f.previous_date)}) — ${esc(f.trend_label || "")}` : "Single observation"}</td>
            </tr>`
          )
          .join("")}
      </tbody></table>
    </div>
  `;
}

async function renderExplanations(el) {
  const reports = await apiFetch("/api/v1/explanations/reports");
  let detailHtml = "";
  let activeReportId = state.selectedReportId;
  if (reports.length > 0 && (!activeReportId || !reports.some((r) => r.report_id === activeReportId))) {
    activeReportId = reports[0].report_id;
    state.selectedReportId = activeReportId;
    state.selectedExplanationId = null;
  }

  let detail = null;
  if (activeReportId) {
    detail = await apiFetch(`/api/v1/explanations/reports/${activeReportId}`);
    const history = detail.explanation_history || [];
    let activeNote = detail.latest_explanation;
    if (state.selectedExplanationId && history.some((h) => h.id === state.selectedExplanationId)) {
      activeNote = await apiFetch(`/api/v1/reports/${activeReportId}/explanations/${state.selectedExplanationId}`);
    }
    detailHtml = `
      ${renderReportExplanationPanel(detail.report_id, detail.report_label, detail.is_excluded, activeNote, history)}
      ${renderReportFindingsSection("HIGH Findings", detail.high_findings)}
      ${renderReportFindingsSection("LOW Findings", detail.low_findings)}
      ${renderReportFindingsSection("Other / Unknown Findings", detail.other_findings)}
      ${renderReportFindingsSection("NORMAL Findings", detail.normal_findings)}
    `;
  }

  el.innerHTML = `
    <div class="page-header"><h1>AI Report Explanations</h1></div>
    <div class="alert info">Report-level explanations summarize your complete laboratory report and are grounded in verified values. Not a medical diagnosis.</div>
    <div class="panel">
      <h2>Lab Reports</h2>
      ${
        reports.length === 0
          ? `<p class="subtitle">Upload a digital laboratory PDF first to generate report-level analysis.</p>`
          : `<table><thead><tr><th>Report</th><th>Date</th><th>Tests</th><th>Abnormal</th><th>Status</th><th>Action</th></tr></thead><tbody>
              ${reports
                .map(
                  (r) => `<tr>
                    <td><strong>${esc(r.report_label)}</strong><br/><span class="stat-label">${esc(r.file_name)}</span></td>
                    <td>${esc(r.report_date)}</td>
                    <td>${r.verified_test_count}</td>
                    <td>${r.abnormal_count} (${r.high_count}H / ${r.low_count}L)</td>
                    <td>${r.has_explanation ? (r.latest_is_stale ? `<span class="badge stale">Stale</span>` : `<span class="badge NORMAL">Analyzed</span>`) : `<span class="badge UNKNOWN">Not analyzed</span>`}</td>
                    <td class="row-actions">
                      <button class="btn small secondary view-analysis-btn" data-id="${r.report_id}">View Report</button>
                      <button class="btn small primary gen-rep-btn" data-id="${r.report_id}" ${r.is_excluded || state.generatingReportId === r.report_id ? "disabled" : ""}>Analyze</button>
                    </td>
                  </tr>`
                )
                .join("")}
            </tbody></table>`
      }
    </div>
    ${detailHtml}
  `;

  el.querySelectorAll(".view-analysis-btn").forEach((btn) => {
    btn.onclick = async () => {
      state.selectedReportId = Number(btn.dataset.id);
      state.selectedExplanationId = null;
      await renderExplanations(el);
    };
  });
  bindReportExplanationActions(el, () => renderExplanations(el));
}

function buildTrendSvg(measurements) {
  const numeric = measurements.filter((m) => m.value_canonical !== null);
  if (numeric.length === 0) return "<p class='subtitle'>No numeric measurements to plot.</p>";
  const w = 680;
  const h = 220;
  const pad = 36;
  const vals = numeric.map((m) => m.value_canonical);
  numeric.forEach((m) => {
    if (m.ref_low_canonical !== null) vals.push(m.ref_low_canonical);
    if (m.ref_high_canonical !== null) vals.push(m.ref_high_canonical);
  });
  let minV = Math.min(...vals);
  let maxV = Math.max(...vals);
  if (minV === maxV) { minV -= 1; maxV += 1; }
  const xFor = (i) => numeric.length === 1 ? w / 2 : pad + (i / (numeric.length - 1)) * (w - 2 * pad);
  const yFor = (v) => h - pad - ((v - minV) / (maxV - minV)) * (h - 2 * pad);

  let refBand = "";
  const last = numeric[numeric.length - 1];
  if (last.ref_low_canonical !== null && last.ref_high_canonical !== null) {
    const yTop = yFor(last.ref_high_canonical);
    const yBot = yFor(last.ref_low_canonical);
    refBand = `<rect x="${pad}" y="${yTop}" width="${w - 2 * pad}" height="${Math.max(1, yBot - yTop)}" fill="#e7f6ec" opacity="0.7" />`;
  }
  const pts = numeric.map((m, i) => `${xFor(i)},${yFor(m.value_canonical)}`).join(" ");
  const dots = numeric
    .map((m, i) => `<circle cx="${xFor(i)}" cy="${yFor(m.value_canonical)}" r="4.5" fill="#1f5eff"><title>${esc(m.report_date)}: ${m.value_canonical} ${esc(m.unit)}</title></circle>`)
    .join("");
  return `<div class="chart-box"><svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Trend Chart">
    ${refBand}
    <polyline fill="none" stroke="#1f5eff" stroke-width="2" points="${pts}" />
    ${dots}
  </svg></div>`;
}

async function renderAnalytics(el) {
  const tests = await apiFetch("/api/v1/analytics/tests");
  if (tests.length === 0) {
    el.innerHTML = `<div class="page-header"><h1>Historical Analytics</h1></div><div class="panel">No verified test history available yet.</div>`;
    return;
  }
  const activeTest = state.selectedTestId && tests.some((t) => t.test_id === state.selectedTestId)
    ? state.selectedTestId
    : tests[0].test_id;
  state.selectedTestId = activeTest;
  const start = state.analyticsStart || "";
  const end = state.analyticsEnd || "";
  const params = new URLSearchParams();
  if (start) params.set("start_date", start);
  if (end) params.set("end_date", end);
  const qs = params.toString() ? `?${params.toString()}` : "";
  const data = await apiFetch(`/api/v1/analytics/tests/${encodeURIComponent(activeTest)}${qs}`);

  el.innerHTML = `
    <div class="page-header"><h1>Historical Analytics</h1></div>
    <div class="filter-bar">
      <label>Test
        <select id="an-test-select">
          ${tests.map((t) => `<option value="${esc(t.test_id)}" ${t.test_id === activeTest ? "selected" : ""}>${esc(t.test_name)}</option>`).join("")}
        </select>
      </label>
      <label>From<input type="date" id="an-start" value="${esc(start)}" /></label>
      <label>To<input type="date" id="an-end" value="${esc(end)}" /></label>
      <button class="btn secondary" id="an-apply-btn">Apply</button>
    </div>
    ${data.unit_mismatch ? `<div class="alert error">Incompatible measurement units detected (${esc(data.canonical_units_seen.join(", "))}). Units are not combined.</div>` : ""}
    ${data.missing_history ? `<div class="alert info">Fewer than 2 measurements in this range; historical comparison is unavailable.</div>` : ""}
    ${data.irregular_intervals ? `<div class="alert info">Irregular testing intervals detected between reports.</div>` : ""}
    ${
      data.comparison && data.comparison.comparable
        ? `<div class="grid-4">
            <div class="panel"><div class="stat-label">Previous (${esc(data.comparison.previous_date)})</div><div class="stat-value">${data.comparison.previous_value} ${esc(data.comparison.unit || "")}</div></div>
            <div class="panel"><div class="stat-label">Latest (${esc(data.comparison.latest_date)})</div><div class="stat-value">${data.comparison.latest_value} ${esc(data.comparison.unit || "")}</div></div>
            <div class="panel"><div class="stat-label">Difference</div><div class="stat-value">${data.comparison.absolute_difference > 0 ? "+" : ""}${data.comparison.absolute_difference}</div></div>
            <div class="panel"><div class="stat-label">Interval</div><div class="stat-value">${data.comparison.days_between} days</div></div>
          </div>`
        : ""
    }
    <div class="panel">
      <h2>Measurement Trend (Actual Extracted Values)</h2>
      ${data.unit_mismatch ? `<p class="subtitle">Chart omitted because units differ across measurements.</p>` : buildTrendSvg(data.measurements)}
      <p class="disclaimer-note">${esc(data.disclaimer)}</p>
    </div>
    <div class="panel">
      <h2>Historical Measurements</h2>
      <table><thead><tr><th>Date</th><th>Value</th><th>Unit</th><th>Reference</th><th>Status</th><th>Days Since Prior</th></tr></thead><tbody>
        ${data.measurements.map((m) => `<tr>
          <td>${esc(m.report_date)}</td>
          <td>${esc(m.value)}</td>
          <td>${esc(m.unit)}</td>
          <td>${esc(m.ref_original_text || "Not provided")}</td>
          <td><span class="badge ${esc(m.status)}">${esc(m.status)}</span></td>
          <td>${m.days_since_previous == null ? "—" : `${m.days_since_previous}d`}</td>
        </tr>`).join("")}
      </tbody></table>
    </div>
  `;
  document.getElementById("an-apply-btn").onclick = () => {
    state.selectedTestId = document.getElementById("an-test-select").value;
    state.analyticsStart = document.getElementById("an-start").value;
    state.analyticsEnd = document.getElementById("an-end").value;
    renderAnalytics(el);
  };
  document.getElementById("an-test-select").onchange = () => {
    state.selectedTestId = document.getElementById("an-test-select").value;
    renderAnalytics(el);
  };
}

async function renderHistory(el) {
  const reports = await apiFetch("/api/v1/explanations/reports");
  if (reports.length === 0) {
    el.innerHTML = `<div class="page-header"><h1>Explanation History</h1></div><div class="panel">No reports available yet.</div>`;
    return;
  }
  const activeId = state.selectedReportId && reports.some((r) => r.report_id === state.selectedReportId)
    ? state.selectedReportId
    : reports[0].report_id;
  state.selectedReportId = activeId;
  const activeMeta = reports.find((r) => r.report_id === activeId);
  const history = await apiFetch(`/api/v1/reports/${activeId}/explanations`);
  const latest = history.length > 0 ? history[0] : null;

  el.innerHTML = `
    <div class="page-header"><h1>Report Explanation History</h1></div>
    <div class="filter-bar">
      <label>Select Report
        <select id="hist-report-select">
          ${reports.map((r) => `<option value="${r.report_id}" ${r.report_id === activeId ? "selected" : ""}>${esc(r.report_label)} (${esc(r.report_date)})</option>`).join("")}
        </select>
      </label>
      ${latest && latest.is_stale && !activeMeta.is_excluded ? `<button class="btn primary" id="hist-regen-btn">Regenerate Stale Explanation</button>` : ""}
    </div>
    ${
      history.length === 0
        ? `<div class="panel"><p class="subtitle">No report-level explanations stored for ${esc(activeMeta.report_label)} yet.</p></div>`
        : history
            .map(
              (ex, idx) => `<div class="panel">
                <div class="page-header" style="margin-bottom:8px;">
                  <div>
                    <strong>${esc(ex.report_label)}</strong>
                    <span class="badge source">${esc(ex.source)}</span>
                    ${idx === 0 ? `<span class="badge NORMAL">Latest</span>` : `<span class="badge UNKNOWN">Historical v${history.length - idx}</span>`}
                    ${ex.is_stale ? `<span class="badge stale">Stale</span>` : ""}
                  </div>
                  <span class="stat-label">${esc(ex.created_at)}</span>
                </div>
                <pre style="white-space:pre-wrap;font-family:inherit;">${esc(ex.summary_text)}</pre>
              </div>`
            )
            .join("")
    }
  `;
  document.getElementById("hist-report-select").onchange = (e) => {
    state.selectedReportId = Number(e.target.value);
    renderHistory(el);
  };
  const regen = document.getElementById("hist-regen-btn");
  if (regen) {
    regen.onclick = async () => {
      if (state.generatingReportId === activeId) return;
      state.generatingReportId = activeId;
      regen.disabled = true;
      regen.textContent = "Regenerating...";
      try {
        await apiFetch(`/api/v1/reports/${activeId}/explanations/generate`, { method: "POST" });
        state.generatingReportId = null;
        showBanner("New report explanation version saved.", "success");
        await renderHistory(el);
      } catch (err) {
        state.generatingReportId = null;
        showBanner(err.message, "error");
        regen.disabled = false;
        regen.textContent = "Regenerate Stale Explanation";
      }
    };
  }
}

async function renderSettings(el) {
  const [me, health] = await Promise.all([
    apiFetch("/api/v1/auth/me"),
    apiFetch("/api/v1/health"),
  ]);
  el.innerHTML = `
    <div class="page-header"><h1>Settings &amp; Account</h1></div>
    <div class="panel">
      <h2>User Profile</h2>
      <p><strong>Name:</strong> ${esc(me.full_name)}</p>
      <p><strong>Email:</strong> ${esc(me.email)}</p>
      <p><strong>User ID:</strong> ${esc(me.id)}</p>
    </div>
    <div class="panel">
      <h2>Data Management</h2>
      <p class="subtitle">Resetting your LabBuddy data will permanently delete all your uploaded reports, extracted laboratory values, historical memory, AI explanations, and analysis history. This action cannot be undone.</p>
      <button type="button" id="open-reset-btn" class="btn danger">Reset All My Data</button>
      <form id="reset-data-form" class="stack hidden" style="margin-top:14px;">
        <div class="alert error">Resetting your LabBuddy data will permanently delete all your uploaded reports, extracted laboratory values, historical memory, AI explanations, and analysis history. This action cannot be undone.</div>
        <label style="flex-direction:row;align-items:center;gap:8px;">
          <input type="checkbox" id="reset-confirm-check" required />
          I understand this permanently deletes all my LabBuddy workspace data.
        </label>
        <label>Type <strong>DELETE MY DATA</strong> to confirm
          <input type="text" id="reset-phrase-input" required placeholder="DELETE MY DATA" autocomplete="off" />
        </label>
        <div class="row-actions">
          <button type="submit" id="confirm-reset-btn" class="btn danger">Permanently Delete All My Data</button>
          <button type="button" id="cancel-reset-btn" class="btn secondary">Cancel</button>
        </div>
      </form>
      <div id="reset-feedback" class="hidden" style="margin-top:12px;"></div>
    </div>
    <div class="panel">
      <h2>System Health</h2>
      <p><strong>Application:</strong> ${esc(health.app_name)} v${esc(health.version)} (${esc(health.status)})</p>
      <p><strong>Database:</strong> ${esc(health.database)}</p>
      <p><strong>AI Explanation Service:</strong> ${health.ai_configured ? "Configured" : "Fallback-only (API key not set)"}</p>
    </div>
  `;
  const openBtn = document.getElementById("open-reset-btn");
  const form = document.getElementById("reset-data-form");
  const cancelBtn = document.getElementById("cancel-reset-btn");
  const feedback = document.getElementById("reset-feedback");

  openBtn.onclick = () => {
    form.classList.remove("hidden");
    openBtn.classList.add("hidden");
  };
  cancelBtn.onclick = () => {
    form.classList.add("hidden");
    openBtn.classList.remove("hidden");
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    const confirmBtn = document.getElementById("confirm-reset-btn");
    confirmBtn.disabled = true;
    feedback.classList.add("hidden");
    try {
      await apiFetch("/api/v1/user/data", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          confirm: document.getElementById("reset-confirm-check").checked,
          confirmation_phrase: document.getElementById("reset-phrase-input").value,
        }),
      });
      state.selectedReportId = null;
      state.selectedTestId = null;
      feedback.className = "alert success";
      feedback.textContent = "All LabBuddy workspace data has been deleted. You can now upload new reports.";
      feedback.classList.remove("hidden");
      form.classList.add("hidden");
      openBtn.classList.remove("hidden");
    } catch (err) {
      feedback.className = "alert error";
      feedback.textContent = err.message;
      feedback.classList.remove("hidden");
    } finally {
      confirmBtn.disabled = false;
    }
  };
}

document.getElementById("tab-login").onclick = () => {
  document.getElementById("tab-login").classList.add("active");
  document.getElementById("tab-register").classList.remove("active");
  document.getElementById("login-form").classList.remove("hidden");
  document.getElementById("register-form").classList.add("hidden");
};

document.getElementById("tab-register").onclick = () => {
  document.getElementById("tab-register").classList.add("active");
  document.getElementById("tab-login").classList.remove("active");
  document.getElementById("register-form").classList.remove("hidden");
  document.getElementById("login-form").classList.add("hidden");
};

document.getElementById("login-form").onsubmit = async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("auth-error");
  errEl.classList.add("hidden");
  try {
    const data = await apiFetch("/api/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: document.getElementById("login-email").value,
        password: document.getElementById("login-password").value,
      }),
    });
    setSession(data.access_token, data.user);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
};

document.getElementById("register-form").onsubmit = async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("auth-error");
  errEl.classList.add("hidden");
  try {
    const data = await apiFetch("/api/v1/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        full_name: document.getElementById("reg-name").value,
        email: document.getElementById("reg-email").value,
        password: document.getElementById("reg-password").value,
      }),
    });
    setSession(data.access_token, data.user);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
};

document.getElementById("logout-btn").onclick = async () => {
  try {
    await apiFetch("/api/v1/auth/logout", { method: "POST" });
  } catch {
    // Clear local session regardless.
  }
  clearSession();
};

document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.onclick = () => switchView(btn.dataset.view);
});

(async function init() {
  if (!state.token) return;
  try {
    const user = await apiFetch("/api/v1/auth/me");
    setSession(state.token, user);
  } catch {
    clearSession();
  }
})();
