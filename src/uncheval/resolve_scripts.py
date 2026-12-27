"""Scripts that run inside DaVinci Resolve through `run_script` of the bundled MCP server.

Rules for everything in this file:
* ASCII only, because the script engine rejects other characters. Data goes in as JSON.
* Project, clip and timeline are always looked up by the ids passed in, never by name or by
  "whatever is current", so a script cannot land in a project the user has switched to.
* Scripts that write only touch a timeline that this app created (checked by its id).
* `run_script` ends after at most 60 seconds, so long work is split into batches.
"""

from __future__ import annotations

import json
from typing import Any

_PRELUDE = r"""
import json, math, time
A = json.loads(__ARGS__)
_t0 = time.time()

def late(limit):
    return time.time() - _t0 > limit

def text(x):
    return "" if x is None else str(x).encode("utf-8", "replace").decode("utf-8")

def folders():
    todo = [(project.GetMediaPool().GetRootFolder(), [])]
    while todo:
        f, path = todo.pop(0)
        yield f, path
        for s in (f.GetSubFolderList() or []):
            todo.append((s, path + [text(s.GetName())]))

def same_project():
    if project is None or project.GetUniqueId() != A["project_id"]:
        raise Exception("STUDIO:PROJECT_CHANGED")

def find_clips(ids):
    want, found = set(ids), {}
    for f, path in folders():
        for c in (f.GetClipList() or []):
            u = c.GetUniqueId()
            if u in want:
                found[u] = c
                if len(found) == len(want):
                    return found
    raise Exception("STUDIO:CLIP_NOT_FOUND")

def timelines():
    for i in range(1, (project.GetTimelineCount() or 0) + 1):
        t = project.GetTimelineByIndex(i)
        if t:
            yield t

def pool_size():
    return sum(len(f.GetClipList() or []) for f, _ in folders())

def find_timeline(uid):
    for t in timelines():
        if t.GetUniqueId() == uid:
            return t
    raise Exception("STUDIO:TIMELINE_NOT_FOUND")

FORMAT_KEYS = ["useCustomSettings", "timelineFrameRate", "timelineDropFrameTimecode",
               "timelineInterlaceProcessing", "timelineResolutionWidth", "timelineResolutionHeight"]

def fmt(owner):
    s = owner.GetSettings() or {}
    return dict((k, s.get(k)) for k in FORMAT_KEYS)

def follows_project(t):
    return str((t.GetSettings() or {}).get("useCustomSettings")) != "1"

def tracks(t):
    out = {}
    for kind in ("video", "audio", "subtitle"):
        out[kind] = [len(t.GetItemListInTrack(kind, i) or []) for i in range(1, (t.GetTrackCount(kind) or 0) + 1)]
    return out

def about(t):
    return {"id": t.GetUniqueId(), "name": text(t.GetName()), "start": t.GetStartFrame(), "end": t.GetEndFrame(),
            "start_tc": text(t.GetStartTimecode()), "format": fmt(t), "tracks": tracks(t)}

PROPS = {"FPS": "fps", "Frames": "frames", "Start TC": "start_tc", "End TC": "end_tc", "Resolution": "resolution",
         "Drop frame": "drop", "Field Dominance": "field", "Enable Deinterlacing": "deinterlace",
         "Audio Ch": "audio_channels", "Type": "type", "Video Codec": "codec", "Format": "container", "Usage": "usage", "Duration": "duration",
         "File Path": "path", "Sample Rate": "sample_rate"}

SHOWN = []
def shown_fps():
    # Sound files have the rate of the project, but their length is written in the rate of the open timeline.
    if not SHOWN:
        SHOWN.append(text(((project.GetCurrentTimeline() or project).GetSettings() or {}).get("timelineFrameRate")))
    return SHOWN[0]

def clip_info(c, path):
    p = c.GetClipProperty() or {}
    d = dict((v, text(p.get(k))) for k, v in PROPS.items())
    d.update({"id": c.GetUniqueId(), "name": text(c.GetName()), "folder": path, "is_timeline": c.GetTimeline() is not None})
    if d["duration"] and not d["frames"]:
        d["duration_fps"] = shown_fps()
    return d

def audio_mapping(c):
    try:
        return json.loads(c.GetAudioMapping() or "{}")
    except Exception:
        return {}

def marks(c):
    # In and Out points, for the picture and for the sound. Without a range Resolve places what lies between them.
    try:
        return c.GetMarkInOut() or {}
    except Exception:
        return {}

def lasts(d):
    # Film and sound. Nothing else is asked for tracks, ranges, fields or speech, which it cannot have:
    # Resolve 21.1.2 quit once while a script was dealing with stills.
    try:
        return int(float(d["frames"] or 0)) > 1 or d["audio_channels"] not in ("", "0")
    except Exception:
        return False

def restore_project(before):
    # Importing a timeline can change settings of the whole project. Put every value back.
    def diff():
        now = project.GetSettings() or {}
        return [k for k in before if before.get(k) != now.get(k)]
    changed = diff()
    if changed:
        size = ["timelineResolutionWidth", "timelineResolutionHeight"]
        project.SetSettings(dict((k, before[k]) for k in size if k in before))
        for k in diff():
            try:
                project.SetSettings({k: before[k]})
            except Exception:
                pass
    return {"changed": changed, "left": diff()}

def own_timeline():
    same_project()
    t = find_timeline(A["timeline_id"])
    if text(t.GetName()) != A["name"]:
        raise Exception("STUDIO:TIMELINE_RENAMED")
    project.SetCurrentTimeline(t)
    now = project.GetCurrentTimeline()
    if not now or now.GetUniqueId() != A["timeline_id"]:
        raise Exception("STUDIO:WRONG_TIMELINE")
    return t

def remove_audio_track(t, index):
    # Straight after another change to the track, this made 21.1.2 quit: its window was still drawing it.
    time.sleep(0.3)
    return t.DeleteTrack("audio", index)

def by_start(t, kind, index):
    items = [x for x in (t.GetItemListInTrack(kind, index) or []) if x.GetType() == kind]
    return sorted(items, key=lambda x: x.GetStart())
"""

