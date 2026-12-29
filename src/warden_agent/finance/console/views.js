import {
  $,
  esc,
  icon,
  state as s,
  button,
  api,
  allowed,
  money,
  amt,
  pill,
  go,
  empty,
  table,
  panel,
  note,
  stats,
  fields,
  raw,
  titles,
  kinds,
} from "./ui.js";
const colors = [
  "#356aef",
  "#15b69c",
  "#ffaf52",
  "#9976ee",
  "#5db8ef",
  "#bccade",
];
const dot = (color) =>
  `<svg width="10" height="10" aria-hidden="true"><circle cx="5" cy="5" r="4.5" fill="${color}"/></svg>`;
const edit = (kind, label = "新增业务") =>
  allowed("preview") ? button("edit", label, "plus", "primary", kind) : "";
const small = (name, label, val = "") => button(name, label, "", "link", val);
const sheet = (name, keys, rows, tools = "") =>
  panel(name, table(keys, rows), tools);
const filter = (placeholder) =>
  `<form id="filter">${icon("search", 16)}<input aria-label="筛选" value="${esc(
    s.query
  )}" placeholder="${placeholder}"><button>查询</button></form>`;
const list = (rows) =>
  `<div class="list">${rows.join("") || empty("目前没有待处理事项")}</div>`;
const tabset = (values, chosen, action = "tab") =>
  `<div class="tabs">${values
    .map(([key, label]) =>
      button(action, label, "", key === chosen ? "picked" : "", key)
    )
    .join("")}</div>`;
