// The map: the whole material above, the result below, and ribbons that show where each part
// comes from. Digest: a few cuts fan out of a long programme. Sorting: the same scale on both
// sides, so the result visibly gets shorter.

import { h, s, show } from "./dom.js";
import { t } from "./i18n.js";
import { clock, countAt, length, tc } from "./time.js";

const TOP = 20; // ruler
const BAND = 40;
const GAP = 46;
const HEIGHT = TOP + BAND + GAP + BAND + 20;
const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];

const ribbon = (a, b, c, d, y1, y2) => {
  const mid = (y1 + y2) / 2;
  return `M${a} ${y1}C${a} ${mid} ${c} ${mid} ${c} ${y2}L${d} ${y2}C${d} ${mid} ${b} ${mid} ${b} ${y1}Z`;
};

/**
 * draw({ clip, lines, parts, out, selected })
 *   parts: [{ key, from, to, tone, label, at, until, title }]  at/until: place in the result (frames)
 *   out:   { frames, scale: "own" | "same", empty }
 *   selected: a Set of keys
 */
export function createMap({ heads, onpick, onseek, describe }) {
  const svg = s("svg", { class: "map-svg", height: HEIGHT });
  const tip = h("div", { class: "map-tip", hidden: true });
  const stage = h("div", { class: "map-stage" }, svg, tip);
  const el = h("section", { class: "map panel", "aria-label": t("素材との対応") }, h("div", { class: "map-heads" }, heads), stage);
  let model = null;
  let width = 0;

  const watcher = new ResizeObserver(() => {
    if (model && stage.clientWidth !== width) draw(model);
  });
  watcher.observe(stage);

  const frameAt = (event) => Math.max(0, Math.min(model.clip.frames - 1, Math.round(((event.clientX - svg.getBoundingClientRect().left) / width) * model.clip.frames)));

  svg.addEventListener("pointermove", (event) => {
    if (!model) return;
    const y = event.clientY - svg.getBoundingClientRect().top;
    const part = event.target.closest?.("[data-key]")?.dataset.key;
    const text = describe(y < TOP + BAND + GAP / 2 && !(part && y > TOP + BAND) ? { frame: frameAt(event) } : { key: part });
    tip.hidden = !text;
    if (!text) return;
    show(tip, text);
    const x = event.clientX - stage.getBoundingClientRect().left;
    tip.style.left = `${Math.max(0, Math.min(x - 20, width - tip.offsetWidth))}px`;
    tip.style.top = `${y > TOP + BAND + GAP / 2 ? TOP + BAND - 4 : TOP + BAND + 8}px`;
  });
  svg.addEventListener("pointerleave", () => (tip.hidden = true));
  svg.addEventListener("click", (event) => {
    if (!model) return;
    const part = event.target.closest?.("[data-key]")?.dataset.key;
    if (part) onpick(part);
    else if (event.clientY - svg.getBoundingClientRect().top < TOP + BAND) onseek(frameAt(event));
  });

  function ruler(clip) {
    const seconds = clip.frames / clip.nominal;
    const step = STEPS.find((x) => (x / seconds) * width >= 92) || 3600;
    const [hours, minutes, secs] = tc(clip.start_frame, clip.nominal, clip.drop).split(/[:;]/).map(Number);
    const from = hours * 3600 + minutes * 60 + secs;
    const out = [];
    for (let t = Math.ceil(from / step) * step; ; t += step) {
      const offset = countAt(t, clip.nominal, clip.drop) - clip.start_frame;
      if (offset > clip.frames) break;
      if (offset < 0) continue;
      const x = (offset / clip.frames) * width;
      out.push(s("line", { class: "tick", x1: x, x2: x, y1: TOP - 5, y2: TOP }));
      if (x > 34 && x < width - 34) out.push(s("text", { class: "tick-text", x, y: TOP - 8, "text-anchor": "middle" }, clock(t)));
    }
    return out;
  }

  function outRuler(frames, nominal, scale) {
    const step = STEPS.find((x) => x * nominal * scale >= 64) || 3600;
    const out = [];
    for (let t = 0; t * nominal <= frames; t += step) {
      const x = t * nominal * scale;
      out.push(s("line", { class: "tick", x1: x, x2: x, y1: HEIGHT - 20, y2: HEIGHT - 15 }));
      out.push(s("text", { class: "tick-text", x: x + (t ? 0 : 1), y: HEIGHT - 4, "text-anchor": t ? (x > width - 20 ? "end" : "middle") : "start" }, length(t * nominal, nominal).slice(0, -2)));
    }
    return out;
  }

  function draw(next) {
    model = next;
    width = stage.clientWidth;
    if (!width) return;
    const { clip, lines, parts, out, selected } = model;
    svg.setAttribute("width", width);
    svg.setAttribute("viewBox", `0 0 ${width} ${HEIGHT}`);
    const x = (frame) => (frame / clip.frames) * width;
    const total = Math.max(out.frames, 1);
    const scale = out.scale === "same" ? width / clip.frames : width / Math.max(total, out.room || 0);
    const y1 = TOP + BAND;
    const y2 = y1 + GAP;
    const back = s("g", {}, s("rect", { class: "band", x: 0, y: TOP, width, height: BAND }));
    for (const line of lines) if (line.kind === "speech") back.append(s("rect", { class: "speech", x: x(line.start), y: TOP + 11, width: Math.max(0.7, x(line.end) - x(line.start) - 0.4), height: BAND - 22 }));
    const ribbons = s("g", {});
    const above = s("g", {});
    const below = s("g", {}, s("rect", { class: "band", x: 0, y: y2, width: out.scale === "same" ? width : Math.min(width, Math.max(total, out.room || 0) * scale), height: BAND }));
    for (const part of parts) {
      const on = selected.has(part.key) ? "on" : "";
      const data = { key: part.key };
      const a = x(part.from);
      const b = Math.max(a + (parts.length > 60 ? 0.6 : 2.5), x(part.to));
      above.append(s("rect", { class: `part ${part.tone} ${on}`, data, x: a, y: TOP + 1, width: Math.max(0.6, b - a - (parts.length > 60 ? 0 : 0.5)), height: BAND - 2 }));
      if (part.at === undefined) continue;
      const c = part.at * scale;
      const d = part.until * scale;
      ribbons.append(s("path", { class: `ribbon ${part.tone} ${on}`, data, d: ribbon(a, b, c, d, y1, y2) }));
      const box = s("g", { data }, s("rect", { class: `part ${part.tone} ${on}`, x: c + 0.5, y: y2 + 1, width: Math.max(0.6, d - c - 1), height: BAND - 2, rx: d - c > 12 ? 2 : 0 }));
      const room = d - c - 12;
      if (part.label && room > 14) {
        box.append(s("text", { class: "part-text", x: c + 7, y: y2 + 17 }, fit(part.label, room)));
        if (part.title && room > 40) box.append(s("text", { class: "part-text sub", x: c + 7, y: y2 + 32 }, fit(part.title, room)));
      }
      below.append(box);
    }
    const off = s("pattern", { id: "off", patternUnits: "userSpaceOnUse", width: 6, height: 6, patternTransform: "rotate(45)" }, s("rect", { class: "off-a", width: 6, height: 6 }), s("rect", { class: "off-b", width: 2.4, height: 6 }));
    const empty = out.empty && !parts.some((p) => p.at !== undefined) ? s("text", { class: "map-empty", x: 12, y: y2 + BAND / 2 + 5 }, out.empty) : null;
    svg.replaceChildren(...[s("defs", {}, off), ribbons, back, above, below, ...ruler(clip), ...(total > 1 ? outRuler(out.scale === "same" ? total : Math.max(total, out.room || 0), clip.nominal, scale) : []), empty].filter(Boolean));
    // The selected parts lie on top, or their outlines would be hidden by the neighbours.
    for (const chosen of svg.querySelectorAll(".on")) (chosen.closest("g[data-key]") || chosen).parentNode.append(chosen.closest("g[data-key]") || chosen);
  }

  const ruler2 = document.createElement("canvas").getContext("2d");
  function fit(text, room) {
    ruler2.font = '12px "BIZ UDPGothic", "Hiragino Sans", sans-serif';
    if (ruler2.measureText(text).width <= room) return text;
    let end = text.length;
    while (end > 1 && ruler2.measureText(`${text.slice(0, end)}…`).width > room) end -= 1;
    return end > 1 ? `${text.slice(0, end)}…` : text.slice(0, 1);
  }

  return { el, draw, stop: () => watcher.disconnect() };
}
