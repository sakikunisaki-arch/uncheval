// Choosing the material and what to do with it.

import { button, check, doing, field, folded, h, icon, notice, redraw, show } from "./dom.js";
import { formatField } from "./format.js";
import { app, get, listen, post } from "./store.js";
import { length } from "./time.js";

const PRESETS = [15, 30, 60, 90];
const DEFAULTS = {
  digest: { seconds: 30, cuts: "", brief: "", use_transcript: true, use_vision: true },
  sort: { brief: "", use_transcript: true, use_vision: true, min_confidence: 70, handle_seconds: 1, min_drop_seconds: 2 },
};
const TEXTS = {
  digest: { words: "話の内容で選べます。聞き取りが悪いときは、外してください。", blind: "素材の全体から等間隔に取り出した、仮の案になります。" },
  sort: { words: "話の内容で見分けます。聞き取りが悪いときは、外してください。", blind: "見分けられず、すべて「要確認」に入ります。" },
};
const drafts = {}; // what was chosen and typed, until the work starts: a look at the settings must not lose it

export function connectionProblem() {
  const { connections, resolve } = app.state;
  const official = connections.official;
  if (["connecting", "off"].includes(official.state)) return { text: "Resolve につないでいます。", wait: true };
  if (official.state !== "ready") return { text: official.error || "Resolve につながりません。", help: official.state === "failed" ? ["DaVinci Resolve Studio を起動してください。", "環境設定 →「システム」→「一般」の「外部スクリプトに使用」を「ローカル」にしてください。"] : [] };
  if (resolve.error) return { text: resolve.error, help: ["DaVinci Resolve Studio が起動しているか、確認画面が開いたままになっていないかを見てください。"] };
  if (!resolve.state) return { text: "Resolve の状態を読んでいます。", wait: true };
  if (!resolve.state.project) return { text: "Resolve でプロジェクトを開いてください。", help: [] };
  return null;
}

