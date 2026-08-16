/* Appeals Console — plain ES modules-free JS, no build step, no CDN. */
"use strict";

const state = {
  session: null,
  appeals: [],
  selectedId: null,
  detail: null,
  pollTimer: null,
};

// --------------------------------------------------------------------------
// helpers
// --------------------------------------------------------------------------
const $ = (sel) => document.querySelector(sel);

function toast(message, kind = "") {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast " + kind;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (el.hidden = true), 5000);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: options.body instanceof FormData ? {} : { "Content-Type": "application/json" },
    ...options,
  });
  if (res.status === 204) return null;
  const text = await res.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = { detail: text };
  }
  if (!res.ok) {
    if (res.status === 401) showAuth();
    const detail = payload && payload.detail;
    throw new Error(
      typeof detail === "string" ? detail : "Request failed (" + res.status + ")"
    );
  }
  return payload;
}

// Everything user- or model-supplied goes through this before touching the DOM.
function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

const money = (n) =>
  n === null || n === undefined
    ? "—"
    : new Intl.NumberFormat(undefined, { style: "currency", currency: "USD" }).format(n);

const when = (iso) => (iso ? new Date(iso).toLocaleString() : "—");
const day = (iso) => (iso ? new Date(iso).toLocaleDateString() : "—");

/* Deadline pressure is the number a practice manager acts on, so it rides
   along in the list rather than hiding in the detail pane. */
function deadlineChip(a) {
  if (!a.appeal_deadline_at || ["submitted", "won", "partially_paid", "upheld", "no_response", "withdrawn"].includes(a.status)) {
    return "";
  }
  const d = a.days_to_deadline;
  const risk = a.deadline_risk || "unknown";
  if (risk === "comfortable" || risk === "unknown") return "";
  const label_ = d < 0 ? "OVERDUE " + Math.abs(d) + "d" : d + "d left";
  return ' <span class="chip ' + esc(risk) + '">' + esc(label_) + "</span>";
}
const label = (s) => String(s || "").replaceAll("_", " ");

// --------------------------------------------------------------------------
// auth
// --------------------------------------------------------------------------
function showAuth() {
  stopPolling();
  state.session = null;
  $("#auth-view").hidden = false;
  $("#app-view").hidden = true;
}

function showApp() {
  $("#auth-view").hidden = true;
  $("#app-view").hidden = false;
  const { user, clinic } = state.session;
  $("#whoami").textContent =
    user.full_name + " · " + label(user.role) + " · " + clinic.name;
  renderLicenseBanner();
  refreshAll();
  startPolling();
}

/* A clinician/admin with no license on file can review but not authorize.
   Surface the fix rather than leaving them stuck on a disabled button. */
function renderLicenseBanner() {
  const banner = $("#license-banner");
  const user = state.session.user;
  const needsLicense = !user.may_authorize && user.role !== "staff";
  banner.hidden = !needsLicense;
  if (!needsLicense) return;

  banner.innerHTML =
    '<div class="notice warn" style="margin:0">' +
    "<strong>Add your license number to authorize appeals.</strong> " +
    "Appeals can be drafted and reviewed now, but only an account with a license " +
    "on file can release one to a payer." +
    '<form id="license-form" class="row" style="margin-top:.6rem;align-items:flex-end">' +
    '<label style="flex:2">License number<input name="license_number" required /></label>' +
    '<label style="flex:1">State<input name="license_state" maxlength="2" placeholder="OR" /></label>' +
    '<button class="primary" type="submit" style="flex:0 0 auto">Save</button>' +
    "</form></div>";

  $("#license-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    try {
      state.session = await api("/api/auth/me", {
        method: "PATCH",
        body: JSON.stringify({
          license_number: form.get("license_number"),
          license_state: form.get("license_state") || null,
        }),
      });
      toast("License recorded — you can now authorize appeals", "ok");
      renderLicenseBanner();
      if (state.selectedId) loadDetail(state.selectedId);
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

document.querySelectorAll("[data-authtab]").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll("[data-authtab]").forEach((t) => t.classList.remove("active"));
    tab.classList.add("active");
    const isLogin = tab.dataset.authtab === "login";
    $("#login-form").hidden = !isLogin;
    $("#register-form").hidden = isLogin;
  });
});

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  const body = { email: form.get("email"), password: form.get("password") };
  const code = (form.get("mfa_code") || "").toString().trim();
  if (code) body.mfa_code = code;
  try {
    state.session = await api("/api/auth/login", { method: "POST", body: JSON.stringify(body) });
    showApp();
  } catch (err) {
    // The server asks for a second factor by 401 + this message; reveal the
    // field rather than treating it as a failed sign-in.
    if (/authenticator app|verification code/i.test(err.message)) {
      $("#mfa-field").hidden = false;
      $("#mfa-field").querySelector("input").focus();
      toast(err.message);
    } else {
      toast(err.message, "error");
    }
  }
});

