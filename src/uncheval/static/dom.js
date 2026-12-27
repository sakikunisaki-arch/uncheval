// Building blocks for the interface. Text always goes in as text, never as markup, so that
// names of clips and answers of a model cannot change the page.

import { t } from "./i18n.js";

const SVG = "http://www.w3.org/2000/svg";

function fill(el, props, children) {
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "class") el.setAttribute("class", value);
    else if (key === "data") Object.assign(el.dataset, value);
    else if (key === "css") for (const [name, v] of Object.entries(value)) el.style.setProperty(name, v);
    else if (["value", "checked", "disabled", "selected", "hidden", "indeterminate"].includes(key)) el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false || child === "") continue;
    el.append(child instanceof Node ? child : String(child));
  }
  return el;
}

export const h = (tag, props, ...children) => fill(document.createElement(tag), props, children);
export const s = (tag, props, ...children) => fill(document.createElementNS(SVG, tag), props, children);

const ICONS = {
  undo: "M6.5 4 3 7.5 6.5 11M3.5 7.5H10a3.5 3.5 0 0 1 0 7H8",
  redo: "M9.5 4 13 7.5 9.5 11M12.5 7.5H6a3.5 3.5 0 0 0 0 7h2",
  up: "M8 13V3.5M4 7.5l4-4 4 4",
  down: "M8 3v9.5M4 8.5l4 4 4-4",
  remove: "M4 4l8 8M12 4l-8 8",
  trash: "M3 4.5h10M6 4.5V3h4v1.5M4.3 4.5l.7 8.5h6l.7-8.5M6.8 7v3.5M9.2 7v3.5",
  lock: "M4 7.5h8v6H4zM5.5 7.5V5a2.5 2.5 0 0 1 5 0v2.5",
  unlock: "M4 7.5h8v6H4zM5.5 7.5V5a2.5 2.5 0 0 1 4.8-1",
  plus: "M8 3v10M3 8h10",
  more: "M3.5 8h.01M8 8h.01M12.5 8h.01",
  open: "M4 6l4 4 4-4",
  search: "M7 11.5a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9zM10.3 10.3 14 14",
  ok: "M3.5 8.5l3 3 6-7",
  warn: "M8 2.5 14.5 13.5h-13zM8 6.5v3.2M8 11.6h.01",
};
export const icon = (name) => s("svg", { class: "icon", viewBox: "0 0 16 16", "aria-hidden": "true" }, s("path", { d: ICONS[name] }));

/** The label also names the button for redraw(), which puts the keyboard focus back on it. */
export function button(label, onclick, { kind = "", title, icon: name, disabled, small } = {}) {
  const only = !label;
  return h("button", { type: "button", data: { focus: label || title }, class: `btn ${kind} ${small ? "small" : ""} ${only ? "only-icon" : ""}`, onclick, title, "aria-label": only ? title : undefined, disabled }, name && icon(name), label && h("span", {}, label));
}

/** Replace the content of an element without losing the scroll position. */
export function show(el, ...children) {
  const top = el.scrollTop;
  el.replaceChildren(...children.flat(Infinity).filter((c) => c || c === 0));
  el.scrollTop = top;
  return el;
}

// -- short messages --------------------------------------------------------------------------

export function toast(text, { kind = "", action, seconds } = {}) {
  const el = h("div", { class: `toast ${kind}` }, h("p", {}, text), action && button(action.label, () => (action.run(), el.remove()), { small: true }), button("", () => el.remove(), { icon: "remove", title: t("閉じる"), kind: "quiet", small: true }));
  // A dialog lies above the page and its messages, so it gets its own place for them.
  const dialog = [...document.querySelectorAll("dialog[open]")].at(-1);
  const place = dialog ? dialog.querySelector(".toasts") || dialog.appendChild(h("div", { class: "toasts", "aria-live": "polite" })) : document.getElementById("toasts");
  place.append(el);
  setTimeout(() => el.remove(), 1000 * (seconds || (kind === "error" ? 14 : 6)));
  return el;
}
export const failed = (error) => {
  if (error?.name !== "AbortError") toast(error?.message || String(error), { kind: "error" });
};

