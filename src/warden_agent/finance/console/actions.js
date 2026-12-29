import {
  $,
  esc,
  json,
  api,
  state as s,
  modal,
  toast,
  button,
  kinds,
  fields,
  table,
  note,
  pill,
  money,
  amt,
  raw,
  today,
  bytes,
  allowed,
  titles,
  visible,
} from "./ui.js";
const val = (id) => $("#" + id)?.value.trim();
const file = (id) => $("#" + id)?.files[0];
const btn = (action, label, value) =>
  button(action, label, "", "primary", value);
const pair = (a, b) => `<div class="pair">${a}${b}</div>`;
const field = (key, label, type = "text", value = "") =>
  `<label>${label}<input id="${key}" type="${type}" value="${esc(
    value
  )}"></label>`;
const editor = (obj, id = "config", label = "业务清单 · JSON，金额为整数分") =>
  `<label>${label}<textarea id="${id}" spellcheck="false">${json(
    obj
  )}</textarea></label>`;
const choose = (label, accept = "") =>
  `<label>${label}<input id="upload" type="file" accept="${accept}"></label>`;
function read(id = "config") {
  try {
    return JSON.parse(val(id), (k, v) => {
      if (typeof v === "number" && !Number.isSafeInteger(v)) throw new Error();
      return v;
    });
  } catch {
    throw new Error("请检查 JSON 与整数范围，金额使用整数分");
  }
}
const select = (id, title, options) =>
  `<label>${title}<select id="${id}">${Object.entries(options)
    .map(([k, l]) => `<option value="${esc(k)}">${esc(l)}</option>`)
    .join("")}</select></label>`;