$("#register-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  const body = {};
  form.forEach((value, key) => {
    if (String(value).trim()) body[key] = value;
  });
  try {
    state.session = await api("/api/auth/register", {
      method: "POST",
      body: JSON.stringify(body),
    });
    showApp();
  } catch (err) {
    toast(err.message, "error");
  }
});

$("#logout").addEventListener("click", async () => {
  try {
    await api("/api/auth/logout", { method: "POST" });
  } catch {
    /* signing out locally regardless */
  }
  showAuth();
});

// --------------------------------------------------------------------------
// data
// --------------------------------------------------------------------------
async function refreshAll() {
  await Promise.all([loadStats(), loadAppeals()]);
  if (state.selectedId) await loadDetail(state.selectedId, { silent: true });
}

async function loadStats() {
  try {
    const s = await api("/api/appeals/stats");
    const deadlinePressure = s.deadlines_expired + s.deadlines_critical;
    $("#stats").innerHTML = [
      ["Recovered", money(s.total_recovered)],
      ["Win rate", s.win_rate ? Math.round(s.win_rate * 100) + "%" : "—"],
      ["Awaiting review", s.awaiting_review],
      ["Awaiting payer", s.awaiting_outcome],
      ["Deadline risk", deadlinePressure ? deadlinePressure + " urgent" : "clear"],
      ["Open claim value", money(s.potential_recovery)],
      ["Quota remaining", s.quota_remaining + " / " + s.monthly_quota],
    ]
      .map(
        ([label_, value]) =>
          '<div class="stat"><div class="value">' +
          esc(value) +
          '</div><div class="label">' +
          esc(label_) +
          "</div></div>"
      )
      .join("");
  } catch (err) {
    /* stats are non-critical */
  }
}

async function loadAppeals() {
  const filter = $("#status-filter").value;
  const query = filter ? "?status_filter=" + encodeURIComponent(filter) : "";
  try {
    state.appeals = await api("/api/appeals" + query);
    renderList();
  } catch (err) {
    toast(err.message, "error");
  }
}

function renderList() {
  const list = $("#appeal-list");
  if (!state.appeals.length) {
    list.innerHTML = '<li class="muted" style="padding:.5rem">No appeals yet.</li>';
    return;
  }
  list.innerHTML = state.appeals
    .map((a) => {
      const active = a.id === state.selectedId ? " active" : "";
      const meta = [
        a.patient_label || "—",
        a.denial_code || "no code",
        a.recovered_amount != null ? "recovered " + money(a.recovered_amount) : money(a.billed_amount),
      ]
        .map(esc)
        .join(" · ");
      const deadline = deadlineChip(a);
      return (
        '<li class="appeal-item' + active + '" data-id="' + esc(a.id) + '">' +
        '<div class="line1"><span class="payer">' +
        esc(a.payer_name || "Unidentified payer") +
        '</span><span class="badge ' + esc(a.status) + '">' + esc(label(a.status)) + "</span></div>" +
        '<div class="meta">' + meta + "</div>" +
        '<div class="meta">' + esc(when(a.created_at)) + deadline + "</div>" +
        "</li>"
      );
    })
    .join("");

  list.querySelectorAll(".appeal-item").forEach((node) => {
    node.addEventListener("click", () => loadDetail(node.dataset.id));
  });
}

