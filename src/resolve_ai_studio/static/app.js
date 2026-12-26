// Start of the interface: the header, the pages and the keys that work everywhere.

import { chatPage } from "./chat.js";
import { button, doing, h, notice, openPanel, options, redraw } from "./dom.js";
import { guidedPage } from "./guided.js";
import { modelProblem, saveConfig, settingsPage } from "./settings.js";
import { connectionProblem } from "./start.js";
import { app, checkModel, connect, listen, post, reload } from "./store.js";

const main = document.getElementById("main");
let page = null;

// -- pages -----------------------------------------------------------------------------------------

function route() {
  const [, name = "digest", id] = location.hash.split("/");
  page?.abort();
  page = new AbortController();
  document.querySelector(".popover")?.close();
  document.querySelector(".menu")?.remove();
  app.tab = name;
  for (const tab of document.querySelectorAll(".tab")) {
    const on = tab.dataset.tab === name;
    tab.classList.toggle("current", on);
    on ? tab.setAttribute("aria-current", "page") : tab.removeAttribute("aria-current");
  }
  if (name === "chat") return chatPage(main, page.signal);
  if (name === "settings") return settingsPage(main, id, page.signal);
  const kind = name === "sort" ? "sort" : "digest";
  if (!id) {
    const open = app.state.resolve.state?.project?.id;
    const jobs = app.state.jobs.filter((job) => job.kind === kind && (!open || job.project.id === open));
    const last = jobs.find((job) => ["working", "queued", "building"].includes(job.state)) || jobs[0];
    return location.replace(`#/${kind}/${last ? last.id : "new"}`);
  }
  return guidedPage(main, kind, id === "new" ? "" : id, page.signal);
}

// -- header ------------------------------------------------------------------------------------------

const resolveButton = h("button", { type: "button", class: "state", "aria-haspopup": "dialog", onclick: () => openPanel(resolveButton, resolvePanel) });
const modelButton = h("button", { type: "button", class: "state", "aria-haspopup": "dialog", onclick: () => openPanel(modelButton, modelPanel) });
const settingsLink = h("a", { class: "btn quiet", href: "#/settings", title: "設定（Ctrl+,）" }, "設定");

function drawStatus() {
  const problem = connectionProblem();
  const now = app.state.resolve.state;
  const fmt = now?.timeline?.format || now?.project?.format;
  resolveButton.replaceChildren(h("i", { class: `dot ${problem ? (problem.wait ? "connecting" : "failed") : "ready"}` }), h("span", { class: "state-name" }, problem ? (problem.wait ? "Resolve に接続中" : now ? "プロジェクトなし" : "Resolve 未接続") : now.project.name), fmt && !problem ? h("small", {}, fmt.label) : "");
  resolveButton.title = problem ? "" : now.timeline ? `開いているタイムライン: ${now.timeline.name}` : "開いているタイムラインはありません";
  const llm = app.llm;
  const labels = { offline: "モデルサーバーなし", auth: "トークンが必要", choose: "モデルを選ぶ", not_loaded: "モデル未読み込み", external: "外部サーバー" };
  modelButton.replaceChildren(h("i", { class: `dot ${!llm ? "connecting" : llm.error ? "failed" : "ready"}` }), h("span", { class: "state-name" }, !llm ? "モデルを確認中" : llm.error ? labels[llm.error.code] || "モデルを使えません" : llm.current.name || llm.current.id));
}

function resolvePanel(close) {
  const problem = connectionProblem();
  const now = app.state.resolve.state;
  const row = (k, v) => [h("dt", {}, k), h("dd", {}, v)];
  return [
    h("h2", {}, "DaVinci Resolve"),
    problem ? notice(problem.wait ? "info" : "error", [h("p", {}, problem.text), problem.help?.length ? h("ol", {}, problem.help.map((t) => h("li", {}, t))) : null]) : null,
    now?.project ? h("dl", { class: "facts" }, row("プロジェクト", now.project.name), row("プロジェクトの設定", now.project.format?.label || "不明"), row("タイムライン", now.timeline?.name || "開いていません"), now.timeline ? row("タイムラインの設定", now.timeline.format?.label || "不明") : null) : null,
    now?.project ? h("p", { class: "quiet" }, "新しいタイムラインは、プロジェクトの設定ではなく、使う素材の設定に合わせて作ります。") : null,
    h("div", { class: "row" }, button("最新の状態にする", (event) => doing(event.currentTarget, () => post("/api/refresh?retry=true")), { small: true }), h("a", { class: "btn small quiet", href: "#/settings/resolve", onclick: close }, "接続の設定")),
  ];
}

