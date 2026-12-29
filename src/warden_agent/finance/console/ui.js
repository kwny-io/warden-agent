// Shared display and transport. The user's key is never persisted in the browser.
export const $ = (selector, root = document) => root.querySelector(selector);
export const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (ch) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[
        ch
      ])
  );
export const state = {
  page: "home",
  start: "2026-04",
  end: "2026-09",
  profile: {},
  query: "",
  pageNo: 1,
  chart: "revenue",
  roles: { maker: "制单人", reviewer: "复核人", auditor: "审计员" },
};
export const allowed = (action) => state.profile.permissions?.includes(action);
export const today = () =>
  state.end +
  "-" +
  new Date(+state.end.slice(0, 4), +state.end.slice(5), 0).getDate();
export const money = (v, prefix = false) =>
  v == null
    ? "—"
    : (prefix ? "¥ " : "") +
      (v / 100).toLocaleString("zh-CN", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });
export const amt = (v) => `<span class="num">${money(v)}</span>`;
export const json = (data) => esc(JSON.stringify(data, null, 2));
const glyphs = {
  home: "M3 3h7v8H3zM14 3h7v5h-7zM3 15h7v6H3zM14 12h7v9h-7z",
  data: "M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0M4 6v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0",
  ledger: "M5 21V4a1 1 0 0 1 1-1h13v18H5Zm0-4h14M9 8h6M9 12h4",
  salary: "M2 7h20v13H2zM5 7l12-4 1 4M22 11h-6a2.5 2.5 0 0 0 0 5h6M17 13.5h.1",
  trade: "M3 7h17l-4-4m5 14H4l4 4",
  asset: "M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5m-9 5v10M8 4l9 5",
  cost: "M4 3h16v18H4zM8 7h8M8 12h1m6 0h1m-8 5h1m6 0h1",
  budget: "M21 12a9 9 0 1 1-9-9m0 0v9h9a9 9 0 0 0-9-9Z",
  forecast: "M3 4v16h18M6 15l5-6 3 3 7-8m-5 0h5v5",
  audit: "M12 2 4 5v6q0 7 8 11 8-4 8-11V5ZM8.5 11.5l2.5 2.5 4.5-5",
  risk: "M10 4q2-3 4 0l8 14q1 2-2 2H4q-3 0-2-2ZM12 9v4m0 3v.2",
  approval: "M9 5H5v16h14V5h-4M9 3h6v4H9zM8 14l3 3 5-6",
  rules:
    "M3 6h4m4 0h10M3 18h9m4 0h5M7 4h4v4H7zM12 16h4v4h-4zM3 12h12m4 0h2M15 10h4v4h-4z",
  models:
    "M6 5h12v14H6zM10 9h4v6h-4zM9 2v3m6-3v3M9 19v3m6-3v3M3 9h3m-3 6h3m12-6h3m-3 6h3",
  reports: "M5 2h10l4 4v16H5zM14 2v6h5M9 17v-3m3 3v-6m3 6v-4",
  ops: "M3 3h18v7H3zM3 14h18v7H3zM7 6.5h1m-1 11h1",
  settings:
    "M12 2l3 2 4 .5L20 8l2 4-2 3-1 4-4 1-3 2-3-2-4-1-1-4-2-3 2-4 1-3.5L9 4ZM8 12a4 4 0 1 0 8 0 4 4 0 1 0-8 0",
  search: "M17 17l5 5M3 10.5a7.5 7.5 0 1 0 15 0 7.5 7.5 0 1 0-15 0",
  bell: "M4 17c4-5 0-13 8-13s4 8 8 13H4ZM10 20q2 3 4 0M12 2v2",
  calendar: "M3 5h18v16H3zM7 3v4m10-4v4M3 10h18M7 14h2m4 0h2m-8 3h2",
  plus: "M12 5v14M5 12h14",
  close: "M5 5l14 14M5 19 19 5",
  next: "M9 5l7 7-7 7",
  down: "M6 9l6 6 6-6",
  menu: "M3 5h18M3 12h18M3 19h18",
  arrow: "M3 12h17m-6-6 6 6-6 6",
  up: "M5 18 18 5M6 5h12v12",
  refresh:
    "M21 10a9 9 0 0 0-16-4L3 9m0-6v6h6m-6 5a9 9 0 0 0 16 4l2-3m0 6v-6h-6",
  bank: "M2 9l10-6 10 6H2Zm4 4v5m6-5v5m6-5v5M3 21h18",
  company: "M4 21V3h11v18m0-12h5v12M2 21h20M8 7h3M8 11h3m-3 4h3",
  stock: "M3 21V8l9-5 9 5v13M7 21V11h10v10M7 15h10M7 19h10",
  cases: "M3 6h7l2 2h9v12H3zM8 13h8m-8 3h5",
  logout: "M10 4H4v16h6m-1-8h12m-5-5 5 5-5 5",
  check: "M4 12l5 5 11-11",
  upload: "M3 15v6h18v-6M12 3v13m-6-7 6-6 6 6",
  download: "M3 15v6h18v-6M12 3v13m-6-6 6 6 6-6",
  time: "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 7v5l4 2",
  income: "M3 7h18v12H3zM9 13a3 3 0 1 0 6 0 3 3 0 1 0-6 0M6 13h.3M18 13h.3",
};
export const icon = (i, size = 18) =>
  `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.7" aria-hidden="true"><path d="${
    glyphs[i] || glyphs.data
  }"/></svg>`;