const labels = {
  stock: "分仓库存",
  organization: "组织档案",
  policy: "财务规则",
  bank: "余额调节",
  audit: "审计补充资料",
  drift: "样本漂移",
  "model-train": "训练新版本",
  "model-score": "模型评分",
};
const details = (obj) => `<pre>${json(obj)}</pre>`;
let confirmFn;
export function clearConfirmation() {
  confirmFn = undefined;
}
function confirm(title, text, fn, label = "确定") {
  confirmFn = fn;
  modal(title, text, button("close", "取消") + btn("commit", label));
}
function evidence(r) {
  const lines = Object.entries(r).filter(([k, v]) =>
    ["string", "number", "boolean"].includes(typeof v)
  );
  return (
    fields(
      Object.fromEntries(
        lines.map(([k, v]) => [k, v === true ? "是" : v === false ? "否" : v])
      )
    ) + raw(r)
  );
}
async function edit(kind) {
  let source,
    info = "";
  if (["asset", "cost", "trade", "budget", "policy"].includes(kind)) {
    const saved = await api("subbook", { kind });
    source = saved.config || saved.policy;
  }
  if (kind === "stock") source = (await api("stock")).config;
  if (source) info = "已带入此账套的历史配置。请保留已有记录并追加业务。";
  if (!source) {
    source =
      kind === "audit" && !s.profile.demo
        ? {}
        : await api("examples", { kind });
    info =
      kind === "audit" && !s.profile.demo
        ? "只使用账套凭证，或填写脱敏的发票、主体与转账资料。"
        : "以下为格式样例，请核实并替换后再使用。";
  }
  const action =
    { audit: "筛查", drift: "评估", bank: "核对", "model-score": "评分" }[
      kind
    ] || "预览";
  modal(
    labels[kind] || kinds[kind],
    note(info) +
      field("day", "业务日", "date", today()) +
      editor(source) +
      choose("从文件读取清单（可选，替换上方输入）", ".json"),
    btn("preview", action, kind)
  );
}
function planSummary(r) {
  const plan = r.计划 || r.结果 || {};
  const lines = (plan.entries || []).flatMap((v) =>
    v.lines.map((l) => [
      esc(v.day),
      esc(v.number),
      esc(l.account),
      amt(l.debit),
      amt(l.credit),
    ])
  );
  return (
    fields({
      规则结论:
        { review: "需独立复核", block: "禁止提交", allow: "可确认" }[
          r.规则结论
        ] || "管理台账",
      预计新增凭证: r.预计新增 ?? 0,
      摘要: r.摘要,
    }) +
    (lines.length
      ? table(["日期", "凭证", "科目", "借方", "贷方"], lines.slice(0, 60))
      : "") +
    details(plan.summary || plan.employees || plan) +
    raw(r, "复核完整计划与原始分录")
  );
}
export async function act(name, value, refresh, navigate) {
  const d = s.cache,
    dlg = $("#dialog"),
    idx = Number(value);
  const done = async (message, result) => {
    dlg.close();
    await refresh();
    if (result) modal(message, evidence(result));
    else toast(message);
  };
  const perform = async (op, body, msg) => done(msg, await api(op, body));
  const final = (title, body, op, payload, label = "确定") =>
    confirm(title, body, () => perform(op, payload, "操作已完成"), label);
  if (name === "commit") {
    const fn = confirmFn;
    if (!fn) throw new Error("请重新发起操作");
    return fn();
  }
  if (name === "quick") {
    const links = [
      "ledger",
      "approval",
      "salary",
      "forecast",
      "cases",
      "reports",
      "settings",
    ].filter(visible);
    modal(
      "快捷操作",
      `<div class="quick">${links
        .map((x) => `<button data-go="${x}" class="btn">${titles[x]}</button>`)
        .join("")}${
        allowed("preview")
          ? button("newVoucher", "新增凭证", "plus") +
            button("upload", "导入凭证", "upload")
          : ""
      }</div>`
    );
    return;
  }
  if (name === "edit") return edit(value);
  if (
    name === "chart" ||
    name === "tab" ||
    name === "page" ||
    name === "scenario"
  ) {
    s[name === "page" ? "pageNo" : name] = ["scenario", "page"].includes(name)
      ? idx
      : value;
    return refresh();
  }
  if (name === "print") return window.print();
  if (name === "recent") {
    s.query = value;
    s.page = "ledger";
    s.pageNo = 1;
    history.pushState(null, "", "#ledger");
    return refresh();
  }
  if (name === "entry") {
    const x = d.ledger.rows[idx];
    return modal(
      "凭证 " + x.number,
      fields({
        凭证日期: x.day,
        来源: x.source,
        状态: x.status,
        金额: money(x.amount),
      }) +
        table(
          ["科目", "类别", "借方", "贷方"],
          x.lines.map((l) => [
            esc(l.account),
            esc(l.kind),
            amt(l.debit),
            amt(l.credit),
          ])
        )
    );
  }
  if (name === "preview") {
    const day = val("day");
    if (!day) throw new Error("请选择业务日");
    if (file("upload")) {
      if (file("upload").size > 8388608) throw new Error("单据文件过大");
      $("#config").value = await file("upload").text();
    }
    const config = read(),
      body = { day, config, kind: value };
    if (value === "bank") {
      const r = await api("bank-register", body),
        ok = r.结果.summary.balanced;
      const out =
        pill(ok ? "调节相符" : "调节有差异", ok ? "" : "danger") +
        details(r.结果);
      if (ok && allowed("bank-save"))
        return final(
          "复核调节表",
          out,
          "bank-save",
          { ...body, digest: r.摘要 },
          "核对并归档"
        );
      return modal("银行余额调节表", out + raw(r, "查看核对摘要"));
    }
    if (value === "audit") return perform("smart-audit", body, "筛查已归档");
    if (["drift", "model-score"].includes(value))
      return modal(labels[value], details(await api(value, body)));
    if (["organization", "policy", "model-train"].includes(value)) {
      return final(
        labels[value],
        details(config),
        value === "policy" ? "publish" : value,
        body,
        value === "model-train" ? "训练并登记" : "确认归档"
      );
    }
    const stock = value === "stock";
    const r = await api(stock ? "stock-preview" : "preview", body);
    if (r.规则结论 === "block") return modal("规则已阻止提交", planSummary(r));
    const review = r.规则结论 === "review";
    return final(
      "核对业务计划",
      planSummary(r),
      stock ? "stock-save" : review ? "propose" : "confirm",
      { ...body, digest: r.摘要 },
      review ? "送交复核" : "确认提交"
    );
  }
  if (["withdraw", "finish", "inspect"].includes(name)) {
    const x = d.pending.rows[idx],
      payload = { seq: x.seq, digest: x.digest };
    if (name === "inspect") {
      const r = await api("inspect", payload);
      if (x.reviewed) return modal("已复核", planSummary(r));
      return final(
        "独立复核 · " + kinds[x.kind],
        planSummary(r),
        "approve",
        payload,
        "通过复核"
      );
    }
    return final(
      name === "finish" ? "确认提交" : "撤回单据",
      fields({ 单据: kinds[x.kind], 日期: x.day, 摘要: x.digest }),
      name,
      payload
    );
  }
  if (name === "request_close")
    return final(
      "申请月结",
      note("将提交 " + s.end + " 的全部凭证，请先核对工资、资产与业务台账。"),
      "request_close",
      {}
    );
  if (name === "monthClose") {
    const r = await api("month-review");
    return final(
      "复核月结",
      evidence(r) + note("确认后将锁定该月及此前期间。"),
      "close",
      { digest: r.凭证集摘要 },
      "确认锁定"
    );
  }
  if (name === "newVoucher") {
    const kinds = Object.fromEntries(
      ["资产", "负债", "权益", "成本", "收入", "费用"].map((x) => [x, x])
    );
    const side = (key, title) =>
      pair(field(key, title + "科目"), select(key + "Kind", "类别", kinds));
    return modal(
      "新增凭证",
      pair(
        field("day", "凭证日期", "date", today()),
        field("number", "凭证号")
      ) +
        side("debit", "借方") +
        side("credit", "贷方") +
        field("amount", "金额（元）") +
        note("借贷双方金额相等。如需多行分录，请在数据中心导入凭证。"),
      btn("manualPreview", "检查凭证")
    );
  }
  if (["upload", "template"].includes(name)) {
    const template = name === "template";
    return modal(
      template ? "表格模板预检" : "凭证导入",
      choose("选择 .csv 或 .xlsx 文件，最多 8 MiB", ".xlsx,.csv") +
        (template
          ? editor(await api("examples", { kind: "template" }))
          : note(
              "单张正式凭证表，列为日期、凭证号、科目、类别、借方、贷方。表内金额用元，最多两位小数。"
            )),
      btn("filePreview", template ? "预检并登记有效模板" : "检查凭证", name)
    );
  }
  if (name === "filePreview" || name === "manualPreview") {
    let f;
    if (name === "manualPreview") {
      const amount = val("amount"),
        day = val("day"),
        number = val("number");
      if (!day || day.slice(0, 7) < s.start || day.slice(0, 7) > s.end)
        throw new Error("请选择当前期间内的日期");
      if (!/^\d{1,12}(?:\.\d{1,2})?$/.test(amount) || !/[1-9]/.test(amount))
        throw new Error("请输入正金额，最多两位小数");
      if (
        !number ||
        !val("debit") ||
        !val("credit") ||
        val("debit") === val("credit")
      )
        throw new Error("请填写凭证号及两个不同的科目");
      const rows = [
        ["日期", "凭证号", "科目", "类别", "借方", "贷方"],
        [day, number, val("debit"), val("debitKind"), amount, ""],
        [day, number, val("credit"), val("creditKind"), "", amount],
      ];
      const csv = rows
        .map((row) =>
          row.map((v) => '"' + v.replaceAll('"', '""') + '"').join(",")
        )
        .join("\r\n");
      f = new File([csv], "voucher.csv");
    } else f = file("upload");
    const body = {
      file: await bytes(f),
      format: f.name.split(".").pop().toLowerCase(),
    };
    if (value === "template")
      return perform("template", { ...body, config: read() }, "模板预检结果");
    const r = await api("journal-preview", body);
    return final(
      "凭证导入预览",
      fields({
        月份: r.月份,
        凭证数: r.凭证数,
        "借方合计（元）": money(r.借方合计),
      }) + details(r.预览),
      "journal-import",
      { ...body, digest: r.摘要 },
      "确认入账"
    );
  }
  if (name === "pay") {
    const x = d.salary.batches[idx];
    const r = await api("salary-action", {
      action: "view",
      config: { batch: x.batch },
    });
    const reviewer = s.profile.role === "reviewer";
    modal(
      "工资批次 #" + x.batch,
      fields({
        月份: x.month,
        人数: x.count,
        实发合计: money(x.net),
        状态: x.status,
      }) +
        raw(r, "查看批次明细（金额为分）") +
        (reviewer
          ? choose("已审批后可上传银行回单 CSV", ".csv")
          : field("payday", "入账日期", "date", today())),
      button("payOp", "复算", "", "btn", "replay:" + x.batch) +
        (reviewer
          ? button("payOp", "核对回单", "", "btn", "reconcile:" + x.batch) +
            btn("payOp", "审批批次", "approve:" + x.batch)
          : btn("payOp", "生成凭证", "post-payroll:" + x.batch))
    );
    return;
  }
  if (name === "payOp") {
    const [action, n] = value.split(":"),
      config = { batch: Number(n) };
    if (action === "replay")
      return modal(
        "工资复算",
        details(await api("salary-action", { action, config }))
      );
    if (action === "reconcile") config.csv = await bytes(file("upload"));
    if (action === "post-payroll") config.date = val("payday");
    return final(
      "核对工资操作",
      fields({
        批次: n,
        操作: {
          approve: "审批",
          reconcile: "核对回单",
          "post-payroll": "生成工资凭证",
        }[action],
      }),
      "salary-action",
      { action, config }
    );
  }
  if (name === "snapshot")
    return modal(
      "审计快照 #" + value,
      details(await api("audit-show", { seq: idx }))
    );
  if (name === "openCase") {
    const x = d.monitor.risks[idx];
    return modal(
      "新建整改工单",
      note(x.text) +
        field("due", "整改期限", "date", today()) +
        field("reason", "核查说明", "text", x.text),
      btn("assign", "提交工单", idx)
    );
  }
  if (name === "assign") {
    const x = d.monitor.risks[idx];
    return perform(
      "case",
      {
        config: {
          request_id: crypto.randomUUID(),
          action: "open",
          scan: x.seq,
          finding: x.id,
          note: val("reason"),
          due: val("due"),
        },
      },
      "已登记整改工单"
    );
  }
  if (name === "case") {
    const r = d.cases.工单[idx],
      role = s.profile.role;
    const actions =
      role === "maker" && ["open", "returned"].includes(r.状态)
        ? [["submit", "提交整改"]]
        : role === "reviewer" && r.状态 === "submitted"
        ? [
            ["return", "退回"],
            ["verify", "复查通过"],
          ]
        : role === "auditor" && r.状态 === "verified"
        ? [["close", "关闭工单"]]
        : [];
    const proof =
      allowed("case-verify") && r.历史.some((e) => e.action === "submit");
    return modal(
      "整改记录",
      table(
        ["日期", "处理人", "动作", "说明"],
        r.历史.map((x) => [
          esc(x.as_of),
          esc(x.actor),
          esc(
            {
              open: "立项",
              submit: "提交",
              verify: "通过",
              return: "退回",
              close: "关闭",
            }[x.action]
          ),
          esc(x.note),
        ])
      ) +
        (actions.length
          ? field("reason", "处理说明") +
            field("caseDay", "处理日期", "date", today())
          : "") +
        (proof || actions[0]?.[0] === "submit"
          ? choose(proof ? "选择原件以核验摘要" : "上传整改证据")
          : ""),
      (proof ? button("caseVerify", "核对原件", "", "btn", idx) : "") +
        actions.map(([k, l]) => btn("caseAction", l, k + ":" + idx)).join("")
    );
  }
  if (name === "caseVerify") {
    const r = await api("case-verify", {
      case: d.cases.工单[idx].工单,
      file: await bytes(file("upload")),
    });
    return modal(r.一致 ? "原件摘要一致" : "原件摘要不一致", evidence(r));
  }
  if (name === "caseAction") {
    const [action, i] = value.split(":"),
      r = d.cases.工单[+i];
    const body = {
      day: val("caseDay"),
      config: {
        action,
        expected_seq: r.序号,
        case: r.工单,
        note: val("reason"),
        request_id: crypto.randomUUID(),
      },
    };
    if (action === "submit") body.file = await bytes(file("upload"));
    return perform("case", body, "已更新处理记录");
  }
  if (name === "dispatch")
    return final(
      "按筛查结果派单",
      note(
        "使用当前账套已验证的凭证，最多创建 10 张工单，整改期限 7 天。相同批次重复执行会复用结果。"
      ),
      "schedule-audit",
      { config: { limit: 10, due_days: 7 } },
      "扫描并派单"
    );
  if (name === "activate") {
    const x = d.monitor.models[idx];
    return final(
      "确认切换模型",
      fields({ 版本: x.version, 摘要: x.digest }),
      "model-activate",
      { config: { version: x.version, digest: x.digest } },
      "切换版本"
    );
  }
  if (name === "testRule")
    return modal(
      "离线规则试算",
      editor(await api("examples", { kind: "event" }), "event", "事件") +
        editor(
          d.subbook?.policy || (await api("examples", { kind: "policy" })),
          "config",
          "规则"
        ),
      btn("ruleResult", "运行试算")
    );
  if (name === "ruleResult")
    return modal(
      "规则命中结果",
      details(await api("rule-test", { config: read(), event: read("event") }))
    );
  if (name === "classify")
    return modal(
      "现金流分类",
      note(
        '按 年月/凭证号 指定经营、投资或筹资。例如 {"2026-09/记-0901":"经营"}。仅用于本次报表。'
      ) + editor(s.classify?.classifications || {}, "config", "分类映射"),
      btn("map", "应用分类")
    );
  if (name === "map") {
    const data = read();
    await api("statements", { config: { classifications: data } });
    s.classify = { classifications: data };
    dlg.close();
    return refresh();
  }
  if (name === "assumptions") {
    const a = s.assumptions || {};
    return modal(
      "压力测试假设",
      pair(
        field("horizon", "月数", "number", a.horizon ?? 3),
        field("delay", "回款延迟月数", "number", a.delay_months ?? 1)
      ) +
        pair(
          field("bp", "延迟比例（基点）", "number", a.delay_bps ?? 5000),
          field("cost", "成本增幅（基点）", "number", a.cost_bps ?? 1000)
        ) +
        field(
          "reserve",
          "最低现金储备（元）",
          "number",
          (a.reserve_fen ?? 0) / 100
        ) +
        editor(
          { contracts: a.contracts || [] },
          "config",
          "合同增量 · 金额为分"
        ),
      btn("applyAssumptions", "重新测算")
    );
  }
  if (name === "applyAssumptions") {
    const config = {
      contracts: read().contracts,
      horizon: +val("horizon"),
      delay_months: +val("delay"),
      delay_bps: +val("bp"),
      cost_bps: +val("cost"),
      reserve_fen: Math.round(+val("reserve") * 100),
    };
    await api("scenarios", { config });
    s.assumptions = config;
    s.scenario = 0;
    dlg.close();
    return refresh();
  }
  if (name === "jobs") {
    const job = d.jobs;
    return modal(
      "本机任务设置",
      field("time", "每日执行时间", "time", job.time || "09:00") +
        field("retries", "最多重试次数（0 至 3）", "number", job.retries ?? 2) +
        note("仅登录会话有效时运行，重试间隔 5 分钟。"),
      button("disable", "停用") + btn("enable", "启用任务")
    );
  }
  if (["disable", "enable"].includes(name)) {
    const config =
      name === "enable"
        ? { enabled: true, time: val("time"), retries: +val("retries") }
        : { enabled: false };
    await api("job-config", { config });
    return done(config.enabled ? "已启用" : "已停用");
  }
  throw new Error("无法识别该操作");
}