# -- reading ------------------------------------------------------------------------------

#: Small enough to run every few seconds: which project and timeline are open, in what format.
PULSE = r"""
if project is None:
    result = {"project": None, "version": text(resolve.GetVersionString())}
else:
    t = project.GetCurrentTimeline()
    result = {
        "version": text(resolve.GetVersionString()),
        "project": {"id": project.GetUniqueId(), "name": text(project.GetName()), "format": fmt(project),
                    "timelines": project.GetTimelineCount() or 0},
        "timeline": None if not t else {"id": t.GetUniqueId(), "name": text(t.GetName()), "start": t.GetStartFrame(),
                                        "end": t.GetEndFrame(), "start_tc": text(t.GetStartTimecode()), "format": fmt(t)},
    }
"""

TIMELINES = r"""
same_project()
out, cut = [], False
for t in timelines():
    if late(A["seconds"]):
        cut = True
        break
    out.append(about(t))
result = {"timelines": out, "truncated": cut}
"""

CLIPS = r"""
same_project()
q = A["query"].casefold()
hits, bins, total, cut = [], [], 0, False
for f, path in folders():
    if late(A["seconds"]):
        cut = True
        break
    clips = f.GetClipList() or []
    bins.append({"path": path, "clips": len(clips)})
    if A["folder"] is not None and path[:len(A["folder"])] != A["folder"]:
        continue
    for c in clips:
        if q and q not in text(c.GetName()).casefold():
            continue
        if not A["include_timelines"] and c.GetTimeline() is not None:
            continue
        total += 1
        if total > A["offset"] and len(hits) < A["limit"] and not late(A["seconds"]):
            hits.append(clip_info(c, path))
result = {"clips": hits, "bins": bins, "total": total, "truncated": cut or late(A["seconds"])}
"""