async function loadDetail(id, { silent = false } = {}) {
  try {
    const detail = await api("/api/appeals/" + encodeURIComponent(id));
    const editor = $("#letter-editor");
    // Don't clobber unsaved reviewer edits during background polling.
    const dirty =
      silent && editor && editor.value.trim() !== (state.detail?.draft_letter || "").trim();
    state.selectedId = id;
    const preservedText = dirty ? editor.value : null;
    state.detail = detail;
    renderDetail(preservedText);
    renderList();
  } catch (err) {
    if (!silent) toast(err.message, "error");
  }
}

// --------------------------------------------------------------------------
// detail rendering
// --------------------------------------------------------------------------
function renderDetail(preservedLetter) {
  const d = state.detail;
  if (!d) return;

  const isAuthorized = d.status === "authorized" || d.status === "submitted";
  const letterText = preservedLetter ?? (d.authorized_letter || d.draft_letter || "");
  const canAuthorize = state.session.user.may_authorize;

  const notices = [];
  if (d.pipeline_error) {
    notices.push(
      '<div class="notice ' +
        (d.status === "failed" ? "error" : "warn") +
        '">' +
        esc(d.pipeline_error) +
        "</div>"
    );
  }
  if (d.status === "needs_review" && d.draft_letter) {
    notices.push(
      '<div class="notice info"><strong>Draft only.</strong> This letter has not been ' +
        "reviewed. A licensed clinician must authorize it before it can be filed.</div>"
    );
  }
  if (isAuthorized) {
    notices.push(
      '<div class="notice ok"><strong>Authorized</strong> by ' +
        esc(d.authorized_by_name || "—") +
        " on " +
        esc(when(d.authorized_at)) +
        (d.submitted_at
          ? ". Submitted " + esc(when(d.submitted_at)) + " (ref " + esc(d.submission_reference) + ")."
          : ".") +
        "</div>"
    );
  }
  if (d.status === "rejected") {
    notices.push(
      '<div class="notice error"><strong>Rejected:</strong> ' + esc(d.rejected_reason) + "</div>"
    );
  }
  if (d.status === "processing" || d.status === "uploaded") {
    notices.push('<div class="notice info">Agents are working on this appeal…</div>');
  }
  if (d.appeal_deadline_at && !["submitted", "won", "partially_paid", "upheld", "no_response", "withdrawn"].includes(d.status)) {
    const risk = d.deadline_risk;
    const kind = risk === "expired" ? "error" : risk === "critical" ? "warn" : "info";
    notices.push(
      '<div class="notice ' + kind + '"><strong>Filing deadline ' +
        esc(day(d.appeal_deadline_at)) + "</strong> — " +
        (d.days_to_deadline < 0
          ? "passed " + Math.abs(d.days_to_deadline) + " day(s) ago."
          : d.days_to_deadline + " day(s) remaining.") +
        (d.deadline_basis ? '<div class="muted" style="margin-top:.3rem">' + esc(d.deadline_basis) + "</div>" : "") +
        "</div>"
    );
  }
  if (d.recovered_amount != null) {
    notices.push(
      '<div class="notice ok"><strong>Outcome: ' + esc(label(d.status)) + "</strong> — recovered " +
        esc(money(d.recovered_amount)) +
        (d.payer_decision_date ? " on " + esc(day(d.payer_decision_date)) : "") + "</div>"
    );
  }
  if (d.is_duplicate) {
    notices.push('<div class="notice warn">Duplicate of an earlier upload — not processed again.</div>');
  }

  const actions = [];
  if (d.status === "needs_review" && d.draft_letter && canAuthorize) {
    actions.push('<button class="primary" id="btn-authorize">Review &amp; authorize</button>');
  }
  if (d.status === "needs_review" && d.draft_letter && !canAuthorize) {
    actions.push(
      '<button class="primary" disabled title="Requires a clinician or admin account with a license number on file">Authorize</button>'
    );
  }
  if (d.status === "authorized") {
    actions.push('<button class="primary" id="btn-submit">Mark submitted</button>');
  }
  if (d.status === "submitted") {
    // The single most valuable click in the product: it closes the loop.
    actions.push('<button class="primary" id="btn-outcome">Record outcome</button>');
  }
  if (isAuthorized) {
    const link = (href, text) =>
      '<a class="ghost" style="text-decoration:none;padding:.5rem .9rem;border:1px solid var(--border);border-radius:6px" href="' +
      href + '">' + text + "</a>";
    actions.push(link("/api/appeals/" + encodeURIComponent(d.id) + "/letter.pdf", "Download PDF"));
    actions.push(link("/api/appeals/" + encodeURIComponent(d.id) + "/letter.txt", "Plain text"));
  }
  if (!["submitted", "authorized"].includes(d.status)) {
    actions.push('<button class="ghost" id="btn-regenerate">Redraft</button>');
  }
  if (!["submitted", "rejected"].includes(d.status)) {
    actions.push('<button class="danger" id="btn-reject">Reject</button>');
  }

  $("#detail").innerHTML =
    '<div class="detail-header">' +
    "<div><h2>" +
    esc(d.payer_name || "Unidentified payer") +
    ' <span class="badge ' + esc(d.status) + '">' + esc(label(d.status)) + "</span></h2>" +
    '<div class="muted">Claim ' +
    esc(d.extraction?.claim_number || "—") +
    " · Patient " +
    esc(d.patient_label || "—") +
    " · " +
    esc(money(d.billed_amount)) +
    "</div></div>" +
    '<div class="actions">' + actions.join("") + "</div>" +
    "</div>" +
    notices.join("") +
    renderExtraction(d) +
    renderAudit(d) +
    renderCitations(d) +
    '<div class="split">' +
    '<div class="pane"><h3>Denial letter <span class="muted">' +
    esc(d.document?.extraction_method || "") +
    "</span></h3>" +
    '<pre class="source-text">' +
    esc(d.document?.text_preview || "No source text available.") +
    "</pre></div>" +
    '<div class="pane"><h3>Appeal letter <span class="muted">' +
    esc(isAuthorized ? "authorized — read only" : d.draft_model || "") +
    "</span></h3>" +
    '<textarea class="letter-editor" id="letter-editor"' +
    (isAuthorized ? " readonly" : "") +
    ">" +
    esc(letterText) +
    "</textarea></div>" +
    "</div>";

  bindDetailActions();
}

