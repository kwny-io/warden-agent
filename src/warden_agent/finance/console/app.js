import {
  $,
  state as s,
  esc,
  icon,
  logo,
  titles,
  groups,
  visible,
  button,
  modal,
  toast,
  error,
  api,
  bytes,
} from "./ui.js";
import { view } from "./views.js";
import { act, clearConfirmation } from "./actions.js";

const root = $("#root");
let current = 0;
function frame() {
  const p = s.profile;
  root.innerHTML = `<aside>${logo}<nav>${groups
    .map(
      ([title, ...list]) =>
        `<h4>${title}</h4>${list
          .filter(visible)
          .map(
            (key) =>
              `<button data-go="${key}">${icon(key)}${titles[key]}</button>`
          )
          .join("")}`
    )
    .join("")}</nav><div class="online"><i></i>本地运行中 <small>${
    p.backend
  }</small></div></aside>
 <button id="veil" data-act="menu" aria-label="收起菜单"></button>
 <main><header><button id="menubtn" data-act="menu" aria-label="导航菜单">${icon(
   "menu"
 )}</button>
 <div class="company">${icon("company", 19)}<b>${esc(p.book)}</b>${
    p.demo ? "<span>演示账套</span>" : ""
  }</div>
 <form id="ask">${icon(
   "search",
   17
 )}<input aria-label="本地查询" placeholder="查工资、凭证或经营数据…" maxlength="128"><kbd>/</kbd></form>
 <button class="icon-btn" data-act="askMobile" id="askMobile" aria-label="输入查询">${icon(
   "search",
   20
 )}</button>
 <button data-go="${
   visible("approval") ? "approval" : "cases"
 }" aria-label="我的待办" class="icon-btn">${icon(
    "bell",
    20
  )}<i id="remind" hidden></i></button>
 <button data-act="profile" class="profile"><span class="avatar">${esc(
   p.actor[0]
 )}</span><span>${esc(p.actor)}<small>${s.roles[p.role]}</small></span>${icon(
    "down",
    14
  )}</button>
 </header>
 <div id="page"><div id="heading"></div><div id="content" aria-live="polite"></div></div></main>`;
}
function month(value) {
  return value.replace("-", " 年 ") + " 月";
}
export async function refresh() {
  const seq = ++current;
  document.body.classList.remove("expanded");
  document.title = titles[s.page] + " · Warden 财务";
  document
    .querySelectorAll("nav button")
    .forEach((el) => el.classList.toggle("active", el.dataset.go === s.page));
  $("#heading").innerHTML = `<h1>${
    titles[s.page]
  }</h1><div class="tools"><button class="btn period" data-act="period">${icon(
    "calendar",
    17
  )}${
    s.start === s.end
      ? month(s.end)
      : s.start.replace("-", ".") + " – " + s.end.replace("-", ".")
  }${icon(
    "down",
    14
  )}</button><button class="btn" data-act="refresh" aria-label="刷新" title="刷新">${icon(
    "refresh",
    16
  )}</button>${
    s.page === "home" ? button("quick", "快捷操作", "plus", "primary") : ""
  }</div>`;
  const target = $("#content");
  target.setAttribute("aria-busy", "true");
  try {
    const data = {};
    const html = await view(s.page, data);
    if (current === seq) {
      s.cache = data;
      target.innerHTML = html;
    }
  } catch (e) {
    if (current === seq)
      target.innerHTML = `<div class="box message">${icon("risk")}${esc(
        e.message
      )} ${button("refresh", "重新加载")}</div>`;
  } finally {
    if (seq === current) target.removeAttribute("aria-busy");
  }
}
export async function navigate(page) {
  if (!Object.hasOwn(titles, page) || !visible(page)) page = "home";
  s.page = page;
  s.query = "";
  s.pageNo = 1;
  s.tab = "";
  s.scenario = 0;
  $("#dialog").close();
  if (location.hash !== "#" + page) history.pushState(null, "", "#" + page);
  window.scrollTo(0, 0);
  await refresh();
}
async function signIn(body) {
  const p = await api("login", body);
  if (!p.demo) {
    const dt = new Date();
    s.start = dt.getFullYear() + "-01";
    s.end = dt.getFullYear() + "-" + String(dt.getMonth() + 1).padStart(2, "0");
  }
  frame();
  await navigate(location.hash.slice(1));
}
function login() {
  root.innerHTML = `<div class="login"><section>${logo}<h1>登录财务工作台</h1><p>选择当前账套的个人凭据。身份由本机账库验证。</p><form id="login"><input required type="file" accept=".key" aria-label="个人凭据"><button class="primary">登录账套 ${icon(
    "arrow"
  )}</button></form></section></div>`;
}
async function ask(text) {
  const q = text.trim();
  if (!q) throw new Error("请输入要查询的内容");
  const result = await api("ask", { query: q });
  s.scenario = 0;
  s.start = result.start;
  s.end = result.end;
  s.query = result.query || "";
  s.pageNo = 1;
  s.tab = "";
  s.page =
    {
      overview: "home",
      statements: "reports",
      scenarios: "forecast",
      compare: "budget",
    }[result.action] || result.action;
  $("#dialog").close();
  history.pushState(null, "", "#" + s.page);
  window.scrollTo(0, 0);
  await refresh();
  toast("查询已应用 · " + q);
}
async function execute(name, value) {
  const d = $("#dialog");
  if (name === "close") return d.close();
  if (name === "menu") return document.body.classList.toggle("expanded");
  if (name === "refresh") return refresh();
  if (name === "period") {
    modal(
      "选择会计期间",
      `<div class="pair"><label>起始月份<input type="month" id="start" value="${
        s.start
      }"></label><label>截止月份<input type="month" id="end" value="${
        s.end
      }"></label></div><div class="tools">${[1, 3, 6, 12]
        .map((n) =>
          button("range", n === 1 ? "当月" : "近 " + n + " 个月", "", "btn", n)
        )
        .join("")}</div>`,
      button("dateApply", "应用期间", "", "primary")
    );
    return;
  }
  if (name === "range") {
    const [year, month] = $("#end").value.split("-").map(Number);
    const date = new Date(year, month - Number(value), 1);
    $("#start").value =
      String(date.getFullYear()).padStart(4, "0") +
      "-" +
      String(date.getMonth() + 1).padStart(2, "0");
    return;
  }
  if (name === "dateApply") {
    const a = $("#start").value,
      b = $("#end").value,
      ord = (v) => Number(v.slice(0, 4)) * 12 + Number(v.slice(5));
    if (
      !a ||
      !b ||
      a > b ||
      ord(b) - ord(a) >= 120 ||
      a.length !== 7 ||
      b.length !== 7
    )
      throw new Error("请选择 1 至 120 个月的有效期间");
    s.start = a;
    s.end = b;
    s.pageNo = 1;
    s.scenario = 0;
    d.close();
    return refresh();
  }
  if (name === "askMobile") {
    modal(
      "本地查询",
      '<form id="askBox"><input aria-label="查询内容" placeholder="例如 查 2026 年 9 月的利润"></form>',
      button("ask", "查询", "search", "primary")
    );
    return;
  }
  if (name === "ask") return ask($("#askBox input").value);
  if (name === "profile") {
    const p = s.profile;
    modal(
      p.demo ? "切换演示岗位" : "我的账户",
      `<p>${esc(p.book)} · ${esc(p.actor)} · ${s.roles[p.role]}</p>
  ${
    p.demo
      ? `<div class="tools">${Object.entries(s.roles)
          .map(([k, v]) =>
            button("switch", v, "", k === p.role ? "primary" : "btn", k)
          )
          .join(
            ""
          )}</div><p>仅演示账套可切换岗位。退出服务后模拟数据会清除。</p>`
      : "<p>空闲 30 分钟自动退出，登录会话不保存到浏览器。</p>"
  }`,
      button("logout", "退出登录", "logout")
    );
    return;
  }
  if (name === "switch" || name === "logout") {
    const demo = s.profile.demo;
    await api("logout");
    current++;
    clearConfirmation();
    d.close();
    d.replaceChildren();
    s.profile = {};
    s.cache = {};
    s.assumptions = {};
    s.classify = {};
    s.start = "2026-04";
    s.end = "2026-09";
    $("#notice").hidden = true;
    if (name === "switch") return signIn({ role: value });
    if (demo) {
      root.innerHTML = `<div class="login"><section>${logo}<p>已退出演示账套</p>${button(
        "demo",
        "进入演示账套",
        "arrow",
        "primary"
      )}</section></div>`;
      return;
    }
    return login();
  }
  if (name === "demo") return signIn({ role: "reviewer" });
  return act(name, value, refresh, navigate);
}
document.addEventListener("click", async (e) => {
  const el = e.target.closest("button[data-act],button[data-go]");
  if (
    !el ||
    el.disabled ||
    ($("#content")?.getAttribute("aria-busy") === "true" &&
      el.closest("#content"))
  )
    return;
  el.disabled = true;
  try {
    if (el.dataset.go) await navigate(el.dataset.go);
    else await execute(el.dataset.act, el.dataset.value);
  } catch (ex) {
    error(ex);
  } finally {
    el.disabled = false;
  }
});
document.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    if (e.target.id === "login") {
      const file = $("#login input").files[0];
      const key = await bytes(file, 32);
      e.target.reset();
      await signIn({ key });
    }
    if (["ask", "askBox"].includes(e.target.id))
      await ask($("input", e.target).value);
    if (e.target.id === "filter") {
      s.query = $("input", e.target).value;
      s.pageNo = 1;
      await refresh();
    }
  } catch (ex) {
    error(ex);
  }
});
document.addEventListener("keydown", (e) => {
  if (
    e.key === "/" &&
    !$("#dialog").open &&
    !["INPUT", "TEXTAREA"].includes(e.target.tagName)
  ) {
    e.preventDefault();
    $("#ask input")?.focus();
  }
  if (e.key === "Escape") document.body.classList.remove("expanded");
});
window.addEventListener("popstate", () => {
  if (s.profile.role) navigate(location.hash.slice(1));
});
async function boot() {
  try {
    const mode = await (await fetch("/mode")).json();
    if (mode.demo) await signIn({ role: "reviewer" });
    else login();
  } catch (e) {
    root.innerHTML = `<div class="message">${esc(
      e.message
    )} · 请检查服务后重新加载</div>`;
  }
}
boot();