export const logo = `<div class="brand"><svg width="31" height="31" viewBox="0 0 32 32" aria-hidden="true"><path fill="#6ce3cb" d="M0 5h7l6 18-4 5zM14 5h6l5 15-4 8z"/><path fill="#79a4ff" d="M14 5h6l-8 23H9l-2-6zM26 5h6l-8 23h-3l-2-6z"/></svg>Warden</div>`;
export const titles = {
  home: "经营驾驶舱",
  data: "财务数据中心",
  ledger: "会计核算",
  salary: "工资管理",
  asset: "固定资产",
  trade: "应收应付",
  stock: "分仓库存",
  cost: "成本核算",
  budget: "预算管理",
  bank: "资金对账",
  forecast: "现金流预测",
  reports: "报表中心",
  approval: "审批工作台",
  audit: "智能审计",
  risk: "风险预警",
  cases: "整改工单",
  rules: "规则中心",
  models: "模型管理",
  ops: "备份与容灾",
  settings: "系统管理",
};
export const groups = [
  ["工作空间", "home", "data", "approval"],
  [
    "财务核算",
    "ledger",
    "trade",
    "asset",
    "salary",
    "stock",
    "cost",
    "budget",
    "bank",
  ],
  [
    "分析与审计",
    "reports",
    "forecast",
    "audit",
    "risk",
    "cases",
    "rules",
    "models",
  ],
  ["系统", "ops", "settings"],
];
export const visible = (page) =>
  allowed(
    {
      approval: "pending",
      salary: "salary",
      audit: "monitor",
      risk: "monitor",
      bank: "bank-register",
      ops: "operations",
      models: "drift",
    }[page] || "overview"
  );
export const kinds = {
  opening: "期初余额",
  trade: "往来单据",
  asset: "固定资产",
  salary: "工资计划",
  cost: "成本核算",
  budget: "预算调整",
  adjust: "账务调整",
};
export const button = (action, label, symbol = "", style = "btn", val = "") =>
  `<button type="button" class="${style}" data-act="${action}" data-value="${esc(
    val
  )}">${symbol ? icon(symbol, 16) : ""}${esc(label)}</button>`;
export const go = (page, label = "查看全部") =>
  `<button class="link" data-go="${page}">${esc(label)}${icon(
    "next",
    14
  )}</button>`;
