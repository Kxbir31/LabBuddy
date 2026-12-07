"use strict";

const state = {
  token: sessionStorage.getItem("labbuddy_token") || null,
  user: null,
  currentView: "dashboard",
  selectedReportId: null,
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

async function renderDashboard(el) {
  const data = await apiFetch("/api/v1/analytics/dashboard");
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
    <div class="panel">
      <h2>Latest Abnormal Results</h2>
      ${
        data.latest_abnormal_results.length === 0
          ? `<p class="subtitle">No abnormal results recorded in active reports.</p>`
          : `<table><thead><tr><th>Test</th><th>Value</th><th>Reference</th><th>Status</th><th>Date</th></tr></thead><tbody>
              ${data.latest_abnormal_results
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
    const fileInput = document.getElementById("pdf-file");
    const dateInput = document.getElementById("pdf-date");
    const btn = document.getElementById("upload-submit");
    const out = document.getElementById("upload-result");
    if (!fileInput.files.length) return;

    const formData = new FormData();
    formData.append("file", fileInput.files[0]);
    if (dateInput.value) formData.append("report_date", dateInput.value);

    btn.disabled = true;
    btn.textContent = "Processing...";
    out.classList.add("hidden");
    try {
      const res = await apiFetch("/api/v1/reports/upload", { method: "POST", body: formData });
      state.selectedReportId = res.report.id;
      out.className = "alert success";
      out.innerHTML = `Processed <strong>${esc(res.report.file_name)}</strong> (${res.extracted_count} results extracted).
        <button class="btn small secondary" id="view-uploaded-btn">View Results</button>`;
      out.classList.remove("hidden");
      document.getElementById("view-uploaded-btn").onclick = () => switchView("results");
    } catch (err) {
      out.className = "alert error";
      out.textContent = err.message;
      out.classList.remove("hidden");
    } finally {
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

async function renderResults(el) {
  const list = await apiFetch("/api/v1/reports?page=1&page_size=50");
  if (list.items.length === 0) {
    el.innerHTML = `<div class="page-header"><h1>Laboratory Results</h1></div><div class="panel">Upload a report first to inspect extracted results.</div>`;
    return;
  }
  const activeId = state.selectedReportId && list.items.some((r) => r.id === state.selectedReportId)
    ? state.selectedReportId
    : list.items[0].id;
  state.selectedReportId = activeId;
  const detail = await apiFetch(`/api/v1/reports/${activeId}`);

  el.innerHTML = `
    <div class="page-header"><h1>Laboratory Results</h1></div>
    <div class="filter-bar">
      <label>Select Report
        <select id="result-report-select">
          ${list.items.map((r) => `<option value="${r.id}" ${r.id === activeId ? "selected" : ""}>${esc(r.report_date)} — ${esc(r.file_name)}</option>`).join("")}
        </select>
      </label>
    </div>
    <div class="panel">
      <h2>Original Extracted Measurements (${detail.report.report_date})</h2>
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
    <div class="panel">
      <h2>Linked AI Explanations</h2>
      ${
        detail.explanations.length === 0
          ? `<p class="subtitle">No explanations generated for this report yet.</p>`
          : detail.explanations
              .map(
                (ex) => `<div style="margin-bottom:12px;">
                  <strong>${esc(ex.test_id)}</strong>
                  <span class="badge source">${esc(ex.source)}</span>
                  ${ex.is_stale ? `<span class="badge stale">Stale</span>` : ""}
                  <p>${esc(ex.narrative)}</p>
                </div>`
              )
              .join("")
      }
    </div>
  `;
  document.getElementById("result-report-select").onchange = (e) => {
    state.selectedReportId = Number(e.target.value);
    renderResults(el);
  };
}

async function renderExplanations(el) {
  const [tests, existing] = await Promise.all([
    apiFetch("/api/v1/analytics/tests"),
    apiFetch("/api/v1/explanations?page=1&page_size=25"),
  ]);
  el.innerHTML = `
    <div class="page-header"><h1>AI Explanations</h1></div>
    <div class="panel">
      <div class="alert info">Explanations are informational only and strictly grounded in your verified lab values. Not a medical diagnosis.</div>
      ${
        tests.length === 0
          ? `<p class="subtitle">Upload a report with verified tests to generate explanations.</p>`
          : `<form id="gen-exp-form" class="filter-bar">
              <label>Test
                <select id="exp-test-select">
                  <option value="">All Tracked Tests</option>
                  ${tests.map((t) => `<option value="${esc(t.test_id)}">${esc(t.test_name)}</option>`).join("")}
                </select>
              </label>
              <button type="submit" id="gen-exp-btn" class="btn primary">Generate Explanations</button>
            </form>`
      }
    </div>
    <div id="exp-list">
      ${
        existing.items.length === 0
          ? `<div class="panel"><p class="subtitle">No explanations generated yet.</p></div>`
          : existing.items.map(renderExplanationCard).join("")
      }
    </div>
  `;
  const form = document.getElementById("gen-exp-form");
  if (form) {
    form.onsubmit = async (e) => {
      e.preventDefault();
      const btn = document.getElementById("gen-exp-btn");
      const val = document.getElementById("exp-test-select").value;
      btn.disabled = true;
      btn.textContent = "Generating...";
      try {
        await apiFetch("/api/v1/explanations/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ test_ids: val ? [val] : null }),
        });
        showBanner("Explanations generated and validated.", "success");
        await renderExplanations(el);
      } catch (err) {
        showBanner(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "Generate Explanations";
      }
    };
  }
  bindRegenerateButtons(el, () => renderExplanations(el));
}

function renderExplanationCard(ex) {
  return `
    <div class="panel">
      <div class="page-header" style="margin-bottom:8px;">
        <div>
          <strong>${esc(ex.test_name)}</strong>
          <span class="badge source">${esc(ex.source)}</span>
          ${ex.is_stale ? `<span class="badge stale">Stale</span>` : ""}
        </div>
        ${ex.is_stale ? `<button class="btn small secondary regen-btn" data-test="${esc(ex.test_id)}">Regenerate</button>` : ""}
      </div>
      <p>${esc(ex.narrative)}</p>
      <div class="stat-label">
        Report Dates: ${esc((ex.report_dates || []).join(", ") || "—")} |
        Status: ${esc(ex.validation_status)} |
        Generated: ${esc(ex.created_at)}
      </div>
      ${ex.warnings && ex.warnings.length ? `<div class="alert info" style="margin-top:8px;">Warnings: ${esc(ex.warnings.map((w) => w.message).join("; "))}</div>` : ""}
    </div>
  `;
}

function bindRegenerateButtons(el, onDone) {
  el.querySelectorAll(".regen-btn").forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = "Regenerating...";
      try {
        await apiFetch("/api/v1/explanations/generate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ test_ids: [btn.dataset.test] }),
        });
        await onDone();
      } catch (err) {
        showBanner(err.message, "error");
      }
    };
  });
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
  const tests = await apiFetch("/api/v1/analytics/tests");
  if (tests.length === 0) {
    el.innerHTML = `<div class="page-header"><h1>Explanation History</h1></div><div class="panel">No tracked tests available.</div>`;
    return;
  }
  const activeTest = state.selectedTestId && tests.some((t) => t.test_id === state.selectedTestId)
    ? state.selectedTestId
    : tests[0].test_id;
  state.selectedTestId = activeTest;
  const hist = await apiFetch(`/api/v1/explanations/test/${encodeURIComponent(activeTest)}`);
  el.innerHTML = `
    <div class="page-header"><h1>Explanation History</h1></div>
    <div class="filter-bar">
      <label>Test
        <select id="hist-test-select">
          ${tests.map((t) => `<option value="${esc(t.test_id)}" ${t.test_id === activeTest ? "selected" : ""}>${esc(t.test_name)}</option>`).join("")}
        </select>
      </label>
      ${hist.latest_is_stale ? `<button class="btn primary regen-btn" data-test="${esc(activeTest)}">Regenerate Stale Explanation</button>` : ""}
    </div>
    ${
      hist.items.length === 0
        ? `<div class="panel"><p class="subtitle">No historical explanations stored for this test yet.</p></div>`
        : hist.items.map(renderExplanationCard).join("")
    }
  `;
  document.getElementById("hist-test-select").onchange = (e) => {
    state.selectedTestId = e.target.value;
    renderHistory(el);
  };
  bindRegenerateButtons(el, () => renderHistory(el));
}

async function renderSettings(el) {
  const [me, health] = await Promise.all([
    apiFetch("/api/v1/auth/me"),
    apiFetch("/api/v1/health"),
  ]);
  el.innerHTML = `
    <div class="page-header"><h1>Settings &amp; Account</h1></div>
    <div class="panel">
      <h2>Account</h2>
      <p><strong>Name:</strong> ${esc(me.full_name)}</p>
      <p><strong>Email:</strong> ${esc(me.email)}</p>
      <p><strong>User ID:</strong> ${esc(me.id)}</p>
    </div>
    <div class="panel">
      <h2>System Health</h2>
      <p><strong>Application:</strong> ${esc(health.app_name)} v${esc(health.version)} (${esc(health.status)})</p>
      <p><strong>Database:</strong> ${esc(health.database)}</p>
      <p><strong>AI Explanation Service:</strong> ${health.ai_configured ? "Configured" : "Fallback-only (API key not set)"}</p>
    </div>
  `;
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