CLIP = r"""
same_project()
c = find_clips([A["clip_id"]])[A["clip_id"]]
path = []
for f, p in folders():
    if any(x.GetUniqueId() == A["clip_id"] for x in (f.GetClipList() or [])):
        path = p
        break
d = clip_info(c, path)
d.update({"audio_mapping": {}, "counts_fields": False, "transcript": {"segments": 0, "language": ""}})
if lasts(d):
    d["audio_mapping"] = audio_mapping(c)
    # Resolve addresses interlaced clips by field. One index past the last frame tells which unit applies.
    try:
        n = int(float(d["frames"] or 0))
        if n and d["resolution"]:
            probe = c.ExportFrame(n, {"outputType": "encodedString", "encodedImageFormat": "jpg", "maxDimension": 16})
            d["counts_fields"] = bool((probe or {}).get("success"))
    except Exception:
        pass
    segments = (c.GetTranscription() or {}).get("segments") or []
    if segments:
        d["transcript"] = {"segments": len(segments), "language": text((c.GetTranscription() or {}).get("language"))}
result = d
"""

#: In the order of the tool server: by id, then by exact name, then without regard to case.
FIND_CLIPS = r"""
same_project()
want, small = set(A["refs"]), set(r.lower() for r in A["refs"])
by_id, by_name, by_small = {}, {}, {}
for f, path in folders():
    for c in (f.GetClipList() or []):
        u, n = c.GetUniqueId(), text(c.GetName())
        if u in want:
            by_id[u] = [(c, path)]
        if n in want:
            by_name.setdefault(n, []).append((c, path))
        if n.lower() in small:
            by_small.setdefault(n.lower(), []).append((c, path))
result = []
for r in A["refs"]:
    found = by_id.get(r) or by_name.get(r) or by_small.get(r.lower()) or []
    if len(found) != 1:
        result.append(None)
        continue
    c, path = found[0]
    d = clip_info(c, path)
    result.append(dict(d, audio_mapping=audio_mapping(c), marks=marks(c)) if lasts(d) else d)
"""

TRANSCRIPT = r"""
same_project()
c = find_clips([A["clip_id"]])[A["clip_id"]]
tr = c.GetTranscription() or {}
seg = tr.get("segments") or []
out = []
for s in seg[A["offset"]:A["offset"] + A["limit"]]:
    out.append([text(s.get("start")), text(s.get("end")), text(s.get("speaker")), text(s.get("text")),
                [[text(w.get("start")), text(w.get("end")), text(w.get("text"))] for w in (s.get("words") or [])]])
result = {"language": text(tr.get("language")), "total": len(seg), "segments": out}
"""

FRAMES = r"""
same_project()
c = find_clips([A["clip_id"]])[A["clip_id"]]
out = []
for n in A["offsets"]:
    if late(A["seconds"]):
        break
    r = c.ExportFrame(int(n), {"outputType": "encodedString", "encodedImageFormat": "jpg", "maxDimension": A["size"]}) or {}
    out.append({"offset": n, "data": r.get("data") if r.get("success") else None, "error": text(r.get("error"))})
result = out
"""

TIMELINE_ITEMS = r"""
same_project()
t = find_timeline(A["timeline_id"]) if A["timeline_id"] else project.GetCurrentTimeline()
if not t:
    raise Exception("STUDIO:NO_TIMELINE")
d, things = about(t), {}
d["items"], d["truncated"] = {}, False
d["markers"] = dict((str(int(float(k))), [text(v.get("color")), text(v.get("name"))]) for k, v in (t.GetMarkers() or {}).items())
for kind in ("video", "audio", "subtitle"):
    for i in range(1, (t.GetTrackCount(kind) or 0) + 1):
        rows = []
        for x in (t.GetItemListInTrack(kind, i) or []):
            if late(A["seconds"]):
                d["truncated"] = True
                break
            sort = "subtitle" if kind == "subtitle" else text(x.GetType())
            row = {"id": x.GetUniqueId(), "type": sort, "name": text(x.GetName()), "start": x.GetStart(), "end": x.GetEnd()}
            if sort == "audio":  # sound can begin and end between two frames, and then takes up both of them
                row.update({"start": int(round(x.GetStart(True), 3) // 1), "end": -int(-round(x.GetEnd(True), 3) // 1)})
            if sort not in ("transition", "subtitle"):  # titles on a video track are of the type "generator"
                row["enabled"] = bool(x.GetClipEnabled())
                if A["links"]:
                    row["linked"] = [y.GetUniqueId() for y in (x.GetLinkedItems() or [])]
            if sort == kind and kind != "subtitle":
                m = x.GetMediaPoolItem()
                row.update({"clip_id": m.GetUniqueId() if m else None,
                            "source_start": x.GetSourceStartTime(), "source_end": x.GetSourceEndTime(), "source_frame": x.GetSourceStartFrame(),
                            # Material that is not used, as time on this timeline. Resolve says 352.0000000000053.
                            "left": round(x.GetLeftOffset(True) or 0, 3), "right": round(x.GetRightOffset(True) or 0, 3)})
                if A["fades"] and kind == "audio":
                    row["fades"] = x.GetFades()
            rows.append(row)
            things[row["id"]] = (x, row)
        d["items"][kind + str(i)] = {"sub_type": text(t.GetTrackSubType("audio", i)) if kind == "audio" else "", "locked": bool(t.GetIsTrackLocked(kind, i)), "rows": rows}
for u in A["about"]:  # what these clips and the ones linked to them are made of
    for v in [u] + ((things[u][1].get("linked") or []) if u in things else []):
        if v in things and things[v][1]["type"] not in ("generator", "subtitle", "transition"):
            m = things[v][0].GetMediaPoolItem()
            things[v][1]["material"] = clip_info(m, []) if m else None
result = d
"""

