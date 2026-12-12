"use strict";

const PAGE_SIZE = 20;
const state = { token: "" };

const statusLine = document.getElementById("status");

function headers() {
  return { authorization: `Bearer ${state.token}` };
}

async function fetchJson(path) {
  const response = await fetch(path, { headers: headers() });
  if (!response.ok) {
    throw new Error(`${path} -> ${response.status}`);
  }
  return response.json();
}

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text === null || text === undefined || text === "" ? "—" : String(text);
  return td;
}

function row(values) {
  const tr = document.createElement("tr");
  values.forEach((value) => tr.appendChild(cell(value)));
  return tr;
}

function card(label, value) {
  const wrapper = document.createElement("div");
  wrapper.className = "card";
  const name = document.createElement("div");
  name.className = "muted";
  name.textContent = label;
  const shown = document.createElement("div");
  shown.className = "value";
  shown.textContent = value === null || value === undefined ? "未报告" : String(value);
  wrapper.append(name, shown);
  return wrapper;
}

function percent(value) {
  return value === null || value === undefined ? "未报告" : `${(value * 100).toFixed(1)}%`;
}

function renderSummary(summary) {
  const cards = [
    card("通话数", summary.samples.calls),
    card("任务完成率", percent(summary.completion_rate)),
    card("转人工率", percent(summary.transfer_rate)),
    card("回落率", percent(summary.fallback_rate)),
    card("字段准确率", percent(summary.field_accuracy)),
    card("工具 p50 / p95 (ms)", `${summary.tool_latency_ms.p50 ?? "未报告"} / ${summary.tool_latency_ms.p95 ?? "未报告"}`),
    card("首字 p50 / p95 (ms)", `${summary.first_audio_latency_ms.p50 ?? "未报告"} / ${summary.first_audio_latency_ms.p95 ?? "未报告"}`),
    card("成本中位数 (cents)", summary.cost_cents.median),
  ];
  const grid = document.getElementById("summary");
  grid.replaceChildren(...cards);

  document.getElementById("summary-meta").textContent =
    `运行时间 ${summary.generated_at} · 配置 ${summary.config_hash.slice(0, 12)} · ` +
    `工具样本 ${summary.tool_latency_ms.samples} · 首字样本 ${summary.first_audio_latency_ms.samples} · ` +
    `成本样本 ${summary.cost_cents.samples}`;

  const missing = document.getElementById("summary-missing");
  missing.textContent = summary.missing.length
    ? `缺失指标：${summary.missing.join("、")}`
    : "";

  const evalLine = document.getElementById("eval-status");
  if (summary.eval && summary.eval.run_id) {
    evalLine.textContent =
      `最近评测 ${summary.eval.run_id} · 通过 ${summary.eval.passed}/${summary.eval.cases}` +
      ` · 配置 ${(summary.eval.config_hash || "").slice(0, 12)}`;
  } else {
    evalLine.textContent = "尚无有效评测";
  }
}

function renderCalls(payload) {
  const body = document.getElementById("calls");
  body.replaceChildren(
    ...payload.items.map((call) =>
      row([call.vapi_call_id, call.caller_phone, call.caller_name, call.outcome, call.intent, call.started_at])
    )
  );
}

function renderCallbacks(payload) {
  const body = document.getElementById("callbacks");
  body.replaceChildren(
    ...payload.items.map((task) =>
      row([task.caller_name, task.caller_phone, task.reason, task.best_time, task.status])
    )
  );
}

function renderAlerts(payload) {
  const body = document.getElementById("alerts");
  body.replaceChildren(
    ...payload.items.map((alert) =>
      row([alert.type, alert.severity, alert.status, alert.dedup_key, alert.created_at])
    )
  );
}

async function load() {
  statusLine.textContent = "加载中…";
  try {
    const [summary, calls, callbacks, alerts] = await Promise.all([
      fetchJson("/api/dashboard/summary"),
      fetchJson(`/api/dashboard/calls?limit=${PAGE_SIZE}`),
      fetchJson(`/api/dashboard/callbacks?limit=${PAGE_SIZE}`),
      fetchJson(`/api/dashboard/alerts?limit=${PAGE_SIZE}`),
    ]);
    renderSummary(summary);
    renderCalls(calls);
    renderCallbacks(callbacks);
    renderAlerts(alerts);
    statusLine.textContent = `已连接 · 通话 ${calls.total} · 回呼 ${callbacks.total} · 告警 ${alerts.total}`;
  } catch (error) {
    statusLine.textContent = `加载失败：${error.message}（检查 token 或服务状态）`;
  }
}

document.getElementById("token-form").addEventListener("submit", (event) => {
  event.preventDefault();
  state.token = document.getElementById("token").value.trim();
  if (state.token) {
    load();
  }
});