export const pill = (t, style = "") =>
  `<span class="pill ${style}">${esc(t)}</span>`;
export const panel = (title, body, tools = "", cl = "") =>
  `<section class="box ${cl}"><div class="boxhead"><h2>${esc(
    title
  )}</h2>${tools}</div>${body}</section>`;
export const empty = (t = "所选期间暂无记录") =>
  `<div class="empty">${icon("ledger", 24)}${esc(t)}</div>`;
export const table = (labels, rows, msg, cl = "") =>
  rows.length
    ? `<div class="scroll"><table class="${cl}"><thead><tr>${labels
        .map((l) => `<th>${esc(l)}</th>`)
        .join("")}</tr></thead><tbody>${rows
        .map((r) => `<tr>${r.map((x) => `<td>${x ?? "—"}</td>`).join("")}</tr>`)
        .join("")}</tbody></table></div>`
    : empty(msg);
export const stats = (items) =>
  `<div class="summary">${items
    .map(
      ([k, v]) =>
        `<div><span>${esc(k)}</span><strong>${esc(v ?? "—")}</strong></div>`
    )
    .join("")}</div>`;
export const note = (t) => (t ? `<div class="note">${esc(t)}</div>` : "");
export const fields = (obj) =>
  `<div class="facts">${Object.entries(obj)
    .map(([k, v]) => `<div><span>${esc(k)}</span><b>${esc(v ?? "—")}</b></div>`)
    .join("")}</div>`;
export const raw = (v, label = "查看原始数据（金额为分）") =>
  `<details><summary>${esc(label)}</summary><pre>${json(v)}</pre></details>`;
export function modal(title, html, foot = "") {
  const d = $("#dialog");
  d.innerHTML = `<div class="boxhead"><h2 id="modalTitle">${esc(
    title
  )}</h2>${button("close", "", "close", "icon-btn").replace(
    "<button",
    '<button aria-label="关闭"'
  )}</div><div class="dialogbody">${html}</div><footer><span class="feedback" role="alert"></span>${
    foot || button("close", "知道了", "", "primary")
  }</footer>`;
  if (!d.open) d.showModal();
  else d.scrollTop = 0;
}
let toastTimer;
export function toast(text) {
  const n = $("#notice");
  clearTimeout(toastTimer);
  n.hidden = false;
  n.textContent = text;
  toastTimer = setTimeout(() => (n.hidden = true), 3700);
}
export function error(err) {
  const t = err.message || "操作未完成";
  const place = $("dialog[open] .feedback");
  if (place) place.textContent = t;
  else toast(t);
}
let bearer = "";
export async function api(op, body = {}) {
  const payload = [
    "login",
    "logout",
    "identity",
    "jobs",
    "job-config",
  ].includes(op)
    ? body
    : { start: state.start, end: state.end, day: today(), ...body };
  const session = bearer;
  const r = await fetch("/api/" + op, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Warden": "finance",
      ...(bearer ? { Authorization: "Bearer " + bearer } : {}),
    },
    body: JSON.stringify(payload),
  });
  let result;
  try {
    result = await r.json();
  } catch {
    throw new Error("服务繁忙或暂时不可用");
  }
  if (session !== bearer) throw new Error("登录账户已切换，请重新加载");
  if (r.status === 401 && op !== "login") {
    bearer = "";
    location.reload();
  }
  if (!r.ok) throw new Error(result.error || "请求失败");
  if (op === "login") {
    bearer = result.session;
    delete result.session;
    state.profile = result;
  }
  if (op === "logout") bearer = "";
  return result;
}
export async function bytes(file, limit = 8388608) {
  if (!file?.size || file.size > limit)
    throw new Error("请选择非空文件，大小不得超过 " + limit + " 字节");
  const bytes = new Uint8Array(await file.arrayBuffer());
  let s = "";
  for (let i = 0; i < bytes.length; i += 4096)
    s += String.fromCharCode(...bytes.slice(i, i + 4096));
  return btoa(s);
}
