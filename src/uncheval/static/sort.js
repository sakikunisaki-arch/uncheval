// Sorting material: the model suggests, a person decides, nothing is deleted.

import { button, check, doing, field, h, notice, openDialog, options, redraw, show } from "./dom.js";
import { t } from "./i18n.js";
import { api, get, picture, post } from "./store.js";
import { clipTc, duration, length } from "./time.js";

export const STAGES = { keep: t("残す"), check: t("要確認"), drop: t("外す候補") };
const TONES = { keep: "teal", check: "amber", drop: "off" };
const KEYS = { 1: "keep", 2: "check", 3: "drop", 0: null };
const FILTERS = [["drop", t("外す候補")], ["check", t("要確認")], ["keep", t("残す")], ["all", t("すべて")]];

export function sortBody(job, signal) {
  let view = null;
  let filter = "";
  let pinned = null; // lines shown by the filter; they stay in the list when their stage changes
  let byLine = false;
  let anchor = 0; // line numbers
  let cursor = 0;

  const bar = h("header", { class: "panel-head filters" });
  const list = h("div", { class: "blocks", role: "listbox", "aria-label": t("素材の区間"), "aria-multiselectable": "true" });
  const detail = h("section", { class: "panel detail", "aria-label": t("選んだ区間") });
  const el = h("div", { class: "split sort", onkeydown: keys }, h("section", { class: "panel column" }, bar, list), detail);

  // A row is a block, or a single line when judging line by line.
  const stageOf = (n) => view.blocks.find((b) => n >= b.line_from && n <= b.line_to);
  function rows() {
    const all = byLine || !view.blocks.length
      ? view.lines.map((line) => ({ ...(stageOf(line.n) || { stage: "check", reason: "なし", why: "", note: "", human: false }), line_from: line.n, line_to: line.n, source_in: line.tc, source_out: clipTc(view.clip, line.end), length: line.length, text: line.text, cut_in: line.cell_start, cut_out: line.cell_end, single: true }))
      : view.blocks;
    return pinned ? all.filter((row) => { for (let n = row.line_from; n <= row.line_to; n += 1) if (pinned.has(n)) return true; return false; }) : all;
  }
  const span = () => [Math.min(anchor, cursor), Math.max(anchor, cursor)];
  const inSpan = (row, [a, b]) => row.line_to >= a && row.line_from <= b;
  const chosen = () => rows().filter((row) => cursor && inSpan(row, span()));

  function setFilter(name) {
    filter = name;
    pinned = name === "all" ? null : new Set(view.blocks.filter((b) => b.stage === name).flatMap((b) => Array.from({ length: b.line_to - b.line_from + 1 }, (_, i) => b.line_from + i)));
    const first = rows()[0];
    anchor = cursor = first ? first.line_from : 0;
    draw();
    job.drawMap();
    list.scrollTop = 0;
  }

  // -- deciding -----------------------------------------------------------------------------------

  function decide(stage) {
    const picked = chosen();
    if (!picked.length || (stage === null && !picked.some((row) => row.human))) return;
    if (stage !== null) {
      const all = rows();
      const next = all[all.indexOf(all.find((row) => row.line_from === picked.at(-1).line_from)) + 1];
      if (next) anchor = cursor = next.line_from;
    }
    // Row by row: what the filter hides between them must not change.
    const ranges = picked.map((x) => [x.line_from, x.line_to]);
    job.change(() => post(`/api/jobs/${job.id}/decide`, { ranges, stage }));
  }

  function keys(event) {
    if (event.ctrlKey || event.metaKey || event.altKey || event.target.type === "number") return;
    const all = rows();
    const at = all.findIndex((row) => cursor >= row.line_from && cursor <= row.line_to);
    const step = { ArrowDown: 1, ArrowUp: -1, PageDown: 10, PageUp: -10 }[event.key];
    if (step) {
      const next = all[Math.max(0, Math.min(all.length - 1, at + step))];
      if (next) select(next.line_from, event.shiftKey);
    } else if (event.key in KEYS) decide(KEYS[event.key]);
    else return;
    event.preventDefault();
  }
  function select(line, extend) {
    cursor = line;
    if (!extend) anchor = line;
    draw();
    job.drawMap();
    const row = rowAt(line);
    row?.focus({ preventScroll: true });
    row?.scrollIntoView({ block: "nearest" });
  }
  const rowAt = (line) => list.querySelector(`[data-from="${rows().find((r) => line >= r.line_from && line <= r.line_to)?.line_from}"]`);

  // -- list ---------------------------------------------------------------------------------------

  function drawBar() {
    const s = view.summary;
    const all = rows();
    const done = all.filter((row) => row.human).length;
    const lines = check(t("一行ずつ"), byLine || !view.blocks.length, (on) => ((byLine = on), draw()));
    lines.box.disabled = !view.blocks.length;
    redraw(bar,
      s ? h("div", { class: "row tight", role: "tablist", "aria-label": t("表示する段階") }, FILTERS.map(([key, label]) =>
        h("button", { type: "button", role: "tab", class: `filter ${TONES[key] || ""}`, "aria-selected": String(filter === key), data: { focus: `filter-${key}` }, onclick: () => setFilter(key) }, h("i", { class: `swatch ${TONES[key] || ""}` }), label, h("span", { class: "num" }, key === "all" ? view.blocks.length : filter === key ? `${s.counts[key]}　${s.lengths[key]}` : s.counts[key]))))
        : h("h2", {}, t("行を選んで、残すか外すかを決めてください")),
      h("span", { class: "grow" }), s && h("span", { class: "quiet nowrap" }, t`確認済み ${done} / ${all.length}`), lines);
  }

  function drawList() {
    const all = rows();
    const range = span();
    const at = all.find((row) => cursor >= row.line_from && cursor <= row.line_to) || all[0];
    redraw(list, all.length ? all.map((row) => {
      const on = cursor > 0 && inSpan(row, range);
      return h("div", { class: `block ${TONES[row.stage]} ${on ? "on" : ""}`, role: "option", "aria-selected": String(on), tabindex: row === at ? 0 : -1, data: { from: row.line_from, focus: `row-${row.line_from}` }, onclick: (event) => select(row.line_from, event.shiftKey) },
        h("i", { class: `swatch ${view.blocks.length ? TONES[row.stage] : "none"}` }),
        h("span", { class: "block-stage" }, view.blocks.length ? STAGES[row.stage] : t("未判定"), row.human && h("small", {}, t("確認済み"))),
        h("span", { class: "num block-tc" }, row.source_in),
        h("span", { class: "num block-length" }, row.length),
        h("span", { class: "block-why" }, inShort(row)),
        h("span", { class: "block-text" }, row.text || h("i", {}, [view.heard && t("発話なし"), row.what].filter(Boolean).join("　") || t("内容は未確認"))));
    }) : h("div", { class: "empty" }, h("p", {}, filter === "drop" ? t("外す候補はありません。") : t("この段階の区間はありません。"))));
    // After a decision the next row is selected, and the keyboard has to follow it.
    if (list.contains(document.activeElement)) rowAt(cursor)?.focus({ preventScroll: true });
  }

  /** Why a row is where it is: the reason, and what kept it from being dropped. */
  function inShort(row) {
    const note = row.empty ? t("のりしろで埋まり、外れない") : row.human ? "" : row.note;
    if (row.reason === "なし") return h("small", { class: "note" }, note || row.why);
    return [t(row.reason), row.confidence ? h("small", { class: "num" }, `${row.confidence}%`) : null, note && h("small", { class: "note" }, note)];
  }

  // -- details --------------------------------------------------------------------------------------

  function drawDetail() {
    const picked = chosen();
    const row = picked[0];
    if (!row) return show(detail, h("div", { class: "empty" }, h("p", {}, t("左の一覧から区間を選んでください。"))));
    const last = picked.at(-1);
    const middle = picked[picked.length >> 1];
    const part = (r) => (r.cut_in < r.cut_out ? [r.cut_in, r.cut_out] : [r.start, r.end]); // where nothing goes: what it is about
    const stills = [part(row)[0] + 1, Math.round((part(middle)[0] + part(middle)[1]) / 2), part(last)[1] - 2].map((f) => Math.max(0, Math.min(view.clip.frames - 1, f)));
    const context = view.lines.filter((line) => line.n >= row.line_from - 2 && line.n <= last.line_to + 2);
    const human = picked.every((r) => r.human);
    const same = picked.every((r) => r.stage === row.stage) ? row.stage : "";
    redraw(detail,
      h("div", { class: "stills" }, stills.map((frame, i) => {
        const img = picture(h("img", { class: "still", alt: "" }), job.id, frame, 320);
        return h("figure", {}, img, h("figcaption", { class: "num" }, [[t("始まり"), t("中ほど"), t("終わり")][i], " ", clipTc(view.clip, frame)]));
      })),
      h("div", { class: "judge", role: "group", "aria-label": t("判定##group") }, Object.entries(STAGES).map(([key, label], i) =>
        h("button", { type: "button", class: `judge-btn ${TONES[key]}`, "aria-pressed": String(view.blocks.length > 0 && same === key), data: { focus: `judge-${key}` }, onclick: () => decide(key) }, h("kbd", {}, i + 1), label))),
      picked.length > 1
        ? h("p", { class: "detail-head" }, t`${picked.length} 区間　合計 ${length(picked.reduce((sum, r) => sum + r.cut_out - r.cut_in, 0), view.clip.nominal)}`)
        : [h("p", { class: "detail-head num" }, `${row.source_in} – ${row.source_out}　${row.length}`), reasons(row, human)],
      h("div", { class: "context" }, context.map((line) => {
        const inside = picked.some((r) => line.n >= r.line_from && line.n <= r.line_to);
        const block = stageOf(line.n);
        return h("div", { class: `line ${inside ? "" : "outside"}` }, h("i", { class: `swatch ${block ? TONES[block.stage] : "none"}` }), h("span", { class: "num line-tc" }, line.tc), h("span", { class: "line-text" }, line.kind === "speech" ? line.text : `${view.heard ? t("発話なし") : t("長さ")} ${line.length}`));
      })),
      h("p", { class: "quiet keys" }, h("kbd", {}, "↑"), h("kbd", {}, "↓"), t(" 移動　"), h("kbd", {}, "Shift"), t(" まとめて選ぶ　"), h("kbd", {}, "0"), t(" モデルの判定に戻す　"), h("kbd", {}, "Ctrl"), h("kbd", {}, "Z"), t(" 元に戻す")));
  }

  /** A rule for the whole job, to be changed where its effect is seen. */
  function setting(key, max, before, after) {
    const input = h("input", { type: "number", class: "num short", min: 0, max, step: 0.1, value: view.params[key], data: { focus: key }, onchange: () => job.change(() => api("PATCH", `/api/jobs/${job.id}`, { params: { [key]: input.value } })) });
    return h("label", { class: "setting", title: t("この素材全体に効きます") }, before, input, after);
  }

  function reasons(row, human) {
    if (!view.blocks.length) return null;
    const facts = [];
    const asked = row.judged && (human || row.note) ? STAGES[row.suggested] : "";
    if (asked) facts.push([t("モデルの判定"), `${asked}${row.confidence ? t`（確信度 ${row.confidence}%）` : ""}`]);
    if (row.reason !== "なし") facts.push([t("理由"), `${t(row.reason)}${!asked && row.confidence ? t`（確信度 ${row.confidence}%）` : ""}`]);
    if (row.why) facts.push([t("根拠"), row.why]);
    if (row.note && !human) facts.push([t("要確認にした訳"), row.note]);
    if (row.stage === "drop" || row.short) facts.push([t("のりしろ"), [setting("handle_seconds", 10, t("前後に"), t("秒ずつ残す")), row.empty && h("p", { class: "caution" }, t("この区間はのりしろだけで埋まるので、外れません。減らすと外れます。"))]]);
    if (row.short) facts.push([t("短すぎる所"), setting("min_drop_seconds", 60, t("のりしろを除いて"), t("秒未満なら外さない"))]);
    if (row.twin) facts.push([row.stage === "drop" ? t("残る方のテイク") : t("もう一方のテイク"), h("button", { type: "button", class: "link", onclick: () => ((pinned = null), (filter = "all"), select(row.same_as)) }, `${view.lines[row.same_as - 1].tc}　${row.twin}`)]);
    if (row.picture !== null && row.picture !== undefined) facts.push([t("画"), t`見どころ ${row.picture} / 3${row.what ? `　${row.what}` : ""}`]);
    if (row.text_strength) facts.push([t("テロップ"), t`強さ ${row.text_strength} / 3${row.text_strength >= 2 ? t("　文字が目立つので、画と話の中身で判断してください") : ""}`]);
    return facts.length ? h("dl", { class: "facts" }, facts.map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)])) : null;
  }

  function draw() {
    drawBar();
    drawList();
    drawDetail();
  }

  // -- time spent on checking, one of the measures in the editor's memo ------------------------------

  let active = Date.now();
  let spent = 0;
  for (const type of ["pointermove", "keydown", "wheel"]) addEventListener(type, () => (active = Date.now()), { signal, passive: true });
  const flush = () => {
    if (spent) post(`/api/jobs/${job.id}/review-time`, { seconds: spent }).catch(() => {});
    spent = 0;
  };
  const clock = setInterval(() => {
    if (el.isConnected && document.hasFocus() && Date.now() - active < 30000) spent += 5;
    if (spent >= 30) flush();
  }, 5000);
  signal.addEventListener("abort", () => (clearInterval(clock), flush()));

  return {
    el,
    reset: () => (filter = ""),
    draw(next) {
      view = next;
      if (!filter || (!view.blocks.length && pinned)) return setFilter(view.summary?.counts.drop ? "drop" : view.summary?.counts.check && view.blocks.length > 1 ? "check" : "all");
      draw();
    },
    pick(key) {
      const block = view.blocks.find((b) => b.id === key);
      if (block) this.seek(block.start);
    },
    seek(frame) {
      const line = view.lines.find((x) => frame >= x.cell_start && frame < x.cell_end);
      if (!line) return;
      if (pinned && !pinned.has(line.n)) (pinned = null), (filter = "all");
      select(line.n);
      list.querySelector(".block.on")?.scrollIntoView({ block: "center" });
    },
    describe({ frame, key }) {
      const now = job.view;
      const block = key && now.blocks.find((b) => b.id === key);
      if (frame === undefined && !block) return null;
      const at = frame ?? block.cut_in;
      const line = now.lines.find((x) => at >= x.cell_start && at < x.cell_end);
      const stage = now.blocks.find((b) => at >= b.cut_in && at < b.cut_out);
      return [h("b", { class: "num" }, clipTc(now.clip, at)), stage && h("b", {}, `${STAGES[stage.stage]}${stage.reason !== "なし" ? `　${t(stage.reason)}` : ""}`), h("span", {}, line?.text || (now.lines.length && now.heard ? t("発話なし") : ""))];
    },
    map(next, heads) {
      const { clip, blocks, summary } = next;
      show(heads.source, h("strong", {}, t("素材")), h("span", { class: "num" }, length(clip.frames, clip.nominal)));
      show(heads.out, h("strong", {}, t("外した後")), h("span", { class: "num" }, summary ? summary.remaining : ""), h("span", {}, summary ? t`${summary.shortened}% 短く` : ""));
      let gone = 0;
      const parts = blocks.map((b) => {
        const size = b.cut_out - b.cut_in;
        const at = b.cut_in - gone;
        if (b.stage === "drop") gone += size;
        return { key: b.id, from: b.cut_in, to: b.cut_out, tone: TONES[b.stage], ...(b.stage === "drop" ? {} : { at, until: at + size }) };
      });
      const picked = view ? chosen() : [];
      const selected = new Set(blocks.filter((b) => picked.some((row) => row.line_from <= b.line_to && b.line_from <= row.line_to)).map((b) => b.id));
      return { clip, lines: next.lines, parts, selected, out: { frames: summary?.remaining_frames ?? 0, scale: "same", empty: t("判定すると、外した後の長さがここに出ます") } };
    },
  };
}