function renderExtraction(d) {
  if (!d.extraction) return "";
  const e = d.extraction;
  const rows = [
    ["Payer", e.payer_name],
    ["Plan type", label(e.plan_type)],
    ["Claim #", e.claim_number],
    ["Member ID", e.member_id],
    ["Patient", e.patient_name],
    ["Denial date", e.denial_date],
    ["Denial codes", (e.denial_codes || []).join(", ")],
    ["Category", label(e.denial_category)],
    ["Diagnoses", (e.diagnosis_codes || []).join(", ")],
    ["Billed", money(e.total_billed_amount)],
    ["Appeal deadline", e.appeal_deadline || (e.appeal_deadline_days ? e.appeal_deadline_days + " days" : null)],
    ["Confidence", e.confidence != null ? Math.round(e.confidence * 100) + "%" : null],
  ].filter(([, v]) => v !== null && v !== undefined && v !== "");

  const reason = e.denial_reason_verbatim
    ? '<p style="margin:.75rem 0 0"><em>“' + esc(e.denial_reason_verbatim) + "”</em></p>"
    : "";

  return (
    '<details class="card-section" open><summary>Extracted claim data</summary>' +
    '<dl class="kv" style="margin-top:.75rem">' +
    rows.map(([k, v]) => "<dt>" + esc(k) + "</dt><dd>" + esc(v) + "</dd>").join("") +
    "</dl>" +
    reason +
    "</details>"
  );
}