export function startPage(area, kind, signal) {
  const draft = (drafts[kind] ??= { chosen: new Map(), values: { ...DEFAULTS[kind] }, project: null });
  const { chosen, values } = draft; // chosen: id -> details of the clip
  let page = null;
  let query = "";
  let formatChoice = null;

  const search = h("input", { type: "search", placeholder: "素材名で探す", "aria-label": "素材名で探す", oninput: () => {
    clearTimeout(search.timer);
    search.timer = setTimeout(() => ((query = search.value.trim()), load()), 250);
  } });
  const list = h("div", { class: "clips", role: "listbox", "aria-label": "素材", "aria-multiselectable": "true" });
  const form = h("div", { class: "start-form" });
  area.replaceChildren(h("div", { class: "start" },
    h("section", { class: "panel start-clips" }, h("header", { class: "panel-head" }, h("h1", {}, kind === "digest" ? "ダイジェストにする素材" : "整理する素材"), h("label", { class: "search" }, icon("search"), search)), list),
    h("section", { class: "panel start-side" }, form)));

  // These stay the same elements while the rest of the form is redrawn.
  const input = (key, props) => h("input", { value: values[key], class: "num short", type: "number", oninput: (event) => (values[key] = event.target.value), data: { focus: key }, ...props });
  const brief = h("textarea", { rows: 3, value: values.brief, data: { focus: "brief" }, placeholder: kind === "digest" ? "例: 本人の言葉を中心に。結末は明かさない" : "例: 職人へのインタビュー。手元の画は残したい", oninput: () => (values.brief = brief.value) });
  const seconds = input("seconds", { min: 2, max: 3600 });
  const wishes = kind === "digest"
    ? [field("長さ", h("span", { class: "row" }, seconds, "秒", h("span", { class: "row tight" }, PRESETS.map((n) => button(`${n}`, () => ((values.seconds = n), (seconds.value = n)), { small: true, kind: "quiet" }))))),
      field("カット数", h("span", { class: "row" }, input("cuts", { min: 0, max: 60, placeholder: "自動" }), "カット"), "空欄なら、長さに合わせて決めます。")]
    : [];
  const limits = kind === "sort" ? folded("切り過ぎを防ぐ設定",
    field("外す候補にする確信度", h("span", { class: "row" }, input("min_confidence", { min: 0, max: 100 }), "% 以上"), "これより低いものは「要確認」に入れます。"),
    field("のりしろ", h("span", { class: "row" }, input("handle_seconds", { min: 0, max: 10, step: 0.1 }), "秒"), "外す所の前後に、これだけ余分に残します。"),
    field("短すぎる所", h("span", { class: "row" }, input("min_drop_seconds", { min: 0, max: 60, step: 0.1 }), "秒未満は外さない"))) : null;

  async function load(more = false) {
    const problem = connectionProblem();
    if (problem) {
      page = null;
      drawForm();
      return show(list, h("div", { class: "empty" }, problem.wait ? h("i", { class: "spinner" }) : null, h("p", {}, problem.text), problem.help?.length ? h("ol", {}, problem.help.map((t) => h("li", {}, t))) : null, problem.wait ? null : h("div", { class: "row" }, button("つなぎ直す", (event) => doing(event.currentTarget, () => post("/api/refresh?retry=true")), { kind: "primary" }), h("a", { class: "btn quiet", href: "#/settings/resolve" }, "接続の設定"))));
    }
    if (!page) show(list, h("div", { class: "empty" }, h("i", { class: "spinner" }), h("p", {}, "素材を読んでいます。")));
    try {
      const next = await get(`/api/clips?q=${encodeURIComponent(query)}&offset=${more ? page.clips.length : 0}`, { signal });
      page = more ? { ...next, clips: [...page.clips, ...next.clips] } : next;
      drawList();
    } catch (error) {
      if (!signal.aborted) show(list, h("div", { class: "empty" }, h("p", {}, error.message), button("もう一度読む", () => load())));
    }
  }

  function drawList() {
    if (!page.clips.length) return show(list, h("div", { class: "empty" }, h("p", {}, query ? `「${query}」に合う素材はありません。` : "メディアプールに、映像の素材がありません。")));
    let folder = null;
    const rows = [];
    for (const clip of page.clips) {
      const path = clip.folder.join(" / ");
      if (path !== folder) rows.push(h("h2", { class: "bin" }, path || "マスター"));
      folder = path;
      const why = clip.unusable ? "形式を読めない素材" : !clip.format ? "映像なし" : clip.frames === 1 ? "静止画" : "";
      const on = chosen.has(clip.id);
      rows.push(h("button", { type: "button", class: `clip ${on ? "on" : ""}`, role: "option", "aria-selected": String(on), disabled: Boolean(why), data: { focus: clip.id }, title: clip.name, onclick: (event) => pick(clip, event.ctrlKey || event.metaKey) },
        h("span", { class: "clip-name" }, clip.name),
        why ? h("span", { class: "clip-why" }, why) : [h("span", { class: "clip-format" }, clip.format.label), h("span", { class: "num clip-length" }, length(clip.frames, clip.nominal))]));
    }
    if (page.clips.length < page.total) rows.push(button(`続きを表示（残り ${page.total - page.clips.length}）`, (event) => doing(event.currentTarget, () => load(true)), { kind: "quiet" }));
    redraw(list, rows);
  }

  async function pick(clip, add) {
    if (chosen.has(clip.id) && (add || chosen.size === 1)) chosen.delete(clip.id);
    else {
      if (!add) chosen.clear();
      chosen.set(clip.id, clip);
    }
    formatChoice = null;
    drawList();
    drawForm();
    if (chosen.has(clip.id)) await read(clip);
  }

  /** Look at the clip itself: is there a transcript, can its format be used? */
  async function read(clip) {
    let details;
    try {
      details = { ...(await get(`/api/clips/${encodeURIComponent(clip.id)}`, { signal })), read: true };
    } catch (error) {
      if (signal.aborted) return;
      details = { ...clip, problem: error.message };
    }
    if (chosen.has(clip.id)) chosen.set(clip.id, details);
    drawForm();
  }

  function drawForm() {
    const clips = [...chosen.values()];
    if (!clips.length) {
      return show(form, h("div", { class: "empty" }, h("p", {}, connectionProblem() ? "Resolve につながると、素材を選べます。" : kind === "digest" ? "左の一覧から素材を選んでください。" : "左の一覧から素材を選んでください。Ctrl キーを押しながら選ぶと、まとめて整理できます。")));
    }
    const model = app.llm;
    const told = clips.filter((c) => c.transcript?.segments);
    const silent = clips.filter((c) => c.read && !(values.use_transcript && c.transcript?.segments));
    const reading = clips.some((c) => !c.read && !c.problem);
    const sees = Boolean(model?.vision);
    const words = told.length ? check("Resolve の文字起こしを使う", values.use_transcript, (on) => ((values.use_transcript = on), drawForm()), `${TEXTS[kind].words}${told.length < clips.length && !reading ? `ほかの ${clips.length - told.length} 本には、文字起こしがありません。` : ""}`) : null;
    const vision = check("静止画も見て判断する", values.use_vision && sees, (on) => ((values.use_vision = on), drawForm()), sees ? "画の見どころと、テロップの強さを別々に評価します。" : !model || model.error ? "画像を読めるモデルにつながると使えます。" : "いまのモデルは画像を読めないため、使えません。");
    vision.box.disabled = !sees;
    vision.box.dataset.focus = "use_vision";
    if (words) words.box.dataset.focus = "use_transcript";
    const blind = silent.length && !(sees && values.use_vision) && !model?.error;
    const format = kind === "digest" && clips.length === 1 ? formatField(clips[0], formatChoice, (value) => (formatChoice = value)) : null;
    const ready = !reading && !clips.some((c) => c.problem);
    const go = (byHand) => (event) => doing(event.currentTarget, () => begin(byHand));
    redraw(form,
      h("div", { class: "start-chosen" }, clips.length === 1 ? h("h2", { title: clips[0].name }, clips[0].name) : h("h2", {}, `${clips.length} 本を順番に処理`),
        h("p", {}, reading ? "素材の情報を読んでいます。" : clips.length === 1 ? [clips[0].format.label, `${clips[0].start_tc} – ${clips[0].end_tc}`, told.length ? `文字起こし ${told[0].transcript.segments} 区間` : clips[0].read ? "文字起こしなし" : ""].filter(Boolean).join("　") : clips.map((c) => c.name).join("、"))),
      clips.filter((c) => c.problem).map((c) => notice("error", `${c.name}: ${c.problem}`)),
      wishes,
      format && field("タイムラインの設定", format.el, "プロジェクトの設定に関係なく、この設定で作ります。"),
      field("伝えておくこと", brief),
      words,
      vision,
      blind ? notice("warn", `${silent.length < clips.length ? `${silent.length} 本は、` : ""}文字起こしも静止画も使わないため、${TEXTS[kind].blind}${sees ? "" : "画像を読めるモデルにつなぐと、画を見て判断できます。"}`) : null,
      limits,
      model?.error ? notice("warn", `モデルを使えません。${model.error.message}`, [h("a", { class: "btn small", href: "#/settings/model" }, "モデルの設定")]) : null,
      h("div", { class: "start-actions" },
        button(kind === "digest" ? "案を作る" : "見分ける", go(false), { kind: "primary", disabled: !ready || Boolean(model?.error) }),
        button(kind === "digest" ? "モデルを使わずに選ぶ" : "モデルを使わずに判定する", go(true), { disabled: !ready })),
      h("p", { class: "quiet" }, "ここでは素材を読むだけです。Resolve には何も書き込みません。"));
  }

  async function begin(byHand) {
    const params = { ...values, cuts: values.cuts || 0, use_vision: values.use_vision && Boolean(app.llm?.vision) };
    const { ids } = await post("/api/jobs", { kind, clips: [...chosen.keys()], params, format: formatChoice, by_hand: byHand });
    delete drafts[kind];
    location.hash = `#/${kind}/${ids[0]}`;
  }

  const again = () => {
    const now = app.state.resolve.state?.project?.id || null;
    if (now !== draft.project) {
      draft.project = now;
      chosen.clear();
      page = null;
      drawForm();
    }
    if (!page) load();
  };
  listen("connections", again, signal);
  listen("resolve", again, signal);
  listen("state", again, signal);
  listen("llm", () => !form.contains(document.activeElement) && drawForm(), signal);
  drawForm();
  again();
}