/** The most expensive mistake is losing a shot that would have been used. This measures it. */
export async function compareDialog(job) {
  const body = h("div", { class: "stack" }, h("p", {}, t("タイムラインを読んでいます。##several")));
  openDialog({ title: t("完成した編集と突き合わせる"), body, wide: true });
  try {
    const { timelines } = await get("/api/timelines");
    const pick = h("select", {}, options(timelines.map((t) => [t.id, t.name])));
    const answer = h("div", { class: "stack" });
    const run = button(t("突き合わせる"), (event) => doing(event.currentTarget, async () => {
      try {
        job.show(await post(`/api/jobs/${job.id}/compare`, { timeline_id: pick.value }));
        show(answer, comparison(job.view));
      } catch (error) {
        show(answer, notice("error", error.message));
      }
    }), { kind: "primary" });
    show(body, h("p", {}, t("この素材から人が仕上げたタイムラインを選ぶと、使ったカットが「外す候補」に入っていなかったかを調べます。Resolve には書き込みません。")), field(t("仕上げたタイムライン"), h("span", { class: "row" }, pick, run)), answer);
    if (job.view.comparison) show(answer, comparison(job.view));
  } catch (error) {
    show(body, notice("error", error.message));
  }
}

function comparison(view) {
  const c = view.comparison;
  const lost = c.lost.map((x) => view.blocks.find((b) => b.id === x.id)).filter(Boolean);
  return [
    notice(c.lost_rate ? "warn" : "ok", c.lost_rate ? t`「${c.timeline}」で使った ${c.used_length} のうち ${c.lost_rate}% が、外す候補に入っています。` : t`「${c.timeline}」で使った ${c.used_length} は、外す候補に入っていません。`),
    h("dl", { class: "facts" },
      [[t("落としてしまう率"), `${c.lost_rate}%`], [t("要確認に入っていた割合"), `${c.in_check_rate}%`], [t("短くなる割合"), `${view.summary.shortened}%`], [t("外す候補から戻した数"), `${view.summary.restored}`], [t("確認にかけた時間"), view.review_seconds ? duration(view.review_seconds) : t("記録なし")]].map(([k, v]) => [h("dt", {}, k), h("dd", { class: "num" }, v)])),
    lost.length ? h("table", { class: "table" }, h("thead", {}, h("tr", {}, [t("位置"), t("理由"), t("内容")].map((t) => h("th", {}, t)))), h("tbody", {}, lost.map((b) => h("tr", {}, h("td", { class: "num" }, b.source_in), h("td", { class: "nowrap" }, b.human ? t("人が判定") : t(b.reason)), h("td", {}, b.text || b.what || (view.heard ? t("発話なし") : t("内容は未確認"))))))) : null,
  ];
}
