// Offline integration check. Node 22.7+ runs the actual UI modules against a
// disposable Python Console via stdio. HTTP policy is tested separately in pytest.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";
import {
  api,
  state,
  titles,
  visible,
} from "../src/warden_agent/finance/console/ui.js";
import { view } from "../src/warden_agent/finance/console/views.js";
import {
  act,
  clearConfirmation,
} from "../src/warden_agent/finance/console/actions.js";

const child = spawn(
  process.argv[2] || "python",
  [
    "-X",
    "utf8",
    "-u",
    "-B",
    "-c",
    String.raw`
import json, sys
from pathlib import Path
from tempfile import TemporaryDirectory
from warden_agent.finance.console_demo import BOOK, seed
from warden_agent.finance.console_server import Console
with TemporaryDirectory() as root:
    p = Path(root)
    seed(p)
    app = Console(BOOK, p / "demo.db", demo_keys=p / "keys")
    for line in sys.stdin:
        args = json.loads(line)
        try:
            result = app.dispatch(*args)
            print(json.dumps([200, result], allow_nan=False))
        except (PermissionError, ValueError) as error:
            print(json.dumps([403, {"error": str(error)}]))
`,
  ],
  { stdio: ["pipe", "pipe", "inherit"] }
);
const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
const ended = new Promise((resolve, reject) => {
  child.on("error", reject);
  child.on("exit", resolve);
});
globalThis.fetch = async (path, options) => {
  assert.match(path, /^\/api\//);
  const sid = options.headers.Authorization?.slice(7) || "";
  child.stdin.write(
    JSON.stringify([sid, path.slice(5), JSON.parse(options.body)]) + "\n"
  );
  const { value, done } = await lines.next();
  assert.equal(done, false, "Temporary service exited early");
  const [status, result] = JSON.parse(value);
  return Response.json(result, { status });
};
// Only the data needed by the pure view functions and form adapters.
const inputs = {};
const dialog = {
  showModal() {
    this.open = true;
  },
  close() {
    this.open = false;
  },
};
globalThis.document = {
  querySelector(selector) {
    if (selector === "#dialog") return dialog;
    return { value: inputs[selector.slice(1)] };
  },
};
const run = async (name, value = "") => act(name, value, async () => {});
async function render(page) {
  state.page = page;
  const html = await view(page, (state.cache = {}));
  assert.doesNotMatch(html, /undefined|NaN/, "Bad view " + page);
  return html;
}
try {
  for (const role of ["reviewer", "maker", "auditor"]) {
    await api("login", { role });
    const pages = Object.keys(titles).filter(visible);
    assert.equal(pages.includes("salary"), role !== "auditor");
    assert.equal(pages.includes("ops"), role !== "maker");
    for (const page of pages) await render(page);
    if (role === "reviewer") {
      assert.match(await render("reports"), /876,555\.66/);
      const q = await api("ask", { query: "查2026年9月E001的工资" });
      assert.equal(q.query, "E001");
      assert.match(await render("salary"), /6,999\.52/);
      await run("pay", "0");
      assert.match(dialog.innerHTML, /工资/);
      await render("approval");
      await run("inspect", "0");
      assert.match(dialog.innerHTML, /通过复核/);
      await run("commit");
    }
    if (role === "maker") {
      await render("approval");
      assert.ok(state.cache.pending.rows[0].reviewed);
      await run("finish", "0");
      await run("commit");
      assert.equal((await api("pending")).rows.length, 0);
      assert.match(await render("ledger"), /新增凭证/);
      const before = state.cache.ledger.total;
      await run("newVoucher");
      Object.assign(inputs, {
        day: "2026-09-21",
        number: "表单-1",
        debit: "银行存款",
        credit: "利息收入",
        debitKind: "资产",
        creditKind: "收入",
        amount: "1.001",
      });
      await assert.rejects(run("manualPreview"), /两位小数/);
      inputs.amount = "100.01";
      await run("manualPreview");
      assert.match(dialog.innerHTML, /100\.01/);
      assert.equal((await api("ledger")).total, before);
      await run("commit");
      assert.equal((await api("ledger")).total, before + 1);
    }
    if (role === "auditor") {
      await assert.rejects(api("ask", { query: "查工资" }), /岗位/);
      assert.match(await render("cases"), /扫描派单/);
    }
    clearConfirmation();
    await api("logout");
    console.log(role, pages.length, "views OK");
  }
} finally {
  child.stdin.end();
  assert.equal(await ended, 0);
}
