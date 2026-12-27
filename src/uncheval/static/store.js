// What the window knows, and the connection that keeps it up to date.

import { t } from "./i18n.js";

export const app = { state: null, llm: null, tab: "digest" };

const bus = new EventTarget();
export const emit = (name, detail) => bus.dispatchEvent(new CustomEvent(name, { detail }));
export const listen = (name, run, signal) => bus.addEventListener(name, (event) => run(event.detail), { signal });

class ApiError extends Error {
  constructor(message, code, status) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

export async function api(method, path, body, { signal } = {}) {
  let answer;
  try {
    answer = await fetch(path, { method, signal, headers: { "x-uncheval": "1", ...(body === undefined ? {} : { "content-type": "application/json" }) }, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(t("アプリの内部につながりません。ウィンドウを閉じて、起動し直してください。"), "gone", 0);
  }
  const data = await answer.json().catch(() => null);
  if (!answer.ok) throw new ApiError(data?.error || t`処理できませんでした（${answer.status}）。`, data?.code || "", answer.status);
  return data;
}
export const get = (path, options) => api("GET", path, undefined, options);
export const post = (path, body = {}, options) => api("POST", path, body, options);

export async function reload() {
  app.state = await get("/api/state");
  emit("state");
  return app.state;
}

export async function checkModel(fresh = false) {
  try {
    app.llm = await get(`/api/llm?fresh=${fresh}`);
  } catch (error) {
    app.llm = { models: [], current: null, error: { code: error.code, message: error.message } };
  }
  emit("llm");
  return app.llm;
}

const handlers = {
  resync: () => reload(),
  connections: (e) => ((app.state.connections = e.connections), emit("connections")),
  resolve: (e) => {
    app.state.resolve = { state: e.state, error: e.error };
    emit("resolve");
  },
  job: (e) => {
    const jobs = app.state.jobs.filter((j) => j.id !== e.job.id);
    app.state.jobs = [e.job, ...jobs].sort((a, b) => b.updated - a.updated);
    emit("job", e.job);
  },
  job_deleted: (e) => {
    app.state.jobs = app.state.jobs.filter((j) => j.id !== e.job_id);
    emit("job_deleted", e.job_id);
  },
  chat_status: (e) => {
    Object.assign(app.state.chat, { running: e.running, can_continue: e.can_continue, context: e.context });
    emit("chat_status");
  },
  chat_entry: (e) => {
    const entries = app.state.chat.entries;
    const at = entries.findIndex((x) => x.id === e.entry.id);
    if (at < 0) entries.push(e.entry);
    else entries[at] = e.entry;
    emit("chat_entry", e.entry);
  },
  chat_delta: (e) => {
    const entry = app.state.chat.entries.find((x) => x.id === e.entry_id);
    if (!entry) return;
    entry[e.kind] = (entry[e.kind] || "") + e.piece;
    emit("chat_entry", entry);
  },
  chat_reset: () => {
    app.state.chat.entries = [];
    emit("chat_reset");
  },
};

export function connect() {
  const source = new EventSource(`/api/events?after=${app.state.event_id}`);
  source.onmessage = (message) => {
    const event = JSON.parse(message.data);
    handlers[event.topic]?.(event);
  };
  source.onerror = () => emit("line", false);
  source.onopen = () => emit("line", true);
}

// -- still pictures ---------------------------------------------------------------------------------

const pictures = new Map(); // key -> data URL, or null when Resolve gave none
let queue = [];
let busy = false;

/** Fill an <img> with a frame of the clip. Resolve takes pictures one after another, so requests
 *  are collected, and pictures that are no longer on the screen are not fetched at all. */
export function picture(img, job, offset, size = 320) {
  const key = `${job}:${offset}:${size}`;
  img.dataset.key = key;
  if (pictures.has(key)) return paint(img, pictures.get(key));
  queue.push({ img, job, offset, size, key });
  if (!busy) setTimeout(next, 30);
  return img;
}

/** The same for a long list: only what comes into view is fetched. */
export function pictureInView(img, job, offset, size) {
  if (pictures.has(`${job}:${offset}:${size}`)) return picture(img, job, offset, size);
  img.fetch = () => picture(img, job, offset, size);
  inView.observe(img);
  return img;
}
const inView = new IntersectionObserver((entries) => {
  for (const { isIntersecting, target } of entries) {
    if (!isIntersecting) continue;
    inView.unobserve(target);
    target.fetch();
  }
});

function paint(img, data) {
  img.classList.toggle("missing", !data);
  if (data) img.src = data;
  return img;
}

async function next() {
  if (busy) return;
  queue = queue.filter((q) => q.img.isConnected && q.img.dataset.key === q.key);
  if (!queue.length) return;
  busy = true;
  const { job, size } = queue[0];
  const group = queue.filter((q) => q.job === job && q.size === size);
  const offsets = [...new Set(group.map((q) => q.offset))].slice(0, 6);
  try {
    const { frames } = await get(`/api/jobs/${job}/frames?at=${offsets.join(",")}&size=${size}`);
    for (const offset of offsets) pictures.set(`${job}:${offset}:${size}`, frames[offset] ? `data:image/jpeg;base64,${frames[offset]}` : null);
  } catch {
    for (const offset of offsets) pictures.set(`${job}:${offset}:${size}`, null);
    setTimeout(() => offsets.forEach((offset) => pictures.get(`${job}:${offset}:${size}`) || pictures.delete(`${job}:${offset}:${size}`)), 20000);
  }
  for (const q of queue) if (pictures.has(q.key) && q.img.dataset.key === q.key) paint(q.img, pictures.get(q.key));
  queue = queue.filter((q) => !pictures.has(q.key));
  busy = false;
  if (queue.length) next();
}
