// Choosing the settings of the new timeline: the clip decides, unless the person says otherwise.

import { h, options } from "./dom.js";
import { app } from "./store.js";

const SIZES = [[1920, 1080], [3840, 2160], [4096, 2160], [1280, 720], [1440, 1080], [1080, 1920], [2160, 3840], [1080, 1080]];
const same = (a, b) => a && b && ["fps", "width", "height", "interlaced", "drop"].every((k) => a[k] === b[k]);

/** `onchange(format)` gets null for "same as the clip". Rates that Resolve cannot make from this clip are not offered. */
export function formatField({ format: clip, timeline_rates: rates }, current, onchange) {
  const pulse = app.state.resolve.state;
  const known = [["clip", "素材に合わせる", clip]];
  if (pulse?.timeline?.format && !same(pulse.timeline.format, clip)) known.push(["timeline", "開いているタイムラインに合わせる", pulse.timeline.format]);
  if (pulse?.project?.format && !known.some((k) => same(k[2], pulse.project.format))) known.push(["project", "プロジェクトの設定に合わせる", pulse.project.format]);
  const start = (current && known.find((k) => same(k[2], current))?.[0]) || (current ? "custom" : "clip");
  const choice = h("select", { "aria-label": "タイムラインの設定", onchange: () => update() }, options([...known.map(([key, label, f]) => (rates.includes(f.fps) || key === "clip" ? [key, `${label}（${f.label}）`] : [key, `${label}（${f.label}）は、この素材では作成できません`, true])), ["custom", "数値で指定する"]], start));
  const base = current || clip;
  const size = h("select", { "aria-label": "解像度", onchange: () => update() }, options([...new Set([`${base.width}×${base.height}`, ...SIZES.map((x) => x.join("×"))])].map((x) => [x, x]), `${base.width}×${base.height}`));
  const fps = h("select", { "aria-label": "フレームレート", onchange: () => update() }, options([...new Set([...rates, base.fps])].map((r) => [r, `${r} fps`]), base.fps));
  const scan = h("select", { "aria-label": "走査方式", onchange: () => update() }, options([["p", "プログレッシブ"], ["i", "インターレース"]], base.interlaced ? "i" : "p"));
  const drop = h("select", { "aria-label": "タイムコード", onchange: () => update() }, options([["df", "ドロップフレーム"], ["ndf", "ノンドロップ"]], base.drop ? "df" : "ndf"));
  const custom = h("div", { class: "row wrap", hidden: start !== "custom" }, size, fps, scan, drop);
  const value = () => {
    if (choice.value !== "custom") return choice.value === "clip" ? null : known.find((k) => k[0] === choice.value)[2];
    const [width, height] = size.value.split("×").map(Number);
    return { width, height, fps: fps.value, interlaced: scan.value === "i", drop: drop.value === "df", field_order: base.field_order };
  };
  function limits() {
    const rate = Number(fps.value);
    scan.disabled = rate > 30;
    if (scan.disabled) scan.value = "p";
    drop.disabled = ![29.97, 59.94, 119.88].includes(rate);
    if (drop.disabled) drop.value = "ndf";
  }
  function update() {
    custom.hidden = choice.value !== "custom";
    limits();
    onchange?.(value());
  }
  limits();
  return { el: h("div", { class: "stack" }, choice, custom), value };
}
