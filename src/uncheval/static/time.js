// Timecodes and lengths. A timecode has colons, a length is written as in scripts: 1'02"13.

import { t } from "./i18n.js";

const two = (n) => String(n).padStart(2, "0");

/** Seconds of the day as 01:02:03, for rulers. */
export const clock = (seconds) => [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60].map(two).join(":");

/** Frame count to timecode. Drop frame leaves out 2 numbers per minute at 30, 4 at 60. */
export function tc(count, nominal, drop) {
  const per = drop ? nominal / 15 : 0;
  const day = nominal * 86400 - per * 9 * 144;
  let n = ((Math.round(count) % day) + day) % day;
  if (drop) {
    const ten = nominal * 600 - per * 9;
    const rest = n % ten;
    n += per * 9 * Math.floor(n / ten);
    if (rest >= nominal * 60) n += per * (1 + Math.floor((rest - nominal * 60) / (nominal * 60 - per)));
  }
  const seconds = Math.floor(n / nominal);
  return `${two(Math.floor(seconds / 3600))}:${two(Math.floor(seconds / 60) % 60)}:${two(seconds % 60)}${drop ? ";" : ":"}${two(n % nominal)}`;
}

/** Frame count at which a whole second of the clock starts. */
export function countAt(seconds, nominal, drop) {
  const minutes = Math.floor(seconds / 60);
  return seconds * nominal - (drop ? (nominal / 15) * (minutes - Math.floor(minutes / 10)) : 0);
}

export function length(frames, nominal) {
  const n = Math.abs(Math.round(frames));
  const seconds = Math.floor(n / nominal);
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const head = hours ? `${hours}:${two(minutes % 60)}'` : minutes ? `${minutes}'` : "";
  return `${frames < 0 ? "-" : ""}${head}${head ? two(seconds % 60) : seconds}"${two(n % nominal)}`;
}

export const clipTc = (clip, offset) => tc(clip.start_frame + offset, clip.nominal, clip.drop);

export function when(seconds) {
  const date = new Date(seconds * 1000);
  const time = `${date.getHours()}:${two(date.getMinutes())}`;
  return date.toDateString() === new Date().toDateString() ? time : `${date.getMonth() + 1}/${date.getDate()} ${time}`;
}

export function duration(seconds) {
  const n = Math.round(seconds);
  return n < 60 ? t`${n}秒` : t`${Math.floor(n / 60)}分${n % 60 ? t`${n % 60}秒` : ""}`;
}
