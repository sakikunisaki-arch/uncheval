// The cuts of a digest beside the transcript they come from.

import { button, check, h, icon, options, redraw, show } from "./dom.js";
import { t } from "./i18n.js";
import { api, picture, pictureInView, post } from "./store.js";
import { clipTc, length } from "./time.js";

const ROLES = ["導入", "題名", "話題", "画", "山場", "見せ場", "締め"];

export function digestBody(job) {
  let view = null;
  let selected = null; // id of a cut
  let range = null; // [anchor, end] line numbers in the transcript
  let query = "";
  let only = false;
  let dragged = null;

  const cutsHead = h("header", { class: "panel-head" });
  const story = { theme: h("strong", {}), summary: h("p", {}), parts: h("ol", {}) };
  const about = h("section", { class: "panel outline", hidden: true, "aria-label": t("全体要約") },
    h("h2", {}, t("全体要約")), h("div", {}, story.theme, story.summary, h("details", {}, h("summary", {}, t("この要約から考えた構成")), story.parts)));
  const cuts = h("div", { class: "cuts", role: "list", "aria-label": t("カット##list"), onkeydown: cutKeys });
  const search = h("input", { type: "search", placeholder: t("言葉で探す"), "aria-label": t("文字起こしを探す"), oninput: () => ((query = search.value.trim()), drawLines()) });
  const onlyBox = check(t("候補だけ"), false, (on) => ((only = on), drawLines()));
  const add = button(t("カットに加える"), () => addLines(), { small: true, icon: "plus", title: t("選んだ行をカットに加える（Enter）") });
  const lines = h("div", { class: "lines", role: "listbox", "aria-multiselectable": "true", onkeydown: lineKeys });
  const linesTitle = h("h2", {});
  const searchBox = h("label", { class: "search" }, icon("search"), search);
  const el = h("div", { class: "digest" }, about, h("div", { class: "split" },
    h("section", { class: "panel column" }, cutsHead, cuts),
    h("section", { class: "panel column" }, h("header", { class: "panel-head" }, linesTitle, searchBox, onlyBox, h("span", { class: "grow" }), add), lines)));

  const plan = () => view.plan.cuts;
  const usedBy = () => {
    const map = new Map();
    plan().forEach((cut, i) => {
      for (let n = cut.line_from; n <= cut.line_to; n += 1) map.set(n, [...(map.get(n) || []), { cut, i }]);
    });
    return map;
  };

  // -- changing the plan ------------------------------------------------------------------------

  // The new list is worked out when its turn comes, so that quick clicks add up.
  const save = (make, fit = false) => job.change(() => api("PUT", `/api/jobs/${job.id}/plan`, { cuts: make([...plan()]).map(({ id, start, end, locked, role }) => ({ id, start, end, locked, role })), fit }));
  const alter = (id, change) => save((list) => list.map((cut) => (cut.id === id ? { ...cut, ...change(cut) } : cut)));
  const move = (id, by) => save((list) => {
    const from = list.findIndex((cut) => cut.id === id);
    const to = Math.max(0, Math.min(list.length - 1, from + by));
    if (from >= 0) list.splice(to, 0, ...list.splice(from, 1));
    return list;
  });
  function remove(id) {
    const at = plan().findIndex((cut) => cut.id === id);
    selected = (plan()[at + 1] || plan()[at - 1])?.id || null;
    save((list) => list.filter((cut) => cut.id !== id));
  }
  const trim = (id, side, by) => alter(id, (cut) => {
    const start = Math.max(0, cut.start + (side === "in" ? by : 0));
    const end = Math.min(view.clip.frames, cut.end + (side === "out" ? by : 0));
    return end > start ? { start, end } : {};
  });
  async function addLines() {
    if (!range) return;
    const [a, b] = [Math.min(...range), Math.max(...range)];
    const at = plan().findIndex((cut) => cut.id === selected);
    const before = new Set(plan().map((cut) => cut.id));
    await job.change(() => post(`/api/jobs/${job.id}/cuts`, { line_from: a, line_to: b, position: at < 0 ? null : at + 1 }));
    const made = plan().find((cut) => !before.has(cut.id));
    if (made) select(made.id);
  }

  // -- the cuts ---------------------------------------------------------------------------------

  function select(id, { focus = false } = {}) {
    selected = id;
    const cut = plan().find((c) => c.id === id);
    range = cut ? [cut.line_from, cut.line_to] : range;
    drawCuts();
    drawLines();
    job.drawMap();
    const row = cuts.querySelector(`[data-focus="${id}"]`);
    row?.scrollIntoView({ block: "nearest" });
    if (focus) row?.focus({ preventScroll: true });
    if (cut) lines.querySelector(`[data-line="${cut.line_from}"]`)?.scrollIntoView({ block: "center" });
  }

  function cutKeys(event) {
    if (event.target !== event.target.closest(".cut")) return;
    const at = plan().findIndex((cut) => cut.id === selected);
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (step && event.altKey) move(selected, step);
    else if (step && plan()[at + step]) select(plan()[at + step].id, { focus: true });
    else if (event.key === "Delete" || event.key === "Backspace") remove(selected);
    else if (event.key.toLowerCase() === "l" && at >= 0) lock(selected);
    else if (!step) return;
    event.preventDefault();
  }

  const lock = (id) => alter(id, (cut) => ({ locked: !cut.locked }));

  function cutRow(cut, i, all) {
    const on = cut.id === selected;
    const tone = cut.kind === "speech" ? "teal" : "blue";
    const tool = (name, label, run, props = {}) => {
      const b = button("", (event) => (event.stopPropagation(), run()), { icon: name, title: label, small: true, ...props });
      b.dataset.focus = `${cut.id}-${name}`;
      return b;
    };
    const nudge = (side, by) => {
      const b = button(`${by > 0 ? "+" : "−"}${Math.abs(by)}`, (event) => (event.stopPropagation(), trim(cut.id, side, by)), { small: true, title: t`${side === "in" ? "IN" : "OUT"} を ${Math.abs(by)} フレーム${by > 0 ? t("後ろ") : t("前")}へ` });
      b.dataset.focus = `${cut.id}-${side}${by}`;
      return b;
    };
    const role = h("select", { class: "role", "aria-label": t("役割"), data: { focus: `${cut.id}-role` }, onclick: (event) => event.stopPropagation(), onchange: () => alter(cut.id, () => ({ role: role.value })) }, options(ROLES.map((r) => [r, t(r)]), cut.role));
    const still = h("img", { class: "still", alt: "", loading: "lazy" });
    const words = cut.text || (!view.heard && cut.reason) || unspoken();
    const middle = cut.kind === "speech" ? Math.min(cut.end - 1, cut.start + Math.round(view.clip.nominal / 2)) : Math.round((cut.start + cut.end) / 2);
    const row = h("div", { class: `cut ${on ? "on" : ""}`, role: "listitem", tabindex: on || (!selected && i === 0) ? 0 : -1, "aria-current": on ? "true" : undefined, data: { focus: cut.id },
      onclick: (event) => !event.target.closest("button, select") && select(cut.id, { focus: true }),
      ondragover: (event) => {
        if (!dragged || dragged === cut.id) return;
        event.preventDefault();
        const below = event.offsetY > row.offsetHeight / 2;
        row.classList.toggle("drop-below", below);
        row.classList.toggle("drop-above", !below);
      },
      ondragleave: () => row.classList.remove("drop-above", "drop-below"),
      ondrop: (event) => {
        event.preventDefault();
        const from = all.findIndex((c) => c.id === dragged);
        const to = i + (row.classList.contains("drop-below") ? 1 : 0);
        move(dragged, (to > from ? to - 1 : to) - from);
      } },
      h("div", { class: `cut-no ${tone}`, draggable: "true", title: t("ドラッグで並べ替え"), ondragstart: (event) => ((dragged = cut.id), event.dataTransfer.setData("text/plain", cut.id)), ondragend: () => (dragged = null) }, i + 1),
      still,
      h("div", { class: "cut-main" },
        h("div", { class: "cut-line" }, role, h("span", { class: "num" }, `${cut.source_in} – ${cut.source_out}`), h("strong", { class: "num" }, cut.length), cut.locked && h("span", { class: "locked", title: t("長さを固定中") }, icon("lock"))),
        h("p", { class: "cut-text" }, words),
        cut.reason && cut.reason !== words && h("p", { class: "cut-why" }, cut.reason),
        cut.notes.map((text) => h("p", { class: "cut-note" }, icon("warn"), text)),
        on && h("div", { class: "cut-tools" },
          ["in", "out"].map((side) => h("span", {}, side.toUpperCase(), [-10, -1, 1, 10].map((by) => nudge(side, by)))),
          h("span", {},
            tool(cut.locked ? "lock" : "unlock", cut.locked ? t("長さの固定を解く（L）") : t("長さを固定する（L）"), () => lock(cut.id)),
            tool("up", t("前へ（Alt+↑）"), () => move(cut.id, -1), { disabled: i === 0 }),
            tool("down", t("後ろへ（Alt+↓）"), () => move(cut.id, 1), { disabled: i === all.length - 1 }),
            tool("remove", t("外す（Delete）"), () => remove(cut.id))))));
    picture(still, job.id, middle, 192);
    return row;
  }

  function drawCuts() {
    const { difference, total, cuts: list } = view.plan;
    const off = difference === 0 ? t("ぴったり") : difference > 0 ? t`${view.plan.difference_label} 長い` : t`${view.plan.difference_label.replace("-", "")} 足りない`;
    const target = h("input", { type: "number", class: "num short", min: 2, max: 3600, value: view.params.seconds, "aria-label": t("目標の長さ（秒）"), data: { focus: "target" }, onchange: () => job.change(() => api("PATCH", `/api/jobs/${job.id}`, { params: { seconds: target.value } })) });
    const fit = button(t("長さを合わせる"), () => save((list) => list, true), { small: true, disabled: !list.length || difference === 0, title: t("固定していないカットの前後を伸び縮みさせます") });
    redraw(cutsHead, h("h2", {}, t`カット ${list.length}`), h("span", { class: "num total" }, total), h("span", { class: difference ? "caution" : "exact" }, list.length ? off : ""), h("span", { class: "grow" }), h("label", { class: "row" }, t("目標"), target, t("秒")), fit);
    redraw(cuts, list.length ? list.map(cutRow) : h("div", { class: "empty" }, h("p", {}, t("まだカットがありません。")), h("p", {}, t`右の${view.heard ? t("文字起こしから行") : t("一覧から画")}を選び、「カットに加える」を押してください。`)));
  }

  /** What the model took the whole programme to be about, before it chose any cut. */
  function drawAbout() {
    about.hidden = !view.outline;
    if (!view.outline) return;
    const { theme, summary, parts } = view.outline;
    const holding = parts.map((_, i) => plan().flatMap((cut, k) => (cut.parts?.includes(i + 1) ? [k + 1] : [])));
    const known = holding.some((list) => list.length); // older plans do not say
    story.theme.textContent = theme;
    story.summary.textContent = summary;
    show(story.parts, parts.map((part, i) => h("li", {}, h("b", {}, t(part.role)), part.tells, known && h("span", { class: "outline-cuts" }, holding[i].length ? t`カット ${holding[i].join(t("・"))}##uses` : t("カットなし")))));
  }

  // -- the transcript, or stills in even steps when there is none ------------------------------------

  /** Without a transcript nobody knows whether something is said, so nothing is claimed about it. */
  const unspoken = (now = view) => (now.heard ? t("発話のない画") : t("画"));

  const shownLines = () => {
    const wanted = new Set(view.candidates.flatMap((c) => Array.from({ length: c.line_to - c.line_from + 1 }, (_, i) => c.line_from + i)));
    return view.lines.filter((line) => (!query || line.text.includes(query)) && (!only || wanted.has(line.n)));
  };

  function lineKeys(event) {
    const rows = shownLines();
    const at = rows.findIndex((line) => line.n === range?.[1]);
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (step && rows[at + step]) choose(rows[at + step].n, event.shiftKey, true);
    else if (event.key === "Enter") addLines();
    else if (!step) return;
    event.preventDefault();
  }
  function choose(n, extend, focus) {
    range = extend && range ? [range[0], n] : [n, n];
    drawLines();
    const row = lines.querySelector(`[data-line="${n}"]`);
    row?.scrollIntoView({ block: "nearest" });
    if (focus) row?.focus({ preventScroll: true });
  }

  function drawLines() {
    const used = usedBy();
    const best = new Map();
    for (const c of view.candidates) for (let n = c.line_from; n <= c.line_to; n += 1) if (!best.has(n) || best.get(n).score < c.score) best.set(n, c);
    const [a, b] = range ? [Math.min(...range), Math.max(...range)] : [0, -1];
    const rows = shownLines();
    add.disabled = !range;
    linesTitle.textContent = view.heard ? t("文字起こし") : t("画の一覧");
    lines.setAttribute("aria-label", linesTitle.textContent);
    lines.classList.toggle("in-stills", !view.heard);
    searchBox.hidden = !view.heard;
    redraw(lines, rows.length ? rows.map((line) => {
      const marks = used.get(line.n) || [];
      const idea = best.get(line.n);
      const on = line.n >= a && line.n <= b;
      return h("div", { class: `line ${on ? "on" : ""} ${line.kind}`, role: "option", "aria-selected": String(on), tabindex: line.n === (range?.[1] ?? rows[0].n) ? 0 : -1, data: { line: line.n, focus: `line-${line.n}` }, onclick: (event) => choose(line.n, event.shiftKey, true), ondblclick: () => addLines() },
        h("span", { class: "line-marks" }, marks.map(({ cut, i }) => h("i", { class: `chip ${cut.kind === "speech" ? "teal" : "blue"}` }, i + 1))),
        h("span", { class: "num line-tc" }, line.tc),
        !view.heard && pictureInView(h("img", { class: "still", alt: "" }), job.id, Math.floor((line.start + line.end) / 2), 192),
        h("span", { class: "line-text" }, line.kind === "speech" ? line.text : `${view.heard ? t("発話なし") : t("長さ")} ${line.length}`,
          idea && !marks.length && h("small", {}, idea.kind === "picture" && idea.picture === null ? idea.reason : t`候補 ${idea.score} 点　${[...new Set([idea.role && t(idea.role), idea.what, idea.reason])].filter(Boolean).join("　")}`),
          line.unreliable && h("small", { class: "caution" }, t("聞き取りが不確か"))));
    }) : h("div", { class: "empty" }, h("p", {}, query ? t`「${query}」を含む行はありません。` : t("候補はありません。"))));
  }

  // -- the map ----------------------------------------------------------------------------------------

  return {
    el,
    reset: () => ((selected = null), (range = null)),
    draw(next) {
      view = next;
      if (!plan().some((cut) => cut.id === selected)) selected = null;
      drawAbout();
      drawCuts();
      drawLines();
    },
    pick: (id) => select(id, { focus: true }),
    seek(frame) {
      const line = view.lines.find((x) => frame >= x.cell_start && frame < x.cell_end);
      if (!line) return;
      choose(line.n, false, true);
      lines.querySelector(`[data-line="${line.n}"]`)?.scrollIntoView({ block: "center" });
    },
    describe({ frame, key }) {
      const now = view || job.view;
      if (key) {
        const cut = now.plan.cuts.find((c) => c.id === key);
        return cut && [h("b", { class: "num" }, `${cut.source_in}　${cut.length}`), h("span", {}, cut.text || unspoken(now))];
      }
      if (frame === undefined) return null;
      const line = now.lines.find((x) => frame >= x.cell_start && frame < x.cell_end);
      return [h("b", { class: "num" }, clipTc(now.clip, frame)), h("span", {}, line?.text || (now.lines.length && now.heard ? t("発話なし") : ""))];
    },
    map(next, heads) {
      view = next;
      const { cuts: list, total_frames: total, target_frames: room, difference } = next.plan;
      show(heads.source, h("strong", {}, t("素材")), h("span", { class: "num" }, length(next.clip.frames, next.clip.nominal)));
      show(heads.out, h("strong", {}, t("提案")), h("span", { class: "num" }, next.plan.total), h("span", { class: difference ? "caution" : "" }, list.length ? (difference ? t`目標 ${next.params.seconds}秒` : t("ぴったり")) : ""));
      let at = 0;
      const parts = list.map((cut, i) => {
        const size = cut.end - cut.start;
        at += size;
        return { key: cut.id, from: cut.start, to: cut.end, tone: cut.kind === "speech" ? "teal" : "blue", label: `${i + 1} ${t(cut.role)}`, title: cut.length, at: at - size, until: at };
      });
      return { clip: next.clip, lines: next.lines, parts, selected: new Set([selected]), out: { frames: total, room, scale: "own" } };
    },
  };
}
