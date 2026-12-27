"""A stand-in for LM Studio. Nothing is loaded and nothing is computed.

    python -m tests.fakes.llm_server --port 18123        answers for the invented programme

In tests, `replies` scripts exact answers, including broken ones. When the script is empty,
a few fixed rules answer the app's own questions in a plausible way, slowly enough to look at
the interface while it works.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import zlib
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from uncheval.english import ENGLISH
from uncheval.prompts import ROLES, SPOKEN_REASONS, STAGES

BIG_MODEL = {"key": "huge-model-235b", "display_name": "Huge Model 235B", "size_bytes": 142_000_000_000, "max_context_length": 131072}


class FakeLLM:
    def __init__(
        self, replies: list[Any] | None = None, *, loaded: bool = True, context: int = 32768, vision: bool = True, token: str = "", native: bool = True,
        delay: float = 0.0, others: bool = True,
    ) -> None:  # fmt: skip
        self.replies, self.loaded, self.context, self.vision = list(replies or []), loaded, context, vision
        self.token, self.native, self.delay, self.others = token, native, delay, others
        self.requests: list[dict[str, Any]] = []
        self.aborted = 0
        self.app = FastAPI()
        self.app.get("/v1/models")(self._models)
        self.app.get("/api/v1/models")(self._native_models)
        self.app.post("/v1/chat/completions")(self._chat)

    def _refused(self, request: Request) -> JSONResponse | None:
        if self.token and request.headers.get("authorization") != f"Bearer {self.token}":
            return JSONResponse({"error": {"message": "An LM Studio API token is required", "code": "invalid_api_key"}}, status_code=401)
        return None

    async def _models(self, request: Request) -> Any:
        ids = ["local-editor-12b", *([BIG_MODEL["key"], "text-embedding-small"] if self.others else [])]
        return self._refused(request) or {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}

    async def _native_models(self, request: Request) -> Any:
        if not self.native:
            return JSONResponse({"error": "Unexpected endpoint"}, status_code=404)
        running = [{"id": "local-editor-12b", "config": {"context_length": self.context}}] if self.loaded else []
        able = {"vision": self.vision, "trained_for_tool_use": True}
        models = [{"type": "llm", "key": "local-editor-12b", "display_name": "Local Editor 12B", "size_bytes": 7_900_000_000, "max_context_length": 131072, "loaded_instances": running, "capabilities": able}]
        if self.others:
            models.append({"type": "llm", **BIG_MODEL, "loaded_instances": [], "capabilities": {"vision": False, "trained_for_tool_use": True}})
            models.append({"type": "embedding", "key": "text-embedding-small", "display_name": "Embedding", "loaded_instances": []})
        return self._refused(request) or {"models": models}

    async def _chat(self, request: Request) -> Any:
        refused = self._refused(request)
        if refused:
            return refused
        payload = await request.json()
        self.requests.append(payload)
        reply = self.replies.pop(0) if self.replies else answer_by_rule
        if callable(reply):
            reply = reply(payload)
        if isinstance(reply, str):
            reply = {"text": reply}
        if reply.get("status"):
            return JSONResponse(reply["body"], status_code=reply["status"])
        return StreamingResponse(self._stream(reply, bool((payload.get("stream_options") or {}).get("include_usage"))), media_type="text/event-stream")

    async def _stream(self, reply: dict[str, Any], usage: bool):
        def event(delta: dict[str, Any], finish: str | None = None) -> str:
            return f"data: {json.dumps({'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}, ensure_ascii=False)}\n\n"

        try:
            await asyncio.sleep(reply.get("wait", self.delay * 10))
            for key, field in (("thinking", "reasoning_content"), ("text", "content")):
                text = reply.get(key) or ""
                for i in range(0, len(text), 6):
                    yield event({field: text[i : i + 6]})
                    if self.delay:
                        await asyncio.sleep(self.delay)
            for n, (name, arguments) in enumerate(reply.get("calls") or []):
                raw = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
                yield event({"tool_calls": [{"index": n, "id": f"call_{n}", "type": "function", "function": {"name": name, "arguments": ""}}]})
                for i in range(0, len(raw), 20):
                    yield event({"tool_calls": [{"index": n, "function": {"arguments": raw[i : i + 20]}}]})
            yield event({}, reply.get("finish") or ("tool_calls" if reply.get("calls") else "stop"))
            if usage and reply.get("tokens"):  # comes last, without any choice
                yield f"data: {json.dumps({'choices': [], 'usage': {'prompt_tokens': 9, 'completion_tokens': reply['tokens']}})}\n\n"
            yield "data: [DONE]\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            self.aborted += 1
            raise


# -- rules that answer the app's own questions ----------------------------------------------

HIGHLIGHTS = [
    ("百年のあいだ光り続ける灯台", "導入", 5, "番組の主題を一文で言う"),
    ("灯りを守る七十八歳", "導入", 3, "主人公を紹介する"),
    ("船のためだけにあるんじゃない", "話題", 4, "意外な言い切り"),
    ("帰ってくる人のため", "山場", 5, "主題に触れる本人の言葉"),
    ("灯りを消すというのです", "話題", 5, "物語が動く事実"),
    ("足が動かんかった", "山場", 4, "気持ちが伝わる"),
    ("帰る場所を間違える", "話題", 3, "島の人の実感"),
    ("百倍を超えました", "話題", 4, "驚きのある数字"),
    ("消えませんでした", "見せ場", 5, "結末の言い切り"),
    ("子どもらに鍵を", "見せ場", 4, "次の世代へ渡す場面"),
    ("帰り道を照らしています", "締め", 5, "余韻の残る結び"),
]
STAGING = ("カメラ回って", "以上です", "お水", "いただきます", "飛行機の音")


def _rows(text: str, columns: int) -> list[list[str]]:
    return [line.split("|", columns - 1) for line in text.splitlines() if re.match(rf"\d+(\|[^|]*){{{columns - 1}}}", line)]


def answer_by_rule(payload: dict[str, Any]) -> dict[str, Any]:
    """Asked in English, it writes the words of the schema in English."""
    reply = _answer(payload)
    if '"Opening"' in str(payload.get("response_format")).replace("'", '"') or '"Keep"' in str(payload.get("response_format")).replace("'", '"'):
        for word in (*ROLES, *STAGES, *SPOKEN_REASONS):
            reply["text"] = re.sub(rf'("(?:role|stage|reason)": )"{word}"', rf'\1"{ENGLISH[word]}"', reply["text"])
    return reply


def _answer(payload: dict[str, Any]) -> dict[str, Any]:
    system = str(payload["messages"][0]["content"])
    last = payload["messages"][-1]["content"]
    shape = json.dumps((payload.get("response_format") or {}).get("json_schema", {}).get("schema", {}).get("properties", {}))
    if '"scenes"' in shape:
        parts = [{"role": role, "tells": reason, "shows": "", "scene": 0} for part, role, _, reason in HIGHLIGHTS if part in last]
        if not parts:  # only notes of the ranges are at hand
            parts = [{"role": "導入", "tells": "番組を伝える", "shows": "", "scene": 0}, {"role": "締め", "tells": "余韻を残す", "shows": "", "scene": 0}]
        return _json({"summary": "島の灯台と、それを守る人の一年。灯りを消す話が出て、島の人が動き、灯りは残る。", "theme": "灯りは、帰ってくる人のためにある。", "scenes": [], "parts": parts[:3] + parts[-2:] if len(parts) > 5 else parts}, "全体の流れをつかんでから、構成を考えます。")
    if '"note"' in shape:
        return _json({"note": f"灯台の話の一部。{len(last.splitlines())} 行。"}, "この範囲の話をまとめます。")
    if '"picks"' in shape:
        plan = dict(re.findall(r"^(\d+)\. [^:]+: (.+?)(?:（画: .*）| \(picture: .*\))?$", last, re.M))
        numbers = {tells: int(n) for n, tells in plan.items()}
        picks = [{"from": int(n), "to": int(n), "role": role, "score": score, "reason": reason, "part": numbers.get(reason, 0)} for n, _, _, text in _rows(last, 4) for part, role, score, reason in HIGHLIGHTS if part in text]
        return _json({"picks": picks}, "それぞれの行を、単独で意味が通るか、番組の主題に触れているかで比べています。")
    if '"order"' in shape:
        order, seen = [], set()
        rows = _rows(last, 6)
        for part, role, _, reason in HIGHLIGHTS:
            row = next((r for r in rows if part in r[5]), None)
            if row and role not in ("話題",) or (row and len(seen) < 6):
                seen.add(part)
                order.append({"c": int(row[0]), "role": role, "why": reason})
        picture = next((r for r in rows if re.search("語りなし|no speech", r[5]) and int(r[4]) >= 3), None)
        if picture:
            order.insert(2, {"c": int(picture[0]), "role": "画", "why": "語りの後に間を作る"})
        if not order:  # nothing is known of what is said: the best pictures, the strongest one last
            best = sorted(sorted(rows, key=lambda r: -int(r[4]))[:6], key=lambda r: int(r[4]))
            order = [{"c": int(r[0]), "role": "画", "why": f"画の強さ {r[4]}"} for r in best]
        return _json({"order": order[:7] + order[-1:] if len(order) > 8 else order}, "導入で番組を伝え、事実、感情、結末の順に並べます。")
    if '"pictures"' in shape:
        return _json({"pictures": _judge_pictures(last)}, "静止画を1枚ずつ見ています。")
    if '"items"' in shape:
        return _json({"items": _sort(_rows(re.split("判定する行|Lines to judge", last, maxsplit=1)[-1], 4))}, "言い直しの組と、待機している部分を探しています。")
    return _chat(payload["messages"], system)


def _json(value: Any, thinking: str) -> dict[str, Any]:
    return {"thinking": thinking * 3, "text": json.dumps(value, ensure_ascii=False)}


def _judge_pictures(parts: Any) -> list[dict[str, Any]]:
    out = []
    for n, part in enumerate((p for p in parts if p.get("type") == "image_url"), 1):
        data = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
        raw = b""
        for match in re.finditer(rb"IDAT", data):
            size = int.from_bytes(data[match.start() - 4 : match.start()], "big")
            raw = zlib.decompress(data[match.end() : match.end() + size])
        light = sum(raw[::101]) / max(1, len(raw[::101]))
        caption = bytes((250, 214, 60)) * 4 in raw
        picture = 0 if light < 30 else 1 + n % 3
        out.append({"n": n, "picture": picture, "text": 3 if caption else 0, "what": "暗くて見えない" if not picture else "大きな文字と海" if caption else ("海と島影", "夕方の海", "岬の遠景")[n % 3]})
    return out


def _sort(rows: list[list[str]]) -> list[dict[str, Any]]:
    out = []
    for number, _, length, text in rows:
        n, seconds = int(number), float(re.sub(r"[^\d.]", "", length) or 0)
        twin = re.search(r"(\d+)と似る|similar to (\d+)", text)
        if re.search("発話なし|no speech", text):
            item = {"stage": "外す候補", "reason": "無音・待機", "confidence": 84, "why": "前後とも段取りの会話で、待機と分かる"} if seconds >= 6 else {"stage": "要確認", "reason": "なし", "confidence": 50, "why": "間として効くかもしれない"}
        elif any(word in text for word in STAGING):
            item = {"stage": "外す候補", "reason": "段取り・雑談", "confidence": 92, "why": "撮影の段取りの会話"}
        elif twin and ("すみません" in text or "でも、最初のお客さん" in text):
            item = {"stage": "外す候補", "reason": "言い直し", "confidence": 88, "why": f"{twin.group(1) or twin.group(2)} 行目で言い直している", "same_as": int(twin.group(1) or twin.group(2))}
        elif len(text) < 8:
            item = {"stage": "要確認", "reason": "なし", "confidence": 55, "why": "短い相づち。間として使えるかも"}
        else:
            item = {"stage": "残す", "reason": "なし", "confidence": 90, "why": "本人の言葉として意味が通る"}
        out.append({"from": n, "to": n, **item})
    return out


def _chat(messages: list[dict[str, Any]], system: str) -> dict[str, Any]:  # noqa: ARG001
    at = max(i for i, m in enumerate(messages) if m["role"] == "user" and isinstance(m["content"], str))
    asked, done = messages[at]["content"], [m for m in messages[at + 1 :] if m["role"] == "tool"]
    results = [json.loads(m["content"]) if m["content"][:1] == "{" else {} for m in done]
    if done and not results[-1].get("ok"):
        return {"text": f"うまくいきませんでした。{results[-1].get('error', '')}\n\nほかに変えたところはありません。どうするか指示してください。"}
    if re.search(r"消して|削除|外して", asked):
        if not done:
            return {"thinking": "まず、開いているタイムラインの中身を確かめます。", "text": "タイムラインの中身を確認します。", "calls": [("timeline_get_overview", {})]}
        if len(done) == 1:
            row = results[0]["result"]["tracks"][0]["items"][1]
            if "詰めて" in asked:
                return {"text": "2番目のクリップを削除して、後ろを詰めます。", "calls": [("edit_delete_clips", {"item_ids": [row["item_id"]], "ripple": True})]}
            return {"thinking": "2番目のクリップを消します。後ろを詰めるかは聞かれていないので、詰めません。", "text": "2番目のクリップを削除します。後ろのクリップは詰めません。", "calls": [("edit_delete_clips", {"item_ids": [row["item_id"]], "ripple": False})]}
        return {"text": "削除しました。\n\n- **変えたこと**: V1 と A1 の2番目のクリップ\n- **変えていないこと**: 前後のクリップの位置、ほかのタイムライン\n\n空いた所はそのままです。詰める場合は、そう言ってください。"}
    if re.search(r"動かして|移動して", asked):
        if not done:
            return {"text": "タイムラインの中身を確認します。", "calls": [("timeline_get_overview", {})]}
        if len(done) == 1:
            row, at = results[0]["result"]["tracks"][0]["items"][2], re.search(r"[\d:;]{11}", asked)
            return {"text": "3番目のクリップを動かします。", "calls": [("edit_move_clip", {"item_id": row["item_id"], "position_tc": at[0] if at else "01:00:12:00"})]}
        return {"text": "動かしました。"}
    if re.search(r"作って|つくって|並べて", asked):
        if not done:
            return {"text": "素材を確認します。", "calls": [("studio_overview", {"search": "PGM"})]}
        # Older results may have been left out by now: like a real model, go by the own earlier calls.
        made = [json.loads(c["function"]["arguments"]) for m in messages[at + 1 :] for c in m.get("tool_calls") or []]
        clip = next((c["clip_id"] for c in made if "clip_id" in c), None) or results[0]["result"]["clips"][0]["clip_id"]
        if len(done) == 1:
            return {"text": "", "calls": [("studio_read_transcript", {"clip_id": clip})]}
        more = re.search(r"from_line=(\d+)", results[-1].get("result", {}).get("note", ""))
        if more:
            return {"text": "", "calls": [("studio_read_transcript", {"clip_id": clip, "from_line": int(more[1])})]}
        if "lines" in results[-1]["result"]:
            lines: dict[str, int] = {}
            for page in results:
                for row in _rows(page.get("result", {}).get("lines", ""), 4):
                    for part, *_ in HIGHLIGHTS:
                        if part in row[3]:
                            lines.setdefault(part, int(row[0]))
            wanted = [lines[p] for p in ("百年のあいだ光り続ける灯台", "帰ってくる人のため", "消えませんでした", "帰り道を照らしています") if p in lines]
            if "全部の発話" in asked:  # a card with many rows
                wanted = [int(row[0]) for page in results for row in _rows(page.get("result", {}).get("lines", ""), 4) if "発話なし" not in row[3]]
                return {"text": f"発話のある {len(wanted)} 行を順に並べます。", "calls": [("studio_build_timeline", {"clip_id": clip, "name": "灯台_全発話", "cuts": [{"from_line": n} for n in wanted]})]}
            return {"thinking": "導入、本人の言葉、結末、結びの順に並べます。", "text": f"導入 → 本人の言葉 → 結末 → 結び、の順に {len(wanted)} カットで作ります。", "calls": [("studio_build_timeline", {"clip_id": clip, "name": "灯台_抜粋", "cuts": [{"from_line": n} for n in wanted]})]}
        return {"text": f"「{results[-1]['result']['timeline']}」を作成しました。数値の照合も問題ありません。\n\n既存のタイムラインは変えていません。ライブ保存が有効だと自動保存されます。"}
    if not done:
        return {"thinking": "状態を確かめてから答えます。", "text": "", "calls": [("studio_overview", {})]}
    found = results[0]["result"]
    clips = "\n".join(f"| {c['name']} | {c['format']} |" for c in found["clips"])
    return {"text": f"プロジェクト「{found['project']}」（{found['project_format']}）を開いています。\n\n| 素材 | 形式 |\n|---|---|\n{clips}\n\n素材ごとに fps が違うので、新しいタイムラインは、使う素材の設定に合わせて作ります。"}


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18123)
    parser.add_argument("--delay", type=float, default=0.02)
    parser.add_argument("--token", default="")
    parser.add_argument("--unloaded", action="store_true")
    parser.add_argument("--no-vision", action="store_true")
    args = parser.parse_args()
    fake = FakeLLM(delay=args.delay, token=args.token, loaded=not args.unloaded, vision=not args.no_vision)
    uvicorn.run(fake.app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()


Reply = str | dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]