function task(page, title, detail, count, accent) {
  return `<button data-go="${page}" class="task"><span class="tile ${accent}">${icon(
    page,
    18
  )}</span><span>${esc(title)}<small>${esc(detail)}</small></span><strong>${esc(
    count
  )}</strong>${icon("next", 15)}</button>`;
}
function trend(items) {
  const cash = s.chart === "cash";
  const names = cash ? ["现金流入", "现金流出"] : ["营业收入", "成本费用"];
  const values = items.map((x) =>
    cash ? [x.inflow, x.outflow] : [x.revenue, x.expense]
  );
  const flat = values.flat(),
    max = Math.max(100, ...flat),
    min = Math.min(0, ...flat);
  const scale = max >= 1000000 ? 1000000 : 100;
  const step = Math.ceil((max - min) / (4 * scale)) * scale;
  const floor = Math.floor(min / scale) * scale;
  const stride = Math.ceil(items.length / 8);
  const X = (i) =>
    items.length <= 1 ? 320 : 54 + (540 * i) / (items.length - 1);
  const Y = (v) => 202 - ((v - floor) / (4 * step)) * 180;
  const svg = [0, 1, 2, 3, 4].map(
    (i) =>
      `<path d="M54 ${
        202 - 45 * i
      }h540" stroke="#e6ecf4" stroke-dasharray="4 4"/><text x="40" y="${
        206 - 45 * i
      }" text-anchor="end">${(floor + step * i) / scale}</text>`
  );
  for (const key of [0, 1]) {
    const series = values.map((v, i) => [X(i), Y(v[key])]);
    if (!series.length) continue;
    const d = series
      .map(([x, y], i) => {
        if (!i) return `M${x} ${y}`;
        const [x0, y0] = series[i - 1],
          dx = (x - x0) * 0.42;
        return `C${x0 + dx} ${y0} ${x - dx} ${y} ${x} ${y}`;
      })
      .join(" ");
    const color = colors[key];
    svg.push(
      `<defs><linearGradient id="line${key}" x1="0" y1="0" x2="0" y2="1"><stop stop-color="${color}" stop-opacity=".18"/><stop offset="1" stop-color="${color}" stop-opacity=".005"/></linearGradient></defs><path d="${d} L${
        series.at(-1)[0]
      } 202 H${X(
        0
      )}Z" fill="url(#line${key})"/><path d="${d}" fill="none" stroke-width="3" stroke="${color}"/>`
    );
    if (items.length <= 24)
      svg.push(
        series
          .map(
            ([x, y]) =>
              `<circle cx="${x}" cy="${y}" r="4" fill="white" stroke-width="2.4" stroke="${color}"/>`
          )
          .join("")
      );
  }
  const width = 540 / Math.max(items.length - 1, 1);
  items.forEach((r, i) => {
    const title =
      r.month +
      "  " +
      names[0] +
      " ¥" +
      money(values[i][0]) +
      "  " +
      names[1] +
      " ¥" +
      money(values[i][1]);
    if (i % stride === 0)
      svg.push(
        `<text x="${X(i)}" y="228" text-anchor="middle">${Number(
          r.month.slice(5)
        )}月</text>`
      );
    svg.push(
      `<rect class="hit" x="${
        X(i) - width / 2
      }" y="0" width="${width}" height="205" fill="transparent" data-tip="${esc(
        title
      )}"><title>${esc(title)}</title></rect>`
    );
  });
  return `<div class="legend">${names
    .map((n, i) => dot(colors[i]) + n)
    .join("")}<span>单位 · ${
    scale === 100 ? "元" : "万元"
  }</span></div><svg role="img" aria-label="${names.join(
    "与"
  )}月度趋势" class="trend" viewBox="0 0 620 238">${svg.join("")}</svg>`;
}
function ring(accounts) {
  const items = accounts
    .filter((a) => a.kind === "费用" && a.debit > a.credit)
    .map((a) => [a.name, a.debit - a.credit])
    .sort((a, b) => b[1] - a[1]);
  const sum = items.reduce((t, a) => t + a[1], 0);
  if (!sum) return empty("暂无正向费用发生额");
  if (items.length > 5)
    items.push(["其他费用", items.splice(4).reduce((t, r) => t + r[1], 0)]);
  let start = 0;
  const segments = items.map(([key, val], i) => {
    const n = (val / sum) * 100;
    const html = `<circle cx="100" cy="100" r="81" fill="none" stroke="${
      colors[i]
    }" stroke-width="24" pathLength="100" stroke-dasharray="${Math.max(
      0,
      n - 0.48
    )} 100" stroke-dashoffset="${-start}" transform="rotate(-90 100 100)"><title>${esc(
      key
    )} ¥${money(val)}</title></circle>`;
    start += n;
    return html;
  });
  return `<div class="splitring"><svg viewBox="0 0 200 200" role="img" aria-label="成本费用结构">${segments.join(
    ""
  )}<text x="100" y="95" text-anchor="middle" class="ringtotal">${(
    sum / 1000000
  ).toFixed(
    2
  )}</text><text x="100" y="121" text-anchor="middle">合计（万元）</text></svg><div class="breakdown">${items
    .map(
      ([k, v], i) =>
        `<div title="¥ ${money(v)}">${dot(colors[i])}<span>${esc(
          k
        )}</span><b>${((v / sum) * 100).toFixed(1)}%</b></div>`
    )
    .join("")}</div></div>`;
}
function metrics(data) {
  const k = data.kpi,
    a = data.trend;
  const totals = [
    ["营业收入", "revenue", "income", "blue", "期间累计"],
    [
      "净利润",
      "profit",
      "forecast",
      "green",
      "净利率 " +
        (k.revenue ? ((100 * k.profit) / k.revenue).toFixed(2) + "%" : "—"),
    ],
    ["资金余额", "cash", "salary", "violet", "期末银行存款"],
    ["应收账款", "receivable", "trade", "orange", "应付 ¥ " + money(k.payable)],
  ];
  return `<div class="metrics">${totals
    .map(([name, key, symbol, cl, caption], i) => {
      const series = i < 2 ? a.map((t) => t[key]) : [],
        low = Math.min(...series),
        high = Math.max(...series);
      const line = series
        .map(
          (v, j) =>
            `${((j * 80) / Math.max(1, series.length - 1)).toFixed(1)},${(
              23 -
              ((v - low) * 21) / (high - low || 1)
            ).toFixed(1)}`
        )
        .join(" ");
      return `<button class="box metric" data-go="${
        ["reports", "reports", "forecast", "trade"][i]
      }"><span class="cap">${name}<span class="tile ${cl}">${icon(
        symbol,
        18
      )}</span></span><strong><small>¥</small>${money(
        k[key]
      )}</strong><div>${esc(caption)}${
        series.length > 1
          ? `<svg class="spark" viewBox="0 0 82 25" aria-hidden="true"><polyline points="${line}" fill="none" stroke="${colors[i]}" stroke-width="2" stroke-linejoin="round"/></svg>`
          : ""
      }</div></button>`;
    })
    .join("")}</div>`;
}
function entries(rows, full = false) {
  return table(
    [
      "凭证日期",
      "凭证号",
      "来源",
      "金额（元）",
      "状态",
      ...(full ? ["操作"] : []),
    ],
    rows.map((x, i) => [
      esc(x.day),
      button(
        full ? "entry" : "recent",
        x.number,
        "",
        "link",
        full ? i : x.number
      ),
      esc(x.source),
      amt(x.amount),
      pill(x.status),
      ...(full ? [small("entry", "明细", i)] : []),
    ]),
    "暂无入账凭证",
    "entries"
  );
}
function tasks(d) {
  const todo = [];
  const proposals = d.pending?.rows || [],
    salaries = (d.salary?.batches || []).filter((x) =>
      x.status.startsWith("待")
    );
  const cases = (d.cases?.工单 || []).filter((x) => x.状态 !== "closed");
  const risks = d.monitor?.risks || [];
  if (proposals.length)
    todo.push(
      task(
        "approval",
        "单据审批",
        kinds[proposals[0].kind] + " · " + proposals[0].actor,
        proposals.length,
        "blue"
      )
    );
  if (salaries.length)
    todo.push(
      task(
        "salary",
        "工资批次",
        salaries[0].month + " · " + salaries[0].status,
        salaries.length,
        "violet"
      )
    );
  if (cases.length)
    todo.push(
      task(
        "cases",
        "整改跟进",
        d.cases.逾期数 + " 项已逾期",
        cases.length,
        "orange"
      )
    );
  if (risks.length)
    todo.push(task("risk", "风险线索", "需人工复核", risks.length, "red"));
  if ($("#remind")) $("#remind").hidden = !todo.length;
  return list(todo);
}
async function home(d) {
  for (const op of ["overview", "pending", "salary", "cases", "monitor"])
    if (allowed(op)) d[op] = await api(op);
  const a = d.overview;
  return (
    metrics(a) +
    `<div class="grid">${panel(
      "经营趋势",
      trend(a.trend),
      tabset(
        [
          ["revenue", "收入与费用"],
          ["cash", "现金流"],
        ],
        s.chart,
        "chart"
      )
    )}${panel("费用构成", ring(a.accounts), go("reports", "查看报表"))}${panel(
      "最近凭证",
      entries(a.recent.slice(0, 5)),
      go("ledger")
    )}${panel("待办事项", tasks(d), go("cases", "工单"))}</div>`
  );
}
const tx = {
  purchase: "采购",
  issue: "领料",
  sale: "销售",
  finish: "完工",
  return: "退料",
  count: "盘点",
  transfer: "调拨",
  purchase_return: "采购退货",
  sale_return: "销售退货",
  bom_issue: "清单领料",
};
function funds(page, r) {
  const m = r.summary || {};
  if (page === "trade") {
    const party = new Map((r.parties || []).map((p) => [p.id, p.name]));
    return (
      stats([
        ["应收余额", money(m.AR?.outstanding)],
        ["应付余额", money(m.AP?.outstanding)],
        ["逾期应收", money(m.AR?.overdue)],
        ["逾期应付", money(m.AP?.overdue)],
      ]) +
      sheet(
        "往来单据",
        ["方向", "往来单位", "单号", "到期日", "原额", "未核销", "逾期天数"],
        (r.invoices || []).map((x) => [
          pill(
            x.side === "AR" ? "应收" : "应付",
            x.side === "AR" ? "" : "info"
          ),
          esc(party.get(x.party)),
          esc(x.id),
          esc(x.due),
          amt(x.amount),
          amt(x.outstanding),
          x.overdue_days || 0,
        ]),
        edit("trade", "登记往来")
      )
    );
  }
  if (page === "asset")
    return (
      stats([
        ["在用卡片", m.active],
        ["资产原值", money(m.cost)],
        ["累计折旧", money(m.depreciation)],
        ["资产净值", money(m.net)],
      ]) +
      sheet(
        "资产卡片",
        [
          "资产编号",
          "资产名称",
          "启用日期",
          "折旧月数",
          "原值",
          "折旧",
          "净值",
          "状态",
        ],
        (r.cards || []).map((x) => [
          esc(x.id),
          esc(x.name),
          esc(x.day),
          x.months,
          amt(x.cost),
          amt(x.depreciation),
          amt(x.net),
          pill(x.disposal ? "已处置" : "在用"),
        ]),
        edit("asset", "登记资产")
      )
    );
  const stock = page === "stock";
  return (
    stats([
      ["库存金额", money(m.inventory)],
      ["在产品", money(m.wip)],
      ["销售成本", money(m.cogs)],
      ["核对差额", money(m.difference)],
    ]) +
    (stock
      ? sheet(
          "分仓分批余额",
          ["仓库", "物料", "批次", "数量", "结存成本"],
          (r.inventory || []).map((x) => [
            esc(x.warehouse),
            esc(x.sku),
            esc(x.batch),
            x.qty,
            amt(x.cost),
          ]),
          edit("stock", "登记库存")
        ) + note("分仓管理台账单独核算，确认后仅归档，不生成总账凭证。")
      : "") +
    sheet(
      "进销存明细",
      ["业务日", "业务类型", "物料", "数量", "成本", "结存数量", "结存成本"],
      (r.movements || []).map((x) => [
        esc(x.day),
        esc(tx[x.type] || x.type),
        esc(x.sku),
        x.qty,
        amt(x.cost),
        x.balance_qty,
        amt(x.balance_cost),
      ]),
      stock ? "" : edit("cost", "登记成本")
    )
  );
}
function reports(r) {
  const parts = ["资产负债表", "利润表", "现金流量表", "勾稽核对"],
    name = parts.includes(s.tab) ? s.tab : parts[0],
    sheetData = r[name];
  let html;
  if (name === parts[0]) {
    const a = sheetData.期初,
      b = sheetData.期末;
    html = table(
      ["项目", "期初金额", "期末金额"],
      Object.keys(b)
        .filter((k) => typeof b[k] === "number")
        .map((k) => [esc(k), amt(a[k]), amt(b[k])])
    );
  } else if (name === parts[1])
    html = table(
      ["科目", "类别", "借方发生", "贷方发生"],
      sheetData.明细.map((x) => [
        esc(x.科目),
        esc(x.类别),
        amt(x.借方),
        amt(x.贷方),
      ])
    );
  else if (name === parts[2])
    html = table(
      ["凭证", "活动类别", "现金借方", "现金贷方"],
      sheetData.明细.map((x) => [
        esc(x.凭证),
        esc(x.分类),
        amt(x.现金借方),
        amt(x.现金贷方),
      ])
    );
  else
    html =
      table(
        ["项目", "左值", "右值", "差额", "结果"],
        r.勾稽.map((x) => [
          esc(x.项目),
          amt(x.左值),
          amt(x.右值),
          amt(x.差额),
          pill(x.通过 ? "相符" : "待复核", x.通过 ? "" : "warn"),
        ])
      ) + raw(r.待复核, "待复核事项");
  return (
    stats([
      ["本期凭证", r.汇总.本期凭证数],
      ["净利润", money(r.利润表.净利润)],
      ["现金净增加额", money(r.现金流量表.现金净增加额)],
      [
        "勾稽检查",
        r.汇总.全部通过 ? "全部通过" : r.汇总.待复核数 + " 项待复核",
      ],
    ]) +
    panel(
      "财务三表",
      tabset(
        parts.map((x) => [x, x]),
        name
      ) +
        html +
        raw(sheetData || r.台账核对),
      button("classify", "现金流分类", "rules") +
        button("print", "打印", "reports")
    )
  );
}
function approvals(r, p) {
  const maker = s.profile.role === "maker";
  return (
    sheet(
      "业务复核",
      ["业务日", "单据类型", "提交人", "状态", "预览摘要", "操作"],
      r.rows.map((x, i) => [
        esc(x.day),
        esc(kinds[x.kind]),
        esc(x.actor),
        pill(x.reviewed ? "已复核" : "待复核", x.reviewed ? "" : "warn"),
        esc(x.digest.slice(0, 12)),
        maker
          ? (x.reviewed ? small("finish", "确认入账", i) : "") +
            small("withdraw", "撤回", i)
          : small("inspect", "查看单据", i),
      ])
    ) +
    sheet(
      "工资批次",
      ["月份", "批次", "人数", "实发合计", "状态", "操作"],
      p.batches.map((x, i) => [
        esc(x.month),
        x.batch,
        x.count,
        amt(x.net),
        pill(x.status, "info"),
        small("pay", "查看批次", i),
      ]),
      go("salary", "工资管理")
    )
  );
}
function audit(page, r) {
  if (page === "models")
    return sheet(
      "模型版本",
      ["版本", "业务日", "模型摘要", "状态", "操作"],
      r.models.map((x, i) => [
        x.version,
        esc(x.day),
        esc(x.digest.slice(0, 16)),
        pill(x.active ? "已启用" : "已登记", x.active ? "" : "info"),
        allowed("model-activate") && !x.active
          ? small("activate", "启用此版", i)
          : "—",
      ]),
      button("edit", "漂移检测", "", "btn", "drift") +
        button("edit", "评分", "", "btn", "model-score") +
        (allowed("model-train")
          ? button("edit", "训练版本", "plus", "primary", "model-train")
          : "")
    );
  const high = r.risks.filter((x) => x.level === "高").length;
  return (
    stats([
      ["风险线索", r.risks.length],
      ["高风险", high],
      ["模型记录", r.models.length],
      ["规则记录", r.policies.length],
    ]) +
    sheet(
      "审计线索 · 需人工复核",
      ["快照", "级别", "线索类型", "原因", "操作"],
      r.risks.map((x, i) => [
        x.seq,
        pill(x.level, x.level === "高" ? "danger" : "warn"),
        esc(x.code),
        esc(x.text),
        small("snapshot", "快照", x.seq) +
          (s.profile.role === "auditor" ? small("openCase", "立项", i) : ""),
      ]),
      button("edit", "发起筛查", "audit", "primary", "audit") +
        go("cases", "整改工单")
    )
  );
}
export async function view(page, d) {
  if (page === "home") return home(d);
  const get = async (op, params) => (d[op] = await api(op, params));
  if (page === "ledger") {
    const r = await get("ledger", { page: s.pageNo, query: s.query });
    return panel(
      "凭证台账 · " + r.total + " 张",
      filter("搜索凭证号或科目") +
        entries(r.rows, true) +
        `<div class="pagination">${
          s.pageNo > 1 ? small("page", "上一页", s.pageNo - 1) : ""
        }第 ${r.page} 页 ${
          r.page * 25 < r.total ? small("page", "下一页", s.pageNo + 1) : ""
        }</div>`,
      (allowed("journal-preview")
        ? button("newVoucher", "新增凭证", "plus", "primary")
        : "") +
        edit("adjust", "账务调整") +
        (allowed("request_close")
          ? button("request_close", "申请月结")
          : allowed("close")
          ? button("monthClose", "复核月结")
          : "") +
        go("data", "数据中心")
    );
  }
  if (page === "data") {
    const a = await get("overview");
    return sheet(
      "科目余额",
      ["科目", "类别", "借方", "贷方", "期末余额"],
      a.accounts.map((x) => [
        esc(x.name),
        esc(x.kind),
        amt(x.debit),
        amt(x.credit),
        amt(x.balance),
      ]),
      edit("opening", "期初建账") +
        (allowed("template")
          ? button("template", "模板预检") +
            button("upload", "导入凭证", "upload", "primary")
          : "") +
        go("ledger", "凭证台账")
    );
  }
  if (page === "salary") {
    const r = await get("salary", { query: s.query });
    return (
      stats([
        ["人员记录", r.count],
        ["应发工资", money(r.gross)],
        ["个人所得税", money(r.tax)],
        ["实发工资", money(r.net)],
      ]) +
      panel(
        "工资明细",
        filter("姓名或员工编号") +
          table(
            ["月份", "工号", "姓名", "应发", "个税", "实发", "状态", "操作"],
            r.rows.map((x) => [
              esc(x.month),
              esc(x.employee),
              esc(x.name || "未登记"),
              amt(x.gross),
              amt(x.tax),
              amt(x.net),
              pill(x.status, "info"),
              small(
                "pay",
                "批次详情",
                r.batches.findIndex((y) => y.batch === x.batch)
              ),
            ])
          ),
        edit("salary", "编制工资")
      )
    );
  }
  if (page === "approval")
    return approvals(await get("pending"), await get("salary"));
  if (["trade", "asset", "cost", "stock"].includes(page))
    return funds(
      page,
      page === "stock"
        ? await get("stock")
        : await get("subbook", { kind: page })
    );
  if (page === "budget") {
    const r = await get("compare"),
      a = r.汇总 || {};
    return (
      stats([
        ["预算金额", money(a.预算)],
        ["已占用", money(a.占用)],
        ["已执行", money(a.执行)],
        ["可用余额", money(a.可用)],
      ]) +
      sheet(
        "部门预算 · " + r.版本数 + " 个版本",
        ["期间", "部门", "科目", "预算", "占用", "执行", "可用", "预算变动"],
        r.明细.map((x) => [
          esc(x.期间),
          esc(x.部门),
          esc(x.科目),
          ...["预算", "占用", "执行", "可用", "预算变动"].map((k) => amt(x[k])),
        ]),
        edit("budget", "编制预算")
      ) +
      note(r.提示.join(" "))
    );
  }
  if (page === "reports")
    return reports(await get("statements", { config: s.classify || {} }));
  if (page === "bank")
    return panel(
      "银行余额调节",
      note(
        "按当前期间核对银行流水和凭证分录，只有调节平衡并经制单人核对后，复核人才能归档。"
      ) + button("edit", "核对银行流水", "bank", "primary", "bank")
    );
  if (page === "forecast") {
    const r = await get("scenarios", { config: s.assumptions || {} }),
      active = r.情景[s.scenario || 0];
    return (
      sheet(
        "资金压力情景",
        ["情景", "最低现金", "最大缺口", "期末现金", "现金回测平均绝对误差"],
        r.情景.map((x, i) => [
          small("scenario", x.名称, i),
          amt(x.最低现金),
          amt(x.最大缺口),
          amt(x.期末现金),
          amt(x.现金回测平均绝对误差),
        ]),
        button("assumptions", "调整预测假设", "rules", "primary")
      ) +
      (active
        ? sheet(
            active.名称 + " · 分月预测",
            ["月份", "收入", "成本", "现金净流量", "期末现金", "压力缺口"],
            active.月度.map((x) => [
              esc(x.月份),
              amt(x.收入),
              amt(x.成本),
              amt(x.现金净流量),
              amt(x.期末现金),
              amt(x.压力缺口),
            ])
          )
        : "") +
      note(r.提示.join(" "))
    );
  }
  if (["audit", "risk", "models"].includes(page))
    return audit(page, await get("monitor"));
  if (page === "cases") {
    const r = await get("cases");
    const status = {
      open: "待整改",
      returned: "已退回",
      submitted: "待复查",
      verified: "待关闭",
      closed: "已关闭",
    };
    return sheet(
      "整改记录 · " + r.逾期数 + " 项逾期",
      ["编号", "事项", "责任人", "期限", "状态", "操作"],
      r.工单.map((x, i) => [
        esc(x.工单.slice(0, 10)),
        esc(x.历史[0].note),
        esc(x.责任人),
        esc(x.期限),
        pill(x.逾期 ? "逾期" : status[x.状态], x.逾期 ? "danger" : "info"),
        small("case", "处理记录", i),
      ]),
      allowed("schedule-audit")
        ? button("dispatch", "扫描派单", "audit", "primary")
        : ""
    );
  }
  if (page === "rules") {
    const policy = (await get("subbook", { kind: "policy" })).policy;
    return sheet(
      "规则版本",
      ["生效日", "规则编号", "字段", "条件", "优先级", "处理方式"],
      (policy?.versions || []).flatMap((v) =>
        v.rules.map((x) => [
          esc(v.effective),
          esc(x.id),
          esc(x.field),
          esc(x.op + " " + (x.other_field ?? x.value)),
          x.priority,
          pill(
            { block: "拦截", review: "复核", allow: "允许" }[x.action] ||
              x.action,
            "info"
          ),
        ])
      ),
      button("testRule", "规则试算", "rules") +
        (allowed("publish")
          ? button("edit", "发布版本", "plus", "primary", "policy")
          : "")
    );
  }
  if (page === "ops") {
    const r = await get("operations"),
      b = r.backup,
      db = r.database;
    return (
      stats([
        ["账库完整性", db.integrity],
        ["待交付", r.queue.pending],
        ["备份核验", b.status],
        ["节点状态", r.node_status],
      ]) +
      panel(
        "恢复与容量",
        fields({
          "最近核验备份（UTC）": b.completed_utc || "暂无",
          账库大小:
            db.bytes == null
              ? "未知"
              : (db.bytes / 1048576).toFixed(2) + " MiB",
          剩余磁盘:
            db.free_bytes == null
              ? "未知"
              : (db.free_bytes / 1073741824).toFixed(1) + " GiB",
          日志模式: db.journal_mode,
        }) + r.alerts.map(note).join("")
      ) +
      sheet(
        "主备节点",
        ["节点", "角色", "任期", "版本", "版本差", "队列", "镜像字节"],
        r.nodes.map((x) => [
          esc(x.node),
          esc(x.role),
          x.term,
          x.revision,
          x.lag,
          x.queued,
          x.image_bytes,
        ])
      )
    );
  }
  const org = await get("subbook", { kind: "organization" }),
    jobs = await get("jobs");
  let result =
    panel(
      "账套与组织",
      fields({
        账套: s.profile.book,
        当前岗位: s.roles[s.profile.role],
        档案版本: org.version,
        部门数: org.summary.departments,
        人员数: org.summary.people,
        数据库: s.profile.backend,
      }) + raw(org.departments || [], "部门档案"),
      allowed("organization")
        ? button("edit", "登记组织", "company", "btn", "organization")
        : ""
    ) +
    panel(
      "定时任务",
      note(
        "当前登录期间按本机时间执行上个完整月的" +
          (s.profile.role === "auditor" ? "审计扫描与派单" : "财务三表核对") +
          "。退出或会话到期后停止。"
      ) +
        fields({
          状态: jobs.enabled ? "已开启" : "已关闭",
          执行时间: jobs.time,
          已尝试: jobs.attempts,
          下次重试: jobs.next_retry,
        }) +
        raw(jobs.history, "执行历史"),
      button("jobs", "任务设置", "time")
    );
  if (allowed("monitor")) {
    const r = await get("monitor");
    result += sheet(
      "操作审计",
      ["序号", "操作人", "业务月", "操作", "时间（UTC）"],
      r.events.map((x) => [
        x.seq,
        esc(x.actor),
        esc(x.month),
        esc(x.action),
        esc(x.at.slice(0, 19).replace("T", " ")),
      ])
    );
  }
  return result;
}
