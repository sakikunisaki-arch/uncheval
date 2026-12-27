// The frame around "digest" and "sort": the list of jobs, the head of a job, its progress and
// its result. The work itself is in digest.js and sort.js.

import { openBuild, resultNotices } from "./build.js";
import { digestBody } from "./digest.js";
import { ask, button, doing, failed, h, notice, openMenu, redraw, show, toast } from "./dom.js";
import { t } from "./i18n.js";
import { createMap } from "./map.js";
import { compareDialog, sortBody } from "./sort.js";
import { startPage } from "./start.js";
import { api, app, get, listen, post } from "./store.js";
import { duration, length, when } from "./time.js";

const NAME = { digest: t("ダイジェスト"), sort: t("素材整理") };
const NEW = { digest: t("新しいダイジェスト"), sort: t("新しい素材整理") };
const KEPT = t("Resolve に作成したタイムラインと素材は、そのまま残ります。");
const BUSY = ["queued", "working", "building"];
const stem = (name) => name.replace(/\.[A-Za-z0-9]{2,5}$/, "");
const started = new Map(); // job -> when this window saw it start

export function stateLabel(job) {
  const step = job.step;
  if (job.state === "queued") return t("順番待ち");
  if (job.state === "building") return t("作成中");
  if (job.state === "working") return step?.total ? t`実行中 ${step.done}/${step.total}` : t("実行中");
  if (job.state === "error") return t("読み取れず");
  if (job.error?.code === "stopped") return t("停止##state");
  if (job.error) return t("途中まで");
  if (job.built) return t("作成済み");
  return job.state === "new" ? t("未実行") : job.kind === "digest" ? t("案あり") : t("確認中");
}

export function guidedPage(root, kind, id, signal) {
  const rail = h("nav", { class: "rail panel", "aria-label": t("作業の一覧") });
  const area = h("div", { class: "area" });
  root.replaceChildren(h("div", { class: "guided" }, rail, area));
  const draw = () => {
    const jobs = app.state.jobs.filter((job) => job.kind === kind);
    const open = app.state.resolve.state?.project?.id;
    const here = jobs.filter((job) => !open || job.project.id === open);
    const others = jobs.filter((job) => open && job.project.id !== open);
    const idle = here.filter((job) => !BUSY.includes(job.state));
    const row = (job) =>
      h("a", { class: `rail-row ${job.id === id ? "current" : ""} ${BUSY.includes(job.state) ? "busy" : ""}`, href: `#/${kind}/${job.id}`, title: job.title, "aria-current": job.id === id ? "page" : undefined, data: { focus: job.id } },
        h("span", { class: "rail-name" }, stem(job.title)),
        h("span", { class: "rail-meta" }, h("span", {}, [job.seconds && t`${job.seconds}秒`, stateLabel(job)].filter(Boolean).join("　")), h("time", {}, when(job.updated))));
    redraw(rail,
      h("a", { class: `btn rail-new ${id ? "" : "current"}`, href: `#/${kind}/new`, data: { focus: "new" } }, NEW[kind]),
      h("div", { class: "rail-list" }, here.map(row),
        idle.length > 1 && button(t("すべて消す"), (event) => doing(event.currentTarget, () => clear(idle)), { icon: "trash", kind: "quiet rail-clear", small: true }),
        others.length ? h("details", { class: "rail-others", open: others.some((job) => job.id === id) }, h("summary", {}, t`ほかのプロジェクト（${others.length}）`), others.map(row)) : null));
  };
  /** What the list shows for the open project. Running work stays. */
  async function clear(jobs) {
    if (!(await ask({ title: t`${NAME[kind]} ${jobs.length} 件を消します`, text: [t("左の一覧の記録が消えます。実行中のものと「ほかのプロジェクト」の分は残ります。元には戻せません。"), KEPT], yes: t("すべて消す"), danger: true }))) return;
    for (const job of jobs) await api("DELETE", `/api/jobs/${job.id}`);
    if (jobs.some((job) => job.id === id)) location.hash = `#/${kind}/new`;
  }
  for (const topic of ["state", "job", "job_deleted", "resolve"]) listen(topic, draw, signal);
  draw();
  if (id) jobPage(area, kind, id, signal);
  else startPage(area, kind, signal);
}

