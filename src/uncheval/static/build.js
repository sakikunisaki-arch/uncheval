// From the plan to a timeline in Resolve: what will change, permission, and the measured result.

import { ask, button, doing, field, h, notice, openDialog, options, show } from "./dom.js";
import { formatField } from "./format.js";
import { api, post } from "./store.js";

const rows = (list) => h("dl", { class: "facts" }, list.map((row) => [h("dt", {}, row.label), h("dd", {}, row.value)]));

/** `byXml`: Resolve reads the same XML that can be exported. */
export function openBuild(job, byXml = false) {
  const { id, kind, view } = job;
  const params = view.params;
  let scope = byXml ? "xml" : "review";
  let shown = null;
  let latest = 0;
  const summary = h("div", { class: "build-shown", "aria-live": "polite" });
  const accept = button("作成する", (event) => doing(event.currentTarget, create), { kind: "primary", disabled: true });

  async function refresh(change) {
    const turn = ++latest;
    accept.disabled = true;
    try {
      if (change) job.show(await api("PATCH", `/api/jobs/${id}`, change));
      if (document.activeElement !== start) start.value = job.view.start_tc; // ";" or ":" follows the format
      const answer = await post(`/api/jobs/${id}/preview`, { scope });
      if (turn !== latest) return;
      shown = answer;
      show(summary,
        shown.errors.map((text) => notice("error", text)),
        shown.warnings.map((text) => notice("warn", text)),
        h("h3", {}, `プロジェクト「${shown.project}」に作るもの`), rows(shown.changes),
        h("h3", {}, "変えないもの"), h("ul", { class: "plain" }, shown.keeps.map((text) => h("li", {}, text))));
      accept.disabled = shown.errors.length > 0;
    } catch (error) {
      if (turn === latest) show(summary, notice("error", error.message));
    }
  }

  async function create() {
    dialog.close();
    job.show(await post(`/api/jobs/${id}/build`, { ticket: shown.ticket, scope }));
  }

  // The right side follows while typing, so that the button is never pressed on an old state.
  let waiting = 0;
  const typed = (change) => {
    accept.disabled = true;
    clearTimeout(waiting);
    waiting = setTimeout(() => refresh(change()), 350);
  };
  const name = h("input", { type: "text", value: view.name, maxlength: 120, oninput: () => typed(() => ({ name: name.value })) });
  const start = h("input", { type: "text", class: "num tc", value: view.start_tc, oninput: () => typed(() => ({ start_tc: start.value })) });
  const format = formatField(view.clip, view.format, (value) => refresh({ format: value || view.clip.format }));
  const number = (key, label, note) => {
    const input = h("input", { type: "number", class: "num short", min: 0, max: 5, step: 0.01, value: params[key], oninput: () => typed(() => ({ params: { [key]: input.value } })) });
    return field(label, h("span", { class: "row" }, input, "秒"), note);
  };
  const sound = h("select", { onchange: () => refresh({ params: { audio: sound.value } }) }, options([["auto", "おまかせ（モノ2本ならステレオにまとめる）"], ["stereo", "CH1・2 をステレオにまとめる"], ["keep", "素材のトラックのまま"]], params.audio));
  const kinds = h("div", { class: "choices", role: "radiogroup", "aria-label": "作るもの" }, [
    ["review", "確認用（おすすめ）", "全部を並べ、外す候補は無効クリップにします。理由はマーカーに書くので、いつでも戻せます。"],
    ["short", "外す候補を抜いた版", "外す候補を抜いて詰めます。残した所と要確認の所が入ります。"],
  ].map(([key, label, note]) => h("label", { class: "choice" }, h("input", { type: "radio", name: "scope", value: key, checked: key === scope, onchange: () => ((scope = key), refresh()) }), h("span", {}, label, h("small", {}, note)))));

  const dialog = openDialog({
    title: byXml ? "XML で Resolve に反映" : "Resolve に新しいタイムラインを作成",
    wide: true,
    body: h("div", { class: "build" },
      h("div", { class: "stack" }, byXml && h("p", {}, `書き出すのと同じ内容の XML を Resolve に読み込ませて、新しいタイムラインを作ります。${kind === "sort" ? "外す候補は除いて並べます。" : ""}`), kind === "sort" && !byXml && kinds, field("名前", name), field("設定", format.el), field("開始タイムコード", start),
        kind === "digest" && !byXml && [field("音声", sound), number("crossfade_seconds", "音のつなぎ", "編集点ごとの短いクロスフェード。0 で付けません。"), number("fade_out_seconds", "末尾のフェードアウト")]),
      summary),
    footer: [button("やめる", () => dialog.close()), accept],
  });
  refresh();
}

/** What Resolve really has now, compared with the plan. */
export function resultNotices(job) {
  const { build, leftovers } = job.view;
  const discard = ({ timeline }, label) => button(label, async (event) => {
    const el = event.currentTarget;
    if (await ask({ title: "タイムラインを削除します", text: `Resolve のタイムライン「${timeline.name}」を削除します。手を加えていた場合は、それも消えます。`, yes: "削除する", danger: true })) doing(el, async () => job.show(await post(`/api/jobs/${job.id}/discard`, { timeline_id: timeline.id })));
  }, { small: true });
  const left = leftovers.map((x) => notice("error", `作りかけのタイムライン「${x.timeline.name}」が Resolve に残っています。`, [discard(x, "作りかけを削除")]));
  if (!build) return left;
  const details = button("照合の内容", () => openDialog({ title: "予定と、Resolve から読み戻した数値", body: report(build), wide: true }), { small: true });
  const wrong = build.checks.filter((c) => !c.ok);
  const text = build.ok
    ? `「${build.timeline.name}」を作成しました。Resolve から読み戻した数値は、${build.checks.length} 項目とも予定どおりです。${build.outdated ? "その後に内容が変わっています。反映するには、もう一度作成してください。" : "ライブ保存が有効だと自動保存されます。無効のときは、残すなら Resolve で保存してください。"}`
    : `「${build.timeline.name}」を作成しましたが、予定と違うところがあります（${wrong.map((c) => c.label).join("、")}）。`;
  return [...left, notice(build.ok ? "ok" : "error", text, [details, discard(build, "このタイムラインを削除")])];
}

export function report(build) {
  return h("div", { class: "stack" },
    h("table", { class: "table" }, h("thead", {}, h("tr", {}, ["項目", "予定", "実際", ""].map((t) => h("th", {}, t)))),
      h("tbody", {}, build.checks.map((c) => h("tr", { class: c.ok ? "" : "bad" }, h("td", {}, c.label), h("td", { class: "num" }, c.expected), h("td", { class: "num" }, c.actual), h("td", {}, c.ok ? "一致" : "不一致"))))),
    build.cuts.length ? h("table", { class: "table num" }, h("thead", {}, h("tr", {}, ["カット", "位置", "素材 IN", "長さ", ""].map((t) => h("th", {}, t)))),
      h("tbody", {}, build.cuts.map((c) => h("tr", { class: c.ok ? "" : "bad" }, h("td", {}, c.n), h("td", {}, c.ok ? c.actual_in : `${c.expected_in} → ${c.actual_in || "なし"}`), h("td", {}, c.ok ? c.actual_source : `${c.expected_source} → ${c.actual_source || "なし"}`), h("td", {}, c.ok ? c.actual_length : `${c.expected_length} → ${c.actual_length || "なし"}`), h("td", {}, c.ok ? "一致" : c.problem))))) : null);
}
