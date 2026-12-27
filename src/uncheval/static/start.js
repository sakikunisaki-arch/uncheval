// Choosing the material and what to do with it.

import { button, check, doing, field, folded, h, icon, notice, options, redraw, show } from "./dom.js";
import { formatField } from "./format.js";
import { language, t } from "./i18n.js";
import { app, get, listen, post } from "./store.js";
import { length } from "./time.js";

const PRESETS = [15, 30, 60, 90];
const DEFAULTS = {
  digest: { seconds: 30, cuts: "", brief: "", use_transcript: true, use_vision: true },
  sort: { brief: "", use_transcript: true, use_vision: true, min_confidence: 70, handle_seconds: 1, min_drop_seconds: 2 },
};
const USUAL_SPEECH = language === "ja" ? "ja" : "auto";
const TEXTS = {
  digest: { words: t("話の内容で選べます。"), blind: t("素材の全体から等間隔に取り出した、仮の案になります。") },
  sort: { words: t("話の内容で見分けます。"), blind: t("見分けられず、すべて「要確認」に入ります。") },
};
const drafts = {}; // what was chosen and typed, until the work starts: a look at the settings must not lose it

export function connectionProblem() {
  const { connections, resolve } = app.state;
  const official = connections.official;
  if (["connecting", "off"].includes(official.state)) return { text: t("Resolve につないでいます。"), wait: true };
  if (official.state !== "ready") return { text: official.error || t("Resolve につながりません。"), help: official.state === "failed" ? [t("DaVinci Resolve Studio を起動してください。"), t("環境設定 →「システム」→「一般」の「外部スクリプトに使用」を「ローカル」にしてください。")] : [] };
  if (resolve.error) return { text: resolve.error, help: [t("DaVinci Resolve Studio が起動しているか、確認画面が開いたままになっていないかを見てください。")] };
  if (!resolve.state) return { text: t("Resolve の状態を読んでいます。"), wait: true };
  if (!resolve.state.project) return { text: t("Resolve でプロジェクトを開いてください。"), help: [] };
  return null;
}

