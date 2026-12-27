// Free instructions. Everything the model wants to change is shown in words before it happens,
// and the timeline above is read back afterwards.

import { report } from "./build.js";
import { ask, button, doing, failed, h, icon, markdown, notice, openDialog, redraw, show } from "./dom.js";
import { t } from "./i18n.js";
import { app, get, listen, post } from "./store.js";
import { duration, length, tc } from "./time.js";

const EXAMPLES = [t("いま開いているタイムラインの構成を説明して"), t("メディアプールの素材と、それぞれの設定を一覧にして"), t("2番目のクリップを外して。後ろは詰めない")];
const STATES = { preparing: t("準備中"), waiting: t("確認待ち"), running: t("実行中"), done: t("完了"), failed: t("失敗"), denied: t("実行せず"), skipped: t("実行せず"), uncertain: t("結果不明") };

export function chatPage(root, signal) {
  const timeline = h("section", { class: "panel chat-timeline", "aria-label": t("開いているタイムライン") });
  const log = h("div", { class: "log", role: "log", "aria-label": t("会話"), tabindex: "0" });
  const input = h("textarea", { rows: 1, placeholder: t("編集の指示や質問"), "aria-label": t("メッセージ"), oninput: grow, onkeydown: (event) => {
    // While Japanese input is being converted, Enter confirms the word and must not send.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) (event.preventDefault(), send());
  } });
  const bar = h("div", { class: "composer-bar" });
  root.replaceChildren(h("div", { class: "chat" }, timeline, h("section", { class: "panel chat-log" }, log), h("section", { class: "panel composer" }, input, bar)));

  const items = new Map(); // entry id -> element
  const opened = new Set(); // details the user has opened
  let stick = true;
  log.addEventListener("scroll", () => (stick = log.scrollHeight - log.scrollTop - log.clientHeight < 60));
  const follow = () => stick && (log.scrollTop = log.scrollHeight);
  new ResizeObserver(follow).observe(log); // the timeline above appears later and takes some of the height

  function grow() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight + 2, 200)}px`;
  }
  async function send() {
    const text = input.value.trim();
    if (!text || app.state.chat.running) return;
    try {
      stick = true;
      await post("/api/chat/send", { text });
      input.value = "";
      grow();
    } catch (error) {
      failed(error);
    }
  }

  function drawBar() {
    const { running, can_continue: more, context, entries } = app.state.chat;
    const problem = app.llm?.error;
    const share = context?.limit ? Math.min(100, Math.round((context.used / context.limit) * 100)) : 0;
    redraw(bar,
      share ? h("span", { class: `context-use ${share > 75 ? "caution" : ""}`, title: t`コンテキスト ${context.used.toLocaleString()} / ${context.limit.toLocaleString()} トークン。いっぱいになると、古いやり取りから省略します。` }, h("i", { class: "meter" }, h("i", { css: { width: `${share}%` } })), t`コンテキスト ${share}%`) : null,
      problem ? h("span", { class: "caution" }, problem.message, " ", h("a", { href: "#/settings/model" }, t("モデルの設定"))) : h("span", { class: "quiet" }, t("Shift+Enter で改行")),
      h("span", { class: "grow" }),
      entries.length ? button(t("新しい会話"), async (event) => {
        const el = event.currentTarget;
        if (await ask({ title: t("会話を消して、新しく始めます"), text: t("いまの会話は残りません。Resolve のタイムラインは、そのままです。"), yes: t("新しく始める") })) doing(el, () => post("/api/chat/reset"));
      }, { kind: "quiet" }) : null,
      more && !running ? button(t("続ける"), (event) => doing(event.currentTarget, () => post("/api/chat/resume")), {}) : null,
      running ? button(t("停止"), (event) => doing(event.currentTarget, () => post("/api/chat/stop")), { kind: "stop" }) : button(t("送信"), send, { kind: "primary", disabled: Boolean(problem), title: t("送信（Enter）") }));
  }

  // -- the conversation ---------------------------------------------------------------------------

  const details = (key, label, content) => {
    const el = h("details", { open: opened.has(key), ontoggle: () => (el.open ? opened.add(key) : opened.delete(key)) }, h("summary", {}, label), content);
    return el;
  };

  function draw(entry) {
    const fresh = render(entry);
    const old = items.get(entry.id);
    const mark = old?.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
    if (old) old.replaceWith(fresh);
    else log.append(fresh);
    items.set(entry.id, fresh);
    if (mark) fresh.querySelector(`[data-focus="${mark}"]`)?.focus({ preventScroll: true });
    if (entry.type === "tool" && entry.state === "waiting" && entry.state !== old?.dataset.state) fresh.querySelector("[data-focus=accept]")?.scrollIntoView({ block: "nearest" });
    follow();
  }

  function render(entry) {
    if (entry.type === "user") return h("div", { class: "entry user" }, h("div", { class: "bubble" }, entry.text));
    if (entry.type === "assistant") {
      const thinking = entry.thinking && details(`${entry.id}-t`, entry.done || entry.text ? t("考えたこと") : t("考えています"), h("p", { class: "thinking" }, entry.thinking));
      const empty = !entry.text && !entry.thinking;
      return h("div", { class: "entry assistant", hidden: empty && entry.done }, thinking, entry.text ? h("div", { class: "prose" }, markdown(entry.text)) : null, empty ? h("p", { class: "quiet" }, h("i", { class: "spinner small" }), t(" 答えを待っています")) : null);
    }
    if (entry.type === "notice") return h("div", { class: `entry note ${entry.level}`, role: entry.level === "error" ? "alert" : undefined }, icon("warn"), h("p", {}, entry.text), ["offline", "auth", "choose", "not_loaded", "not_found", "external"].includes(entry.code) ? h("a", { class: "btn small", href: "#/settings/model" }, t("モデルの設定")) : null,
      ["limits", "no_tools"].includes(entry.code) ? h("a", { class: "btn small", href: "#/settings/resolve" }, t("接続の設定")) : null);
    return tool(entry);
  }

  function tool(entry) {
    const waiting = entry.state === "waiting";
    const change = entry.risk === "edit" || entry.risk === "danger";
    const facts = entry.rows?.length ? h("dl", { class: "facts" }, entry.rows.map((r) => [h("dt", {}, r.label), h("dd", {}, r.value)])) : null;
    const answer = (approved) => (event) => doing(event.currentTarget, () => post("/api/chat/approve", { entry: entry.id, approved }));
    const button2 = (label, approved, kind, mark) => {
      const b = button(label, answer(approved), { kind });
      b.dataset.focus = mark;
      return b;
    };
    const head = h("div", { class: "tool-head" },
      entry.state === "running" || entry.state === "preparing" ? h("i", { class: "spinner small" }) : icon({ done: "ok", waiting: "open" }[entry.state] || "warn"),
      h("strong", {}, entry.title), change ? h("span", { class: `risk ${entry.risk}` }, entry.risk_label) : null, h("span", { class: "grow" }), h("span", { class: "tool-state" }, STATES[entry.state], entry.state === "done" && entry.seconds >= 1 ? `　${duration(entry.seconds)}` : ""));
    const raw = details(`${entry.id}-r`, t("モデルとのやり取り"), h("pre", {}, h("code", {}, `${entry.name}\n${entry.raw || ""}${entry.result ? `\n\n${typeof entry.result === "string" ? entry.result : JSON.stringify(entry.result)}` : ""}`)));
    const outcome = [
      entry.summary ? h("p", { class: `tool-summary ${entry.state}` }, entry.summary) : null,
      entry.changes?.length ? h("ul", { class: "changes" }, entry.changes.map((c) => h("li", {}, c))) : null,
      entry.told ? details(`${entry.id}-w`, t("サーバーの説明（英語）"), h("p", { class: "quiet" }, entry.told)) : null,
      entry.report ? button(t("照合の内容"), () => openDialog({ title: t("予定と、Resolve から読み戻した数値"), body: report(entry.report), wide: true }), { small: true }) : null,
      entry.images?.length ? h("div", { class: "stills" }, entry.images.map((i) => h("figure", {}, h("img", { class: "still", src: `data:${i.mime};base64,${i.data}`, alt: "" }), i.label ? h("figcaption", {}, i.label) : null))) : null,
    ];
    if (!change) return h("div", { class: `entry tool quiet-tool ${entry.state}`, data: { state: entry.state } }, head, outcome, details(`${entry.id}-d`, t("内容"), [facts, raw]));
    return h("div", { class: `entry tool ${entry.state} ${waiting ? "waiting" : ""}`, data: { state: entry.state } }, head,
      entry.target ? h("p", { class: "tool-target" }, h("strong", {}, entry.target)) : null,
      facts,
      (waiting || entry.state === "running") && entry.warnings?.length ? h("ul", { class: "tool-warnings" }, entry.warnings.map((w) => h("li", {}, icon("warn"), w))) : null,
      waiting && entry.keeps?.length ? details(`${entry.id}-k`, t("変えないもの"), h("ul", { class: "plain" }, entry.keeps.map((k) => h("li", {}, k)))) : null,
      outcome,
      waiting ? h("div", { class: "row" }, button2(entry.verb, true, entry.risk === "danger" ? "danger" : "primary", "accept"), button2(t("実行しない"), false, "", "refuse"), h("span", { class: "quiet" }, entry.risk === "danger" ? t("この操作は、アプリからは元に戻せません。") : "")) : null,
      raw);
  }

  const limits = h("div");
  /** Before the first message: what the chat cannot do without its tool server. Later the answers say it. */
  function drawLimits() {
    const { state, error, unfit } = app.state.connections.primary;
    const text = state === "absent" || state === "failed" ? t`クリップの配置、移動、トリム、削除などの細かい編集は、いまは使えません。${error}` : unfit ? t`サーバーと合わないため、使えない編集操作が ${unfit} つあります。` : "";
    show(limits, text ? notice("warn", text, [h("a", { class: "btn small", href: "#/settings/resolve" }, t("接続の設定"))]) : null);
  }
  function drawLog() {
    items.clear();
    const { entries } = app.state.chat;
    log.replaceChildren();
    if (!entries.length) {
      log.append(h("div", { class: "empty chat-empty" }, h("h1", {}, t("開いているタイムラインを、言葉で編集します")), h("p", {}, t("変更の前に内容を確認できます。決まった手順の作業は、「ダイジェスト」と「素材整理」の方が確実です。")),
        h("div", { class: "examples" }, EXAMPLES.map((text) => h("button", { type: "button", class: "example", onclick: () => ((input.value = text), grow(), input.focus()) }, text))), limits));
      return;
    }
    for (const entry of entries) draw(entry);
    stick = true;
    follow();
  }

  // -- the open timeline ----------------------------------------------------------------------------

  let shown = "";
  let folded = false;
  /** Points at the clips that the waiting change is about. */
  function point() {
    const waiting = app.state.chat.entries.findLast((entry) => entry.state === "waiting");
    for (const el of timeline.querySelectorAll(".item")) {
      el.classList.toggle("meant", Boolean(waiting?.items?.includes(el.dataset.id)));
      el.classList.toggle("hit", Boolean(waiting?.hits?.includes(el.dataset.id)));
    }
  }
  async function loadTimeline() {
    const now = app.state.resolve.state?.timeline;
    if (!now) {
      shown = "";
      return show(timeline, h("p", { class: "quiet" }, app.state.resolve.state?.project ? t("開いているタイムラインはありません。") : t("Resolve につながると、開いているタイムラインがここに出ます。")));
    }
    try {
      const data = await get("/api/timelines/current", { signal });
      shown = `${now.id}:${now.start}:${now.end}`;
      drawTimeline(data);
    } catch (error) {
      if (!signal.aborted) show(timeline, h("p", { class: "quiet" }, error.message));
    }
  }
  function drawTimeline(data) {
    const fmt = data.format;
    const unit = fmt?.interlaced ? 2 : 1;
    const nominal = Math.round(Number(fmt?.fps || 24));
    const total = Math.max(1, data.end - data.start);
    const names = Object.keys(data.items);
    const number = (name) => Number(name.replace(/\D/g, ""));
    const kinds = { subtitle: ["ST", "grey", -1], video: ["V", "blue", -1], audio: ["A", "green", 1] };  // sign, colour, and which way the numbers go
    const lanes = Object.entries(kinds).flatMap(([kind, [sign, colour, way]]) => names.filter((n) => n.startsWith(kind)).sort((a, b) => way * (number(a) - number(b))).map((name) => ({ name, sign: sign + number(name), colour })));
    const place = (row) => ({ left: `${((row.start - data.start) / total) * 100}%`, width: `${((row.end - row.start) / total) * 100}%` });
    const at = (count) => tc(count / unit, nominal, fmt?.drop);
    const fold = button(folded ? t("開く") : t("たたむ"), () => ((folded = !folded), drawTimeline(data)), { kind: "quiet", small: true });
    fold.dataset.focus = "fold"; // its label changes
    redraw(timeline,
      h("header", { class: "row" }, h("h2", { title: data.name }, data.name), h("span", {}, fmt?.label || ""), h("span", { class: "num" }, length(total / unit, nominal)), h("span", { class: "grow" }), data.truncated ? h("span", { class: "caution" }, t("一部だけ表示")) : null, fold),
      folded ? null : h("div", { class: "tracks" }, lanes.map(({ name, sign, colour }) => h("div", { class: "track" }, h("span", { class: "track-name num", title: data.items[name].locked ? t`${sign} はロックされています` : undefined }, sign, data.items[name].locked ? icon("lock") : null), h("div", { class: "track-lane" }, data.items[name].rows.map((row) => h("div", { class: `item ${row.type === "transition" ? "joint" : colour} ${row.enabled === false ? "off" : ""}`, css: place(row), data: { id: row.id }, title: `${row.name}\n${at(row.start)} – ${at(row.end)}${row.enabled === false ? t("\n無効") : ""}` }, row.type === "transition" ? null : h("span", {}, row.name))))))));
    point();
  }

  listen("chat_entry", (entry) => {
    log.querySelector(".chat-empty")?.remove();
    draw(entry);
    if (entry.type !== "tool") return;
    point();
    if (entry.changes?.length && ["done", "uncertain"].includes(entry.state)) loadTimeline();
  }, signal);
  listen("chat_reset", drawLog, signal);
  listen("connections", drawLimits, signal);
  listen("chat_status", () => {
    drawBar();
    if (!app.state.chat.running) loadTimeline();
  }, signal);
  listen("llm", drawBar, signal);
  listen("state", () => (drawLimits(), drawLog(), drawBar(), loadTimeline()), signal);
  listen("resolve", () => {
    const now = app.state.resolve.state?.timeline;
    if (!now || shown !== `${now.id}:${now.start}:${now.end}`) loadTimeline();
  }, signal);
  drawLimits();
  drawLog();
  drawBar();
  show(timeline, h("p", { class: "quiet" }, t("タイムラインを読んでいます。")));
  loadTimeline();
  input.focus();
}