#: Everything a build must leave alone, for the comparison before and after.
SNAPSHOT = r"""
same_project()
result = {"settings": dict((k, text(v)) for k, v in (project.GetSettings() or {}).items()),
          "timelines": dict((t.GetUniqueId(), [text(t.GetName()), t.GetStartFrame(), t.GetEndFrame(), tracks(t)]) for t in timelines()),
          "current": project.GetCurrentTimeline().GetUniqueId() if project.GetCurrentTimeline() else None}
"""

# -- writing: only timelines created by this app ------------------------------------------

PROJECT_FORMAT = r"""
same_project()
result = fmt(project)
"""

#: The imported file has the size of the project, and the new timeline gets its own size afterwards.
#: With another size in the file, Resolve changes the size of the project as well.
#: With a "clip_id" the file has cuts from that clip. It is looked for in its own folder, and nothing is added to the media pool.
BUILD_CREATE = r"""
same_project()
if A["name"] in [text(t.GetName()) for t in timelines()]:
    raise Exception("STUDIO:NAME_EXISTS")
if project.IsRenderingInProgress():
    raise Exception("STUDIO:RENDERING")
before = project.GetSettings() or {}
mp = project.GetMediaPool()
places, material = [mp.GetRootFolder()], None
if A["clip_id"]:
    find_clips([A["clip_id"]])
    places = [f for f, _ in folders() if A["clip_id"] in [c.GetUniqueId() for c in (f.GetClipList() or [])]]
    material = pool_size()
# While no timeline uses the project settings, Resolve gives the project the frame rate of the
# imported file, and that cannot be changed back. An empty timeline stands in for the moment.
stand_in = None
if not any(follows_project(t) for t in timelines()):
    stand_in = mp.CreateEmptyTimeline(A["stand_in"])
    if not stand_in:
        raise Exception("STUDIO:CREATE_FAILED")
known = set(t.GetUniqueId() for t in timelines())
t = None
try:
    t = mp.ImportTimelineFromFile(A["path"], {"timelineName": A["name"], "importSourceClips": False, "sourceClipsFolders": places})
    if not t or t.GetUniqueId() in known:
        raise Exception("STUDIO:CREATE_FAILED")
    for key, value in A["own"]:
        if str(fmt(t)[key]) != value:
            if follows_project(t):
                t.SetSettings({"useCustomSettings": "1"})
            t.SetSettings({key: value})
    want = A["audio_tracks"]
    if want and text(t.GetTrackSubType("audio", 1)) != want[0]:
        if t.AddTrack("audio", want[0]) and t.GetTrackCount("audio") > 1:
            remove_audio_track(t, 1)
except Exception:
    if t and t.GetUniqueId() not in known:
        mp.DeleteTimelines([t])
    raise
finally:
    if stand_in:
        mp.DeleteTimelines([stand_in])
    restored = restore_project(before)
d = about(t)
d["audio_sub_type"] = text(t.GetTrackSubType("audio", 1)) if t.GetTrackCount("audio") else ""
d["project_settings"] = restored
d["added"] = pool_size() - material - 1 if A["clip_id"] else 0  # the timeline itself is in there, too
result = d
"""