function renderAudit(d) {
  const a = d.audit_findings;
  if (!a) return "";
  const findings = (a.missing_items || [])
    .map(
      (m) =>
        '<li class="finding ' +
        esc(m.severity) +
        '"><span class="field">' +
        esc(m.field) +
        "</span> — " +
        esc(m.why_it_matters) +
        '<br /><span class="muted">' +
        esc(m.how_to_resolve) +
        "</span></li>"
    )
    .join("");
  const args = (a.strongest_arguments || [])
    .map((s) => "<li>" + esc(s) + "</li>")
    .join("");
  const evidence = (a.evidence_to_attach || [])
    .map((s) => "<li>" + esc(s) + "</li>")
    .join("");

  return (
    '<details class="card-section" open><summary>Appeal review</summary>' +
    '<p style="margin:.5rem 0">' + esc(a.summary || "") + "</p>" +
    '<div class="muted">Recommended level: ' +
    esc(label(a.recommended_appeal_level)) +
    " · Deadline risk: " +
    esc(a.deadline_risk) +
    "</div>" +
    (findings ? "<h3 style='margin-top:.9rem'>Gaps</h3><ul class='findings'>" + findings + "</ul>" : "") +
    (args ? "<h3 style='margin-top:.9rem'>Arguments</h3><ul>" + args + "</ul>" : "") +
    (evidence ? "<h3 style='margin-top:.9rem'>Attach</h3><ul>" + evidence + "</ul>" : "") +
    "</details>"
  );
}

function renderCitations(d) {
  if (!d.citations || !d.citations.length) return "";
  return (
    '<details class="card-section"><summary>Retrieved authority (' +
    d.citations.length +
    ")</summary><ul class='citations'>" +
    d.citations
      .map(
        (c) =>
          '<li><span class="cite">' +
          esc(c.citation) +
          "</span> — " +
          esc(c.title) +
          ' <span class="muted">(score ' +
          esc(c.score) +
          ")</span></li>"
      )
      .join("") +
    "</ul></details>"
  );
}

