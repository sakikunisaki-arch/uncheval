// The language of the page. Every text is written in Japanese in the scripts; english.js has the English for it.
// t`{…}` and t("…") work alike. What follows "##" is never shown: it tells apart what is one word in Japanese
// and several in English. `{0:cut|cuts}` in english.js is the first word for 1 and the second for the rest.
//
// The server writes the language into the page (app.py), so it is known before any script runs.

import english from "./english.js";

export const language = document.documentElement.lang;

export function t(text, ...values) {
  const key = Array.isArray(text) ? text.map((part, i) => part + (i < values.length ? `{${i}}` : "")).join("") : text;
  const words = (language === "en" ? english[key] ?? key : key).split("##")[0];
  return words.replace(/\{(\d+)(?::([^|}]*)\|([^}]*))?\}/g, (_, n, one, many) => (one === undefined ? String(values[n] ?? "") : String(values[n]) === "1" ? one : many));
}