#: Resolve looks for the channel that an XML names only in the first audio track of the material. With
#: two or more mono tracks, the second one and those behind it are connected to nothing (21.1.2).
BUILD_CONNECT = r"""
before = project.GetSettings() or {}
t = own_timeline()
connected = 0
for i, n in enumerate(A["channels"], 1):
    m = json.dumps({"track_mapping": {"1": {"channel_idx": [n], "mute": False, "type": "mono"}}})
    for x in by_start(t, "audio", i):
        try:
            now = [k.get("channel_idx") for k in json.loads(x.GetSourceAudioChannelMapping() or "{}").get("track_mapping", {}).values()]
        except Exception:
            now = None
        if now != [[n]] and x.GetMediaPoolItem() and x.SetSourceAudioChannelMapping(m):
            connected += 1
result = {"connected": connected, "project_settings": restore_project(before)}
"""

#: Which channels of the material each audio track plays.
SOUND_SOURCES = r"""
same_project()
t = find_timeline(A["timeline_id"])
out = []
for i in range(1, (t.GetTrackCount("audio") or 0) + 1):
    used = set()
    for x in by_start(t, "audio", i):
        try:
            tracks_of_it = json.loads(x.GetSourceAudioChannelMapping() or "{}").get("track_mapping") or {}
        except Exception:
            tracks_of_it = {}
        numbers = [int(n) for k in tracks_of_it.values() if not k.get("mute") for n in (k.get("channel_idx") or [])]
        used.add(tuple(numbers))
    out.append(sorted(used))
result = out
"""

BUILD_FILL = r"""
before = project.GetSettings() or {}
t = own_timeline()
if A["first"] and by_start(t, "video", 1):
    raise Exception("STUDIO:NOT_EMPTY")
clips = find_clips([c["clip_id"] for c in A["cuts"]])
pool = project.GetMediaPool()
def info(c, start, end, record):
    return {"mediaPoolItem": clips[c["clip_id"]], "startFrame": start, "endFrame": end, "recordFrame": record, "trackIndex": 1}

m = A["mixed"]
if not m:
    pool.AppendToTimeline([info(c, c["start"], c["end"], c["record"]) for c in A["cuts"]])
else:
    # Between two frame rates Resolve rounds, so the first or the last picture can lie outside the cut.
    # Each cut is looked at after it was placed, and placed again a little shorter until only its own
    # pictures are seen. The next one starts where it really ended, so that no gap appears.
    step = 1.0 / m["parts"]
    before_it = by_start(t, "video", 1)[-1:]
    for c in A["cuts"]:
        record = before_it[0].GetEnd() if before_it else c["record"]
        start, end, x = c["start"], c["end"], None
        for attempt in range(8):
            if x:
                t.DeleteClips([x] + list(x.GetLinkedItems() or []))
            got = pool.AppendToTimeline([info(c, start, end, record)]) or []
            x = ([y for y in got if y and y.GetType() == "video"] or [None])[0]
            if not x:
                break
            if abs(x.GetSourceStartFrame() / float(m["parts"]) - start) > 3:
                raise Exception("STUDIO:SOURCE_SHIFT")
            first = x.GetSourceStartTime() * m["rate"] - m["base"]
            last = first + (x.GetEnd() - x.GetStart() - m["unit"]) * m["rate"] / m["timeline"]
            if math.floor(first + 0.02) < c["start"] and end - start > step:
                start += step
            elif math.floor(last + 0.02) >= c["end"] and c["end"] < m["limit"] and end - start > step:
                end -= step
            else:
                break
        if x:
            before_it = [x]
result = {"rows": [[x.GetStart(), x.GetEnd()] for x in by_start(t, "video", 1)], "project_settings": restore_project(before)}
"""

BUILD_CLEAR = r"""
t = own_timeline()
items = []
for kind in ("video", "audio"):
    for i in range(1, (t.GetTrackCount(kind) or 0) + 1):
        items += by_start(t, kind, i)
result = {"removed": bool(t.DeleteClips(items)) if items else True, "left": len(by_start(t, "video", 1))}
"""