// --------------------------------------------------------------------------
// actions
// --------------------------------------------------------------------------
function bindDetailActions() {
  const d = state.detail;

  $("#btn-authorize")?.addEventListener("click", openAuthorizeModal);

  $("#btn-regenerate")?.addEventListener("click", async () => {
    try {
      await api("/api/appeals/" + encodeURIComponent(d.id) + "/regenerate", {
        method: "POST",
        body: JSON.stringify({ clinical_summary: null }),
      });
      toast("Redrafting…");
      refreshAll();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btn-reject")?.addEventListener("click", async () => {
    const reason = prompt("Why is this draft being rejected?");
    if (!reason || !reason.trim()) return;
    try {
      await api("/api/appeals/" + encodeURIComponent(d.id) + "/reject", {
        method: "POST",
        body: JSON.stringify({ reason: reason.trim() }),
      });
      toast("Rejected", "ok");
      refreshAll();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#btn-outcome")?.addEventListener("click", openOutcomeModal);

  $("#btn-submit")?.addEventListener("click", async () => {
    try {
      await api("/api/appeals/" + encodeURIComponent(d.id) + "/submit", {
        method: "POST",
        body: JSON.stringify({ channel: "download" }),
      });
      toast("Marked as submitted", "ok");
      refreshAll();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

function openOutcomeModal() {
  const modal = $("#outcome-modal");
  const form = $("#outcome-form");
  form.reset();
  modal.hidden = false;

  const amount = form.querySelector('[name="recovered_amount"]');
  const status = form.querySelector('[name="status"]');
  const syncAmount = () => {
    const needsAmount = ["won", "partially_paid"].includes(status.value);
    amount.disabled = !needsAmount;
    amount.required = needsAmount;
    amount.parentElement.style.opacity = needsAmount ? "1" : "0.5";
  };
  status.onchange = syncAmount;
  syncAmount();

  $("#outcome-cancel").onclick = () => (modal.hidden = true);
  form.onsubmit = async (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const body = { status: data.get("status") };
    const raw = data.get("recovered_amount");
    if (raw !== null && String(raw).trim() !== "") body.recovered_amount = Number(raw);
    const notes = (data.get("notes") || "").toString().trim();
    if (notes) body.notes = notes;
    try {
      await api("/api/appeals/" + encodeURIComponent(state.detail.id) + "/outcome", {
        method: "POST",
        body: JSON.stringify(body),
      });
      modal.hidden = true;
      toast("Outcome recorded", "ok");
      refreshAll();
    } catch (err) {
      toast(err.message, "error");
    }
  };
}

const ATTESTATION =
  "I am a licensed clinician or authorized administrator of this practice. I have " +
  "reviewed this appeal letter in full, I confirm the clinical and factual statements " +
  "it contains are accurate to the best of my knowledge, and I authorize it for " +
  "submission to the payer.";

function openAuthorizeModal() {
  const editor = $("#letter-editor");
  const modal = $("#authorize-modal");
  const box = $("#attest-box");
  const confirm = $("#authorize-confirm");
  const warning = $("#authorize-warning");

  $("#attest-text").textContent = ATTESTATION;
  box.checked = false;
  confirm.disabled = true;

  const edited = editor.value.trim() !== (state.detail.draft_letter || "").trim();
  warning.hidden = !edited;
  if (edited) warning.textContent = "You have edited the draft. Your edited text is what will be authorized.";

  modal.hidden = false;

  box.onchange = () => (confirm.disabled = !box.checked);
  $("#authorize-cancel").onclick = () => (modal.hidden = true);
  confirm.onclick = async () => {
    confirm.disabled = true;
    try {
      await api("/api/appeals/" + encodeURIComponent(state.detail.id) + "/authorize", {
        method: "POST",
        body: JSON.stringify({ letter: editor.value, attestation: true }),
      });
      modal.hidden = true;
      toast("Appeal authorized", "ok");
      refreshAll();
    } catch (err) {
      toast(err.message, "error");
      confirm.disabled = false;
    }
  };
}

$("#upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const data = new FormData(form);
  if (!data.get("clinical_summary")) data.delete("clinical_summary");
  const button = form.querySelector("button");
  button.disabled = true;
  button.textContent = "Uploading…";
  try {
    const appeal = await api("/api/appeals", { method: "POST", body: data });
    form.reset();
    toast("Uploaded — agents are drafting the appeal", "ok");
    state.selectedId = appeal.id;
    await refreshAll();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = "Upload & draft appeal";
  }
});

$("#batch-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const data = new FormData();
  for (const file of form.querySelector('input[type="file"]').files) {
    data.append("files", file);
  }
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const result = await api("/api/appeals/batch", { method: "POST", body: data });
    toast(
      result.created.length + " queued, " + result.duplicates.length +
        " duplicate, " + result.failed.length + " failed",
      result.failed.length ? "" : "ok"
    );
    form.reset();
    refreshAll();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#remittance-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  const data = new FormData(form);
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const result = await api("/api/appeals/remittance", { method: "POST", body: data });
    toast(
      result.denials_found + " denial(s) found, " + result.appeals_created + " appeal(s) opened",
      "ok"
    );
    form.reset();
    refreshAll();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    button.disabled = false;
  }
});

$("#status-filter").addEventListener("change", loadAppeals);

// --------------------------------------------------------------------------
// polling — the pipeline runs in the background
// --------------------------------------------------------------------------
function startPolling() {
  stopPolling();
  state.pollTimer = setInterval(() => {
    const busy = state.appeals.some((a) => a.status === "processing" || a.status === "uploaded");
    if (busy) refreshAll();
  }, 4000);
}

function stopPolling() {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = null;
}

// --------------------------------------------------------------------------
// boot
// --------------------------------------------------------------------------
(async function boot() {
  try {
    state.session = await api("/api/auth/me");
    showApp();
  } catch {
    showAuth();
  }
})();