function modelPanel(close, draw) {
  const llm = app.llm;
  const pick = h("select", { "aria-label": "使うモデル", onchange: (event) => doing(event.currentTarget, async () => (await saveConfig({ llm_model: pick.value }), await checkModel(), draw())) },
    options([["", "読み込み済みのモデルを使う"], ...(llm?.models || []).map((m) => [m.id, `${m.name || m.id}${m.loaded === false ? "　未読み込み" : ""}`])], app.state.config.llm_model));
  const row = (k, v) => [h("dt", {}, k), h("dd", {}, v)];
  return [
    h("h2", {}, "モデル"),
    llm?.error ? modelProblem(llm) : null,
    llm?.models.length ? pick : null,
    llm?.current ? h("dl", { class: "facts" }, row("文脈の長さ", `${llm.context.toLocaleString()} トークン${llm.context_known ? "" : "（推定）"}`), row("画像", llm.vision ? "読める" : "読めない"), row("接続先", llm.url)) : null,
    h("div", { class: "row" }, button("確認し直す", (event) => doing(event.currentTarget, async () => (await checkModel(true), draw())), { small: true }), h("a", { class: "btn small quiet", href: "#/settings/model", onclick: close }, "モデルの設定")),
  ];
}

// -- messages that concern the whole app -----------------------------------------------------------------

let hidden = false;
let offline = false;
function drawNotices() {
  const rows = app.state.problems.map((text) => notice("warn", text));
  const old = app.state.outdated;
  if (old.length && !hidden && app.tab === "chat") rows.push(notice("info", `前の版の既定値のままの設定があります（${old.map((o) => o.label).join("、")}）。`, [h("a", { class: "btn small", href: "#/settings/chat" }, "確かめる"), button("あとで", () => ((hidden = true), drawNotices()), { small: true, kind: "quiet" })]));
  if (offline) rows.push(notice("error", "アプリの内部とつながっていません。このまま戻らない場合は、ウィンドウを閉じて起動し直してください。"));
  redraw(document.getElementById("notices"), rows);
}

// -- start ---------------------------------------------------------------------------------------------

addEventListener("hashchange", () => (route(), drawNotices()));
addEventListener("keydown", (event) => {
  if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
  const to = { 1: "#/digest", 2: "#/sort", 3: "#/chat", ",": "#/settings" }[event.key];
  if (!to || document.querySelector("dialog[open]")) return;
  event.preventDefault();
  location.hash = to;
});

let last = 0;
async function look(retry) {
  if (document.hidden || Date.now() - last < (retry ? 5000 : 18000)) return;
  last = Date.now();
  await post(`/api/refresh?retry=${retry}`).catch(() => {});
  if (retry || app.llm?.error) checkModel(retry);
}

async function start() {
  document.getElementById("status").replaceChildren(resolveButton, modelButton, settingsLink);
  try {
    await reload();
  } catch (error) {
    main.replaceChildren(h("div", { class: "empty" }, h("p", {}, error.message)));
    return;
  }
  for (const topic of ["state", "connections", "resolve", "llm", "config"]) listen(topic, drawStatus);
  for (const topic of ["state", "config"]) listen(topic, drawNotices);
  let timer = 0;
  const line = (off) => ((offline = off), drawNotices());
  listen("line", (on) => {
    clearTimeout(timer);
    if (on) offline && line(false);
    else timer = setTimeout(() => line(true), 4000); // short gaps are normal
  });
  drawStatus();
  route();
  drawNotices();
  connect();
  checkModel();
  addEventListener("focus", () => look(true));
  setInterval(() => look(false), 20000);
}
start();