BUILD_AUDIO = r"""
before = project.GetSettings() or {}
t = own_timeline()
out = {"merged": None, "crossfades": 0, "joins": 0, "crossfade_type": "", "fade_out": None}
if A["merge_stereo"]:
    m = json.dumps({"track_mapping": {"1": {"channel_idx": [1, 2], "mute": False, "type": "stereo"}}})
    out["merged"] = all([x.SetSourceAudioChannelMapping(m) for x in by_start(t, "audio", 1)])
    if out["merged"]:
        for i in range(t.GetTrackCount("audio"), 1, -1):
            remove_audio_track(t, i)
names = ["Cross Fade +3 dB", "Cross Fade 0 dB", "Cross Fade -3 dB"]
for i in range(1, (t.GetTrackCount("audio") or 0) + 1):
    items = by_start(t, "audio", i)
    if A["crossfade"] > 0:
        for a, b in zip(items, items[1:]):
            if a.GetEnd() != b.GetStart():
                continue
            out["joins"] += 1
            for nm in list(names):
                if a.AddTransition({"type": nm, "category": "audio", "position": "end", "alignment": "center", "duration": A["crossfade"]}):
                    out["crossfades"] += 1
                    out["crossfade_type"] = nm
                    names = [nm]
                    break
    if items and A["fade_out"] > 0:
        # Resolve refuses a fade that is longer than the clip.
        ok = items[-1].SetFades({"FadeIn": 0, "FadeOut": min(A["fade_out"], items[-1].GetDuration())})
        out["fade_out"] = bool(ok) and out["fade_out"] is not False
out["project_settings"] = restore_project(before)
result = out
"""

#: Colours, disabled clips and markers for the review timeline of the material sorting.
#: The answer counts what was wanted and what really took effect.
BUILD_MARK = r"""
t = own_timeline()
done = {"coloured": [0, 0], "disabled": [0, 0], "markers": [0, 0]}
def note(key, ok):
    done[key][0] += 1
    done[key][1] += 1 if ok else 0
rows = {}
for kind in ("video", "audio"):
    for i in range(1, (t.GetTrackCount(kind) or 0) + 1):
        for x in by_start(t, kind, i):
            rows.setdefault(x.GetStart(), []).append(x)
for m in A["marks"]:
    for x in rows.get(m["start"]) or [None]:
        if m.get("color"):
            note("coloured", x and x.SetClipColor(m["color"]))
        if m.get("disable"):
            note("disabled", x and x.SetClipEnabled(False) and not x.GetClipEnabled())
    if m.get("marker"):
        k = m["marker"]
        note("markers", t.AddMarker(m["start"] - t.GetStartFrame(), k["color"], k["name"], k["note"], max(1, k["duration"]), "uncheval"))
result = done
"""

#: Undo for a build: removes the timeline that this app created, and nothing else.
DISCARD = r"""
before = project.GetSettings() or {}
same_project()
found = [t for t in timelines() if t.GetUniqueId() == A["timeline_id"]]
if found and text(found[0].GetName()) != A["name"]:
    raise Exception("STUDIO:TIMELINE_RENAMED")
ok = project.GetMediaPool().DeleteTimelines(found) if found else True  # someone was faster
if A["back_to"]:
    for x in timelines():
        if x.GetUniqueId() == A["back_to"]:
            project.SetCurrentTimeline(x)
            break
result = {"deleted": bool(ok), "project_settings": restore_project(before)}
"""

SHOW_TIMELINE = r"""
same_project()
t = find_timeline(A["timeline_id"])
result = {"shown": bool(project.SetCurrentTimeline(t))}
"""


def compose(body: str, args: dict[str, Any]) -> str:
    """Prelude + arguments + body, guaranteed to be ASCII."""
    # The inner dumps makes ASCII JSON, the outer one turns it into a Python string literal.
    literal = json.dumps(json.dumps(args, ensure_ascii=True))
    script = _PRELUDE.replace("__ARGS__", literal) + body
    script.encode("ascii")
    return script
