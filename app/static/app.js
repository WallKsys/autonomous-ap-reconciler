"use strict";

const byId = (id) => document.getElementById(id);
const chat = byId("chat");
const status = byId("status");
const access = byId("access");
const composer = byId("composer");
const traces = byId("traces");
const restart = byId("restart");
const storageKey = "ap-web-token";
const traced = new Set();
const cards = new Map();
let token = "";
let sessionId = "";
let busy = false;

function saveToken(value) {
  token = value;
  try {
    if (value) localStorage.setItem(storageKey, value);
    else localStorage.removeItem(storageKey);
  } catch {
    // Storage can be disabled. The current page can still use the token in memory.
  }
}

const fragmentToken = new URLSearchParams(location.hash.slice(1)).get("token");
if (fragmentToken !== null) {
  history.replaceState(null, "", location.pathname + location.search);
  saveToken(fragmentToken);
} else {
  try {
    token = localStorage.getItem(storageKey) || "";
  } catch {
    // The access form remains available.
  }
}

async function api(path, body) {
  const headers = { Authorization: `Bearer ${token}` };
  const options = { headers };
  if (body !== undefined) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    if (response.status === 401) {
      saveToken("");
      sessionId = "";
      access.hidden = false;
      composer.hidden = true;
    }
    throw Object.assign(new Error("Request failed"), { status: response.status });
  }
  return response.json();
}

function showError(error) {
  if (!navigator.onLine || error instanceof TypeError) {
    status.textContent = "Offline — reconnect to use the assistant.";
  } else if (error.status === 401) {
    status.textContent = "Enter a valid access token.";
  } else if (error.status === 404) {
    status.textContent = "The requested session or invoice is unavailable.";
    restart.hidden = !token;
  } else if (error.status === 409) {
    status.textContent = "A request is already in progress.";
  } else {
    status.textContent = "The request could not be completed.";
  }
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

async function refreshBalance() {
  const rows = await api(`/api/balance?session_id=${encodeURIComponent(sessionId)}`);
  byId("balance").textContent = rows.map((row) =>
    `${row.currency} ${row.available} available · ${row.paid} paid`
  ).join(" | ");
}

function renderProposal(p) {
  const card = node("article", "", "proposal");
  const heading = document.createElement("p");
  heading.textContent = `${p.invoice_id} · ${p.vendor_name} · ${p.amount} ${p.currency}`;
  card.append(heading);
  if (p.kind === "UTILITY") {
    card.append(node("p", `Customer ${p.masked_customer_ref} · Due ${p.due_date_1}`));
    if (p.due_date_2) {
      card.append(node("p", `Second due date ${p.due_date_2} · ${p.amount_due_2} ${p.currency}`));
    }
  }
  const button = node("button", "Confirm payment");
  button.type = "button";
  button.addEventListener("click", () => perform(async () => {
    button.disabled = true;
    let reply;
    try {
      reply = await api("/api/confirm", { session_id: sessionId, invoice_id: p.invoice_id });
    } catch (error) {
      button.disabled = false;
      throw error;
    }
    renderReply(reply);
  }));
  card.append(button);
  return card;
}

function renderTrace(invoiceId) {
  if (traced.has(invoiceId)) return;
  traced.add(invoiceId);
  const button = node("button", `${invoiceId} trace`);
  button.type = "button";
  button.addEventListener("click", () => perform(async () => {
    const path = `/api/invoices/${encodeURIComponent(invoiceId)}/audit`;
    const audit = await api(`${path}?session_id=${encodeURIComponent(sessionId)}`);
    const lines = [`${audit.invoice_id} · ${audit.status}`];
    if (audit.origin) lines.push(`Origin: ${audit.origin.filename} · ${audit.origin.outcome}`);
    for (const run of audit.runs) {
      lines.push(`Run ${run.run_id}: ${run.steps} steps · ${run.final_tool ?? "—"}`);
    }
    if (audit.review_reasons.length) lines.push(`Review: ${audit.review_reasons.join(", ")}`);
    if (audit.payment) {
      lines.push(`Payment ${audit.payment.payment_id}: ${audit.payment.amount} to ${audit.payment.masked_destination}`);
    }
    byId("audit-content").textContent = lines.join("\n");
    byId("audit").showModal();
  }, false));
  traces.append(button);
  traces.hidden = false;
}

function renderReply(reply) {
  const bubble = node("div", reply.text, "bubble");
  for (const event of reply.tool_events) {
    const label = event.error_code === "CONFIRMATION_REQUIRED"
      ? "awaiting confirmation"
      : event.ok ? "✓" : `✗ ${event.error_code ?? ""}`;
    bubble.append(node("span", `${event.tool} ${label}`, "chip"));
  }
  if (reply.payment_result?.receipt) {
    const receipt = reply.payment_result.receipt;
    bubble.append(node("p", `Receipt ${receipt.payment_id}: ${receipt.amount} ${receipt.currency} to ${receipt.masked_destination}`));
  } else if (reply.payment_result) {
    bubble.append(node("p", `Core result: ${reply.payment_result.final_status}`));
  }
  chat.append(bubble);
  for (const proposal of reply.proposals) {
    cards.get(proposal.invoice_id)?.remove();
    const card = renderProposal(proposal);
    cards.set(proposal.invoice_id, card);
    chat.append(card);
    renderTrace(proposal.invoice_id);
  }
  for (const invoiceId of Object.values(reply.ingested)) renderTrace(invoiceId);
  bubble.scrollIntoView({ block: "end" });
}

async function perform(action, refresh = true) {
  if (busy) return;
  busy = true;
  status.textContent = "Working…";
  byId("send").disabled = true;
  try {
    await action();
    if (refresh && sessionId) await refreshBalance();
    status.textContent = "";
  } catch (error) {
    showError(error);
  } finally {
    busy = false;
    byId("send").disabled = false;
  }
}

function connect() {
  if (!token) {
    access.hidden = false;
    if (!navigator.onLine) status.textContent = "Offline — reconnect to use the assistant.";
    return;
  }
  perform(async () => {
    const result = await api("/api/session", {});
    sessionId = result.session_id;
    chat.replaceChildren();
    traces.replaceChildren();
    traced.clear();
    cards.clear();
    traces.hidden = true;
    access.hidden = true;
    restart.hidden = true;
    composer.hidden = false;
  });
}

function encodeAttachment(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",", 2)[1]);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}

access.addEventListener("submit", (event) => {
  event.preventDefault();
  if (busy) return;
  saveToken(byId("token").value.trim());
  byId("token").value = "";
  connect();
});

composer.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = byId("message").value;
  const file = byId("attachment").files[0];
  if (!text.trim() && !file) return;
  if (file?.size > 5000000) {
    status.textContent = "Choose a PDF of at most 5 MB.";
    return;
  }
  perform(async () => {
    const body = { session_id: sessionId, text };
    if (file) body.attachment_b64 = await encodeAttachment(file);
    const reply = await api("/api/chat", body);
    chat.append(node("div", [text, file?.name].filter(Boolean).join("\n"), "bubble user"));
    byId("message").value = "";
    byId("attachment").value = "";
    renderReply(reply);
    for (const invoiceId of text.match(/\bINV-\d{3}\b/g) || []) renderTrace(invoiceId);
  });
});

byId("close-audit").addEventListener("click", () => byId("audit").close());
restart.addEventListener("click", connect);
window.addEventListener("offline", () => {
  status.textContent = "Offline — reconnect to use the assistant.";
});
window.addEventListener("online", () => {
  if (sessionId) perform(refreshBalance, false);
  else connect();
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
connect();