function jobPage(area, kind, id, signal) {
  let view = null;
  let chain = Promise.resolve();
  const head = h("header", { class: "job-head panel" });
  const notes = h("div", { class: "notices" });
  const body = h("div", { class: "job-body" });
  const parts = { source: h("div", { class: "map-head" }), out: h("div", { class: "map-head" }) };

  const job = {
    id,
    kind,
    get view() {
      return view;
    },
    show(next) {
      view = next;
      draw();
    },
    /** Changes run one after another, so that answers arrive in the order of the clicks. */
    change(run) {
      chain = chain.then(async () => {
        if (signal.aborted) return;
        try {
          job.show(await run());
        } catch (error) {
          failed(error);
          draw(); // what was typed was refused: show what counts
        }
      });
      return chain;
    },
    undo: (back) => view && (back ? view.can_undo : view.can_redo) && !BUSY.includes(view.state) && job.change(() => post(`/api/jobs/${id}/undo`, { back })),
    drawMap: () => map.draw(content.map(view, parts)),
    async start(byHand = false) {
      await post(`/api/jobs/${id}/start?by_hand=${byHand}`);
    },
  };
  const content = kind === "digest" ? digestBody(job, signal) : sortBody(job, signal);
  const map = createMap({ heads: [parts.source, parts.out], onpick: (key) => content.pick(key), onseek: (frame) => content.seek(frame), describe: (at) => content.describe(at) });
  signal.addEventListener("abort", () => map.stop());

  function drawHead() {
    const busy = BUSY.includes(view.state);
    const clip = view.clip;
    const ready = kind === "digest" ? view.plan.cuts.length : view.blocks.length;
    const spoken = view.heard ? view.lines.filter((line) => line.kind === "speech").length : 0;
    const guessed = view.params.speech === "auto" && view.spoken ? t`（${app.state.speech_languages[view.spoken] || view.spoken}）` : "";
    const heard = spoken ? t`文字起こし ${spoken} 行` + guessed : !view.params.use_transcript ? t("文字起こしは使わない") : busy && !view.lines.length ? "" : t("文字起こしなし");
    redraw(head,
      h("div", { class: "job-title" }, h("h1", { title: view.title }, view.title), h("p", {}, [clip.format.label, t`長さ ${length(clip.frames, clip.nominal)}`, heard].filter(Boolean).join("　"))),
      h("div", { class: "row" },
        button("", () => job.undo(true), { icon: "undo", title: t("元に戻す（Ctrl+Z）"), kind: "quiet", disabled: busy || !view.can_undo }),
        button("", () => job.undo(false), { icon: "redo", title: t("やり直す（Ctrl+Y）"), kind: "quiet", disabled: busy || !view.can_redo }),
        button(t("消す"), (event) => doing(event.currentTarget, remove), { icon: "trash", title: t`この${NAME[kind]}を消す`, kind: "quiet", disabled: view.state === "building" }),
        button("", (event) => openMenu(event.currentTarget, others(busy, ready)), { icon: "more", title: t("その他の操作"), kind: "quiet" }),
        button(t("Resolve に反映"), () => openBuild(job), { kind: "primary", disabled: busy || !ready })));
  }

  async function save() {
    try {
      const answer = await post(`/api/jobs/${id}/export`);
      if (answer.saved) toast(t`${answer.saved} に書き出しました。`, { kind: "ok" });
      else if (answer.content) {
        const link = h("a", { href: URL.createObjectURL(new Blob([answer.content])), download: answer.name });
        link.click();
        URL.revokeObjectURL(link.href);
      }
    } catch (error) {
      failed(error);
    }
  }
  const others = (busy, ready) => [
    { label: kind === "digest" ? t("モデルに案を作り直してもらう") : t("モデルにもう一度判定してもらう"), note: kind === "digest" ? t("いまの案には「元に戻す」で戻れます") : t("自分で決めた所は残ります"), disabled: busy, run: again },
    kind === "sort" && { label: t("完成した編集と突き合わせる"), note: t("使ったカットを落としていないか調べます"), disabled: busy || !view.blocks.length, run: () => compareDialog(job) },
    { label: t("CSV で書き出す"), note: kind === "digest" ? t("表計算や集計に。役割と理由も入ります") : t("表計算や集計に。理由と確信度も入ります"), disabled: busy || !ready, run: save },
  ];
  async function again() {
    if (kind === "digest" && view.plan.cuts.length && !(await ask({ title: t("案を作り直します"), text: t("いまの案と、手で直した所が置き換わります。終わった後に「元に戻す」を押すと、いまの案に戻れます。"), yes: t("作り直す") }))) return;
    await job.start().catch(failed);
  }
  async function remove() {
    const busy = BUSY.includes(view.state) && t("実行中なので、途中で止めて消します。");
    if (!(await ask({ title: t`この${NAME[kind]}を消します`, text: [busy, t`${kind === "digest" ? t("案") : t("判定")}の記録が消えます。元には戻せません。`, KEPT].filter(Boolean), yes: t("消す"), danger: true }))) return;
    await api("DELETE", `/api/jobs/${id}`);
    location.hash = `#/${kind}/new`;
  }

  function drawNotes() {
    const rows = [];
    const open = app.state.resolve.state?.project;
    if (open && open.id !== view.project.id) rows.push(notice("warn", t`この作業はプロジェクト「${view.project.name}」のものです。作成や画の確認には、Resolve でそのプロジェクトを開いてください（いまは「${open.name}」）。`));
    if (view.error) {
      const byHand = kind === "digest" ? t("自分で選ぶ") : t("自分で判定する");
      const retry = view.lines.length || view.state === "error" || view.state === "new";
      rows.push(notice(view.error.code === "stopped" ? "info" : "error", view.error.message, [
        retry && !["build"].includes(view.error.code) && button(t("もう一度実行"), (event) => doing(event.currentTarget, again), { small: true }),
        !view.lines.length && button(byHand, (event) => doing(event.currentTarget, () => job.start(true)), { small: true }),
        ["offline", "auth", "choose", "not_loaded", "not_found", "external"].includes(view.error.code) && h("a", { class: "btn small", href: "#/settings/model" }, t("モデルの設定")),
      ].filter(Boolean)));
    }
    rows.push(...resultNotices(job));
    if (view.warnings.length) {
      const text = view.warnings.length === 1 ? view.warnings[0] : h("details", {}, h("summary", {}, t`${view.warnings.length} 件の注意: ${view.warnings[0]}`), h("ul", {}, view.warnings.slice(1).map((w) => h("li", {}, w))));
      rows.push(notice("info", text));
    }
    redraw(notes, rows);
  }

  function drawProgress() {
    if (view.state !== "building") content.reset();
    const step = view.step || { label: t("始めています") };
    const since = started.get(id) || Date.now();
    started.set(id, since);
    const share = step.total ? step.done / step.total : null;
    const clock = h("span", { class: "num" }, duration((Date.now() - since) / 1000));
    clearInterval(drawProgress.timer);
    drawProgress.timer = setInterval(() => (clock.isConnected ? (clock.textContent = duration((Date.now() - since) / 1000)) : clearInterval(drawProgress.timer)), 1000);
    const bar = h("div", { class: `bar ${share === null ? "unknown" : ""}`, role: "progressbar", "aria-valuemin": 0, "aria-valuemax": step.total || undefined, "aria-valuenow": step.total ? step.done : undefined, "aria-label": step.label }, h("i", { css: { width: share === null ? undefined : `${Math.max(3, share * 100)}%` } }));
    redraw(body, h("section", { class: "progress panel", "aria-live": "polite" },
      h("h2", {}, step.label, step.total ? h("span", { class: "num" }, `${step.done} / ${step.total}`) : null),
      bar,
      h("p", {}, t("経過 "), clock, step.detail ? `　${step.detail}` : ""),
      view.state === "building" ? h("p", { class: "quiet" }, t("終わるまで Resolve は操作しないでください。")) : button(t("停止"), (event) => doing(event.currentTarget, () => post(`/api/jobs/${id}/stop`)))));
  }

  function draw() {
    drawHead();
    drawNotes();
    map.draw(content.map(view, parts));
    if (BUSY.includes(view.state)) return drawProgress();
    started.delete(id);
    if (view.state === "error" || (view.state === "new" && !view.lines.length)) return show(body, h("section", { class: "empty panel" }, h("p", {}, t("まだ素材を読み取っていません。")), button(t("実行する"), (event) => doing(event.currentTarget, () => job.start()), { kind: "primary" })));
    if (body.firstChild !== content.el) body.replaceChildren(content.el);
    content.draw(view);
  }

  const load = async () => {
    try {
      job.show(await get(`/api/jobs/${id}`, { signal }));
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 409) area.replaceChildren(h("section", { class: "empty panel" }, h("p", {}, t("この作業は見つかりません。削除されたようです。")), h("a", { class: "btn", href: `#/${kind}/new` }, NEW[kind])));
      else failed(error);
    }
  };
  listen("job", (brief) => {
    if (brief.id !== id || !view) return;
    if (brief.updated !== view.updated || brief.state !== view.state) {
      if (BUSY.includes(brief.state)) Object.assign(view, { state: brief.state, step: brief.step, error: brief.error });
      if (brief.updated > view.updated || !BUSY.includes(brief.state)) load();
      else draw();
    } else if (BUSY.includes(brief.state)) {
      view.step = brief.step;
      drawProgress();
    }
  }, signal);
  listen("resolve", () => view && drawNotes(), signal);
  listen("state", load, signal);
  addEventListener("keydown", (event) => {
    if (!(event.ctrlKey || event.metaKey) || event.altKey || document.querySelector("dialog[open]") || event.target.matches?.("input, textarea")) return;
    const key = event.key.toLowerCase();
    if (key !== "z" && key !== "y") return;
    event.preventDefault();
    job.undo(key === "z" && !event.shiftKey);
  }, { signal });

  area.replaceChildren(head, notes, map.el, body);
  show(head, h("div", { class: "job-title" }, h("h1", {}, app.state.jobs.find((j) => j.id === id)?.title || "")));
  load();
}