export function startPage(area, kind, signal) {
  const draft = (drafts[kind] ??= { chosen: new Map(), values: { speech: USUAL_SPEECH, ...DEFAULTS[kind] }, project: null });
  const { chosen, values } = draft; // chosen: id -> details of the clip
  let page = null;
  let query = "";
  let formatChoice = null;

  const search = h("input", { type: "search", placeholder: t("素材名で探す"), "aria-label": t("素材名で探す"), oninput: () => {
    clearTimeout(search.timer);
    search.timer = setTimeout(() => ((query = search.value.trim()), load()), 250);
  } });
  const list = h("div", { class: "clips", role: "listbox", "aria-label": t("素材##list"), "aria-multiselectable": "true" });
  const form = h("div", { class: "start-form" });
  area.replaceChildren(h("div", { class: "start" },
    h("section", { class: "panel start-clips" }, h("header", { class: "panel-head" }, h("h1", {}, kind === "digest" ? t("ダイジェストにする素材") : t("整理する素材")), h("label", { class: "search" }, icon("search"), search)), list),
    h("section", { class: "panel start-side" }, form)));

  // These stay the same elements while the rest of the form is redrawn.
  const input = (key, props) => h("input", { value: values[key], class: "num short", type: "number", oninput: (event) => (values[key] = event.target.value), data: { focus: key }, ...props });
  const brief = h("textarea", { rows: 3, value: values.brief, data: { focus: "brief" }, placeholder: kind === "digest" ? t("例: 本人の言葉を中心に。結末は明かさない") : t("例: 職人へのインタビュー。手元の画は残したい"), oninput: () => (values.brief = brief.value) });
  const seconds = input("seconds", { min: 2, max: 3600 });
  const wishes = kind === "digest"
    ? [field(t("長さ"), h("span", { class: "row" }, seconds, t("秒"), h("span", { class: "row tight" }, PRESETS.map((n) => button(`${n}`, () => ((values.seconds = n), (seconds.value = n)), { small: true, kind: "quiet" }))))),
      field(t("カット数"), h("span", { class: "row" }, input("cuts", { min: 0, max: 60, placeholder: t("自動##count") }), t("カット##count")), t("空欄なら、長さに合わせて決めます。"))]
    : [];
  const limits = kind === "sort" ? folded(t("切り過ぎを防ぐ設定"),
    field(t("外す候補にする確信度"), h("span", { class: "row" }, input("min_confidence", { min: 0, max: 100 }), t("% 以上")), t("これより低いものは「要確認」に入れます。")),
    field(t("のりしろ"), h("span", { class: "row" }, input("handle_seconds", { min: 0, max: 10, step: 0.1 }), t("秒")), t("外す所の前後に、これだけ余分に残します。")),
    field(t("短すぎる所"), h("span", { class: "row" }, input("min_drop_seconds", { min: 0, max: 60, step: 0.1 }), t("秒未満は外さない")))) : null;

  async function load(more = false) {
    const problem = connectionProblem();
    if (problem) {
      page = null;
      drawForm();
      return show(list, h("div", { class: "empty" }, problem.wait ? h("i", { class: "spinner" }) : null, h("p", {}, problem.text), problem.help?.length ? h("ol", {}, problem.help.map((t) => h("li", {}, t))) : null, problem.wait ? null : h("div", { class: "row" }, button(t("つなぎ直す"), (event) => doing(event.currentTarget, () => post("/api/refresh?retry=true")), { kind: "primary" }), h("a", { class: "btn quiet", href: "#/settings/resolve" }, t("接続の設定")))));
    }
    if (!page) show(list, h("div", { class: "empty" }, h("i", { class: "spinner" }), h("p", {}, t("素材を読んでいます。"))));
    try {
      const next = await get(`/api/clips?q=${encodeURIComponent(query)}&offset=${more ? page.clips.length : 0}`, { signal });
      page = more ? { ...next, clips: [...page.clips, ...next.clips] } : next;
      drawList();
    } catch (error) {
      if (!signal.aborted) show(list, h("div", { class: "empty" }, h("p", {}, error.message), button(t("もう一度読む"), () => load())));
    }
  }

  function drawList() {
    if (!page.clips.length) return show(list, h("div", { class: "empty" }, h("p", {}, query ? t`「${query}」に合う素材はありません。` : t("メディアプールに、映像の素材がありません。"))));
    let folder = null;
    const rows = [];
    for (const clip of page.clips) {
      const path = clip.folder.join(" / ");
      if (path !== folder) rows.push(h("h2", { class: "bin" }, path || t("マスター")));
      folder = path;
      const why = clip.unusable ? t("形式を読めない素材") : !clip.format ? t("映像なし") : clip.frames === 1 ? t("静止画") : "";
      const on = chosen.has(clip.id);
      rows.push(h("button", { type: "button", class: `clip ${on ? "on" : ""}`, role: "option", "aria-selected": String(on), disabled: Boolean(why), data: { focus: clip.id }, title: clip.name, onclick: (event) => pick(clip, event.ctrlKey || event.metaKey) },
        h("span", { class: "clip-name" }, clip.name),
        why ? h("span", { class: "clip-why" }, why) : [h("span", { class: "clip-format" }, clip.format.label), h("span", { class: "num clip-length" }, length(clip.frames, clip.nominal))]));
    }
    if (page.clips.length < page.total) rows.push(button(t`続きを表示（残り ${page.total - page.clips.length}）`, (event) => doing(event.currentTarget, () => load(true)), { kind: "quiet" }));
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

  /** Look at the clip itself: does it have sound, can its format be used? */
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
      return show(form, h("div", { class: "empty" }, h("p", {}, connectionProblem() ? t("Resolve につながると、素材を選べます。") : kind === "digest" ? t("左の一覧から素材を選んでください。") : t("左の一覧から素材を選んでください。Ctrl キーを押しながら選ぶと、まとめて整理できます。"))));
    }
    const model = app.llm;
    const { speech_problem: deaf } = app.state;
    const silent = clips.filter((c) => c.read && !(values.use_transcript && !deaf && c.sound));
    const reading = clips.some((c) => !c.read && !c.problem);
    const sees = Boolean(model?.vision);
    const words = check(t("音声を文字に起こして使う"), values.use_transcript && !deaf, (on) => ((values.use_transcript = on), drawForm()), deaf ? t`${deaf}README の「文字起こし」にある手順で用意すると、使えます。` : t`${TEXTS[kind].words}このパソコンの中で書き起こします（Whisper large-v3）。初めての素材は、数分かかります。`);
    words.box.disabled = Boolean(deaf);
    const spoken = h("select", { data: { focus: "speech" }, onchange: () => (values.speech = spoken.value) }, options(Object.entries(app.state.speech_languages).map(([key, name]) => [key, name || t("自動で見分ける")]), values.speech));
    const vision = check(t("静止画も見て判断する"), values.use_vision && sees, (on) => ((values.use_vision = on), drawForm()), sees ? t("画の見どころと、テロップの強さを別々に評価します。") : !model || model.error ? t("画像を読めるモデルにつながると使えます。") : t("いまのモデルは画像を読めないため、使えません。"));
    vision.box.disabled = !sees;
    vision.box.dataset.focus = "use_vision";
    words.box.dataset.focus = "use_transcript";
    const blind = silent.length && !(sees && values.use_vision) && !model?.error;
    const format = kind === "digest" && clips.length === 1 ? formatField(clips[0], formatChoice, (value) => (formatChoice = value)) : null;
    const ready = !reading && !clips.some((c) => c.problem);
    const go = (byHand) => (event) => doing(event.currentTarget, () => begin(byHand));
    redraw(form,
      h("div", { class: "start-chosen" }, clips.length === 1 ? h("h2", { title: clips[0].name }, clips[0].name) : h("h2", {}, t`${clips.length} 本を順番に処理`),
        h("p", {}, reading ? t("素材の情報を読んでいます。") : clips.length === 1 ? [clips[0].format.label, `${clips[0].start_tc} – ${clips[0].end_tc}`, clips[0].read && !clips[0].sound ? t("音声なし") : ""].filter(Boolean).join("　") : clips.map((c) => c.name).join(t("、")))),
      clips.filter((c) => c.problem).map((c) => notice("error", `${c.name}: ${c.problem}`)),
      wishes,
      format && field(t("タイムラインの設定"), format.el, t("プロジェクトの設定に関係なく、この設定で作ります。")),
      field(t("伝えておくこと"), brief),
      words,
      values.use_transcript && !deaf && field(t("話されている言語"), spoken),
      vision,
      blind ? notice("warn", t`${silent.length < clips.length ? t`${silent.length} 本は、` : ""}文字起こしも静止画も使わないため、${TEXTS[kind].blind}${sees ? "" : t("画像を読めるモデルにつなぐと、画を見て判断できます。")}`) : null,
      limits,
      model?.error ? notice("warn", t`モデルを使えません。${model.error.message}`, [h("a", { class: "btn small", href: "#/settings/model" }, t("モデルの設定"))]) : null,
      h("div", { class: "start-actions" },
        button(kind === "digest" ? t("案を作る") : t("見分ける"), go(false), { kind: "primary", disabled: !ready || Boolean(model?.error) }),
        button(kind === "digest" ? t("モデルを使わずに選ぶ") : t("モデルを使わずに判定する"), go(true), { disabled: !ready })),
      h("p", { class: "quiet" }, t("ここでは素材を読むだけです。Resolve には何も書き込みません。")));
  }

  async function begin(byHand) {
    const params = { ...values, cuts: values.cuts || 0, use_transcript: values.use_transcript && !app.state.speech_problem, use_vision: values.use_vision && Boolean(app.llm?.vision) };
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