/** Run an action from a button: no double clicks, and problems become a message. */
export async function doing(el, action) {
  if (el?.disabled) return undefined;
  if (el) el.disabled = true;
  try {
    return await action();
  } catch (error) {
    failed(error);
    return undefined;
  } finally {
    if (el) el.disabled = false;
  }
}

// -- dialogs and menus -----------------------------------------------------------------------

export function openDialog({ title, body, footer, wide, onclose }) {
  const el = h("dialog", { class: `dialog ${wide ? "wide" : ""}`, "aria-label": title }, h("header", { class: "dialog-head" }, h("h2", {}, title), button("", () => el.close(), { icon: "remove", title: t("閉じる（Esc）"), kind: "quiet" })), h("div", { class: "dialog-body" }, body), footer && h("footer", { class: "dialog-foot" }, footer));
  el.addEventListener("close", () => {
    el.remove();
    onclose?.();
  });
  document.body.append(el);
  el.showModal();
  el.querySelector(".dialog-body :is(input, select, textarea), .dialog-foot .primary")?.focus();
  return el;
}

export function ask({ title, text, yes, no = t("やめる"), danger }) {
  return new Promise((resolve) => {
    let answer = false;
    const accept = button(yes, () => ((answer = true), el.close()), { kind: danger ? "danger" : "primary" });
    const refuse = button(no, () => el.close());
    const el = openDialog({ title, body: h("div", { class: "prose" }, [text].flat().map((t) => h("p", {}, t))), footer: [refuse, accept], onclose: () => resolve(answer) });
    (danger ? refuse : accept).focus();
  });
}

export function openMenu(anchor, items) {
  document.querySelector(".menu")?.remove();
  const close = () => {
    el.remove();
    document.removeEventListener("pointerdown", outside, true);
    anchor.setAttribute("aria-expanded", "false");
  };
  const outside = (event) => !el.contains(event.target) && !anchor.contains(event.target) && close();
  const rows = items.filter(Boolean).map((item) =>
    h("button", { type: "button", role: "menuitem", class: `menu-item ${item.danger ? "danger" : ""}`, disabled: item.disabled, onclick: () => (close(), anchor.focus(), item.run()) }, h("span", {}, item.label), item.note && h("small", {}, item.note)),
  );
  const el = h("div", { class: "menu", role: "menu", onkeydown: (event) => {
    const at = rows.indexOf(document.activeElement);
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (step) rows[(at + step + rows.length) % rows.length].focus();
    else if (event.key === "Escape" || event.key === "Tab") (close(), anchor.focus());
    else return;
    event.preventDefault();
    event.stopPropagation();
  } }, rows);
  document.body.append(el);
  const place = anchor.getBoundingClientRect();
  el.style.top = `${Math.min(place.bottom + 4, innerHeight - el.offsetHeight - 8)}px`;
  el.style.left = `${Math.max(8, Math.min(place.right - el.offsetWidth, innerWidth - el.offsetWidth - 8))}px`;
  anchor.setAttribute("aria-expanded", "true");
  document.addEventListener("pointerdown", outside, true);
  rows.find((row) => !row.disabled)?.focus();
}

// -- answers of the model ----------------------------------------------------------------------

/** The part of Markdown that local models use, turned into elements. */
export function markdown(text) {
  const out = [];
  const lines = String(text).replace(/\r/g, "").split("\n");
  const inline = (raw) => {
    const parts = [];
    const pattern = /(`[^`]+`|\*\*[^*]+\*\*)/g;
    let at = 0;
    for (const match of raw.matchAll(pattern)) {
      parts.push(raw.slice(at, match.index));
      const token = match[0];
      parts.push(token[0] === "`" ? h("code", {}, token.slice(1, -1)) : h("strong", {}, token.slice(2, -2)));
      at = match.index + token.length;
    }
    return [...parts, raw.slice(at)];
  };
  for (let i = 0; i < lines.length; ) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
    } else if (line.startsWith("```")) {
      const code = [];
      for (i += 1; i < lines.length && !lines[i].startsWith("```"); i += 1) code.push(lines[i]);
      i += 1;
      out.push(h("pre", {}, h("code", {}, code.join("\n"))));
    } else if (/^\s*\|.*\|\s*$/.test(line)) {
      const rows = [];
      for (; i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i]); i += 1) rows.push(lines[i].trim().slice(1, -1).split("|").map((c) => c.trim()));
      const head = rows[1]?.every((c) => /^:?-+:?$/.test(c)) ? rows.splice(0, 2)[0] : null;
      out.push(h("div", { class: "table-wrap" }, h("table", {}, head && h("thead", {}, h("tr", {}, head.map((c) => h("th", {}, inline(c))))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, inline(c)))))))));
    } else if (/^#{1,6}\s/.test(line)) {
      out.push(h("h3", {}, inline(line.replace(/^#+\s*/, ""))));
      i += 1;
    } else if (/^\s*([-*•]|\d+[.)])\s+/.test(line)) {
      const ordered = /^\s*\d/.test(line);
      const items = [];
      for (; i < lines.length && /^\s*([-*•]|\d+[.)])\s+/.test(lines[i]); i += 1) items.push(h("li", {}, inline(lines[i].replace(/^\s*([-*•]|\d+[.)])\s+/, ""))));
      out.push(h(ordered ? "ol" : "ul", {}, items));
    } else {
      const text = [];
      for (; i < lines.length && lines[i].trim() && !/^(```|#{1,6}\s|\s*\||\s*([-*•]|\d+[.)])\s+)/.test(lines[i]); i += 1) text.push(lines[i]);
      if (!text.length) text.push(lines[i++]);
      out.push(h("p", {}, text.flatMap((t, n) => (n ? [h("br"), ...inline(t)] : inline(t)))));
    }
  }
  return out;
}

/** A small panel below a button, for a status and what can be done about it. */
export function openPanel(anchor, content) {
  const old = document.querySelector(".popover");
  old?.close?.();
  if (old?.anchor === anchor) return;
  const close = () => {
    el.remove();
    document.removeEventListener("pointerdown", outside, true);
    anchor.setAttribute("aria-expanded", "false");
  };
  const outside = (event) => !el.contains(event.target) && !anchor.contains(event.target) && close();
  const el = h("div", { class: "popover", role: "dialog", "aria-label": anchor.textContent, tabindex: "-1", onkeydown: (event) => event.key === "Escape" && (event.stopPropagation(), close(), anchor.focus()) });
  el.close = close;
  el.anchor = anchor;
  const draw = () => show(el, content(close, draw));
  draw();
  document.body.append(el);
  const place = anchor.getBoundingClientRect();
  el.style.top = `${place.bottom + 4}px`;
  el.style.right = `${Math.max(8, innerWidth - place.right)}px`;
  anchor.setAttribute("aria-expanded", "true");
  document.addEventListener("pointerdown", outside, true);
  el.focus();
}

/** Redraw a part of the page and put the keyboard focus back on the same control, or on the
 *  selected row when the control is gone. */
export function redraw(el, ...children) {
  const active = document.activeElement;
  const mark = el.contains(active) ? active.dataset.focus : null;
  show(el, ...children);
  if (mark) (el.querySelector(`[data-focus="${CSS.escape(mark)}"]`) || el.querySelector(".on[data-focus]") || el.querySelector("[data-focus]"))?.focus({ preventScroll: true });
}

/** Settings that most people leave alone. */
export const folded = (label, ...content) => h("details", { class: "more" }, h("summary", {}, label), h("div", { class: "stack" }, content));
export const field = (label, control, note) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), control, note && h("small", { class: "field-note" }, note));
export const options = (rows, value) => rows.map(([key, label, disabled = false]) => h("option", { value: key, selected: String(key) === String(value), disabled }, label));
export function check(label, checked, onchange, note) {
  const box = h("input", { type: "checkbox", checked, onchange: () => onchange?.(box.checked) });
  return Object.assign(h("label", { class: "check" }, box, h("span", {}, label, note && h("small", {}, note))), { box });
}
export function notice(kind, content, actions = []) {
  return h("div", { class: `notice ${kind}`, role: kind === "error" ? "alert" : undefined }, icon(kind === "ok" ? "ok" : "warn"), h("div", { class: "notice-text" }, content), actions.length ? h("div", { class: "notice-actions" }, actions) : null);
}
