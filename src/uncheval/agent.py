"""The chat: a model that works step by step with tools, under the user's control.

A turn runs in the background and writes to the event log, so closing or reloading the
window neither stops it nor loses a pending approval. The conversation sent to the model is
always complete: every tool call has a result, also after a stop or an error.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from .changes import FORESEEN, Board, Forecast, differences, foresee, in_frames, playhead, setback, speed_refusal, unfit
from .config import AppConfig
from .contract import NEIGHBOURS
from .events import EventHub
from .hearing import Hearing
from .i18n import keep_language, tr
from .llm import LLMClient, LLMError, ModelInfo, Reply, estimate_tokens, message_tokens, text_tool_calls
from .mcp_bridge import MCPConnection, ScriptFailure, ToolInfo, ToolResult, error_text, maybe_done
from .prompts import chat_system
from .resolve_api import Clip, ResolveApi
from .studio_tools import TOOLS as STUDIO
from .studio_tools import StudioTools
from .timecode import Format, Rate
from .tool_policy import (
    BLOCKED, COMPACT, DANGER, OFF_BY_DEFAULT, PLACING, READ, REST, RISK_LABELS, SETTLED, SHOWS, VIEW, NameBook, as_offered, compact, definition, explain, item_ids, label_of, needs_approval,
    read_arguments, risk_of, summary_of, without_added,
)  # fmt: skip

log = logging.getLogger(__name__)

FLUSH_SECONDS = 0.06
SAME_CALL_LIMIT = 3
#: Resolve redraws its window after every change. Removing a track 0.02 seconds after the clips on it
#: made 21.1.2 quit with "Assertion failed: layerItem", so it gets a moment after each change.
SETTLE = 0.3
#: How long a turn waits for a server that is not connected (seconds). One that hangs is tried further behind.
PATIENCE = 8.0
#: Placing and moving stop here. Every other change is only announced with a warning when the timeline cannot be read.
UNSEEN = "タイムラインか素材を読み取れず、置く先が空いているかと、fps が合うかを確かめられないため、実行していません。Resolve に付属のサーバーとの接続と、Resolve に確認画面が開いたままになっていないかを見てください。"


#: For the card, after a look at the timeline behind a change that nobody confirmed.
NOT_SEEN = "読み直した時点では、タイムラインに変化はありません。後から変わることもあります。"
#: Why everything behind such a change stops, and what the model has to do then.
UNSURE = "前の操作が実行済みかどうか分からない"
_LOOK = "同じ変更を送り直さないでください。Resolve の画面で確かめるよう、ユーザーに伝えてください。"


class ChatError(Exception):
    pass


class Agent:
    def __init__(self, config: Callable[[], AppConfig], llm: LLMClient, primary: MCPConnection, api: ResolveApi, hub: EventHub, hearing: Hearing) -> None:
        self._config, self.llm, self.primary, self.api, self.hub = config, llm, primary, api, hub
        self.studio = StudioTools(api, hearing)
        self.messages: list[dict[str, Any]] = []
        self.entries: list[dict[str, Any]] = []
        self.book = NameBook()
        self._task: asyncio.Task[None] | None = None
        self._approvals: dict[str, asyncio.Future[bool]] = {}
        self._count = 0
        self.can_continue = False
        self.context_note: dict[str, int] = {}
        #: What nobody can use now although the settings allow it: the reason, and the operations.
        self._limits: dict[str, list[str]] = {}
        #: The last change that was sent and never confirmed. Until a person has looked, every other one is asked for.
        self._doubt = ""

    # -- state for the screen ----------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def snapshot(self) -> dict[str, Any]:
        return {"entries": self.entries, "running": self.running, "can_continue": self.can_continue, "context": self.context_note}

    def _status(self) -> None:
        self.hub.publish("chat_status", running=self.running, can_continue=self.can_continue, context=self.context_note)

    def _add(self, kind: str, **data: Any) -> dict[str, Any]:
        self._count += 1
        entry = {"id": f"m{self._count}", "type": kind, "at": time.time(), **data}
        self.entries.append(entry)
        self.hub.publish("chat_entry", entry=entry)
        return entry

    def _update(self, entry: dict[str, Any], **data: Any) -> None:
        entry.update(data)
        self.hub.publish("chat_entry", entry=entry)

    def _notice(self, level: str, text: str, code: str = "") -> None:
        self._add("notice", level=level, text=text, code=code)

    # -- control ---------------------------------------------------------------------------------

    def send(self, text: str) -> None:
        text = text.strip()
        if not text:
            raise ChatError(tr("メッセージを入力してください。"))
        if self.running:
            raise ChatError(tr("まだ実行中です。止めてから送ってください。"))
        self._add("user", text=text)
        self.messages.append({"role": "user", "content": text})
        self._begin()

    def resume(self) -> None:
        """Go on after the step limit, an error or a stop."""
        if self.running:
            raise ChatError(tr("まだ実行中です。"))
        if not self.messages:
            raise ChatError(tr("続ける会話がありません。"))
        if self.messages[-1]["role"] == "assistant":
            self.messages.append({"role": "user", "content": tr("続けてください。")})
        self._begin()

    def _begin(self) -> None:
        self.can_continue = False
        self._task = asyncio.create_task(self._turn(), name="chat-turn")
        self._status()

    async def stop(self) -> None:
        if self.running and self._task:
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=8)

    async def reset(self) -> None:
        """A new conversation. Waits for a running turn, so that it cannot write into the new one."""
        await self.stop()
        self.messages, self.entries, self.book = [], [], NameBook()
        self.can_continue, self.context_note = False, {}
        self._limits, self._doubt = {}, ""
        self.hub.publish("chat_reset")
        self._status()

    def approve(self, entry_id: str, approved: bool) -> None:
        future = self._approvals.pop(entry_id, None)
        if future is None or future.done():
            raise ChatError(tr("この確認は、もう有効ではありません。"))
        future.set_result(approved)

    # -- tools -----------------------------------------------------------------------------------

    def toolbox(self) -> list[dict[str, Any]]:
        """All tools with their risk and whether they are offered to the model, for the settings.

        Those of the chat server are listed also when it is not there, or lacks one, with the reason.
        """
        cfg = self._config()
        rows = []
        known = {name: ToolInfo(name, "", {}) for name in NEIGHBOURS}
        for source, tools in (("app", STUDIO), ("mcp", {**known, **self.primary.tools})):
            for info in tools.values():
                if info.name in BLOCKED:
                    continue
                off, problem = "", self._unusable(info.name)
                if info.name in cfg.disabled_tools:
                    off = tr("設定でオフにしています。")
                elif info.name in cfg.enabled_tools:
                    pass
                elif info.name in OFF_BY_DEFAULT:
                    off = tr(OFF_BY_DEFAULT[info.name])
                elif cfg.tool_profile == "compact" and info.name not in COMPACT:
                    off = tr("よく使うツールだけを渡す設定のため、オフです。")
                risk = risk_of(info.name, None, info)
                rows.append(
                    {"name": info.name, "label": label_of(info.name), "risk": risk, "risk_label": tr(RISK_LABELS[risk]), "source": source, "on": not (off or problem), "enabled": not off,
                     "usable": not problem, "reason": problem or off, "description": summary_of(info)[0][:300], "asks": needs_approval(info.name, risk, cfg.approval_mode)}
                )  # fmt: skip
        return rows

    def _unusable(self, name: str) -> str:
        """Why nobody can use this tool now, whatever the settings say, or an empty string."""
        if name in STUDIO:
            return self.api.problem
        if problem := self.primary.problem:
            return problem
        if name not in self.primary.tools:
            return tr("つながっているサーバーに、このツールがありません。")
        if problem := self.primary.unfit.get(name, ""):
            return problem
        return tr("置く先が空いているかを確かめられないため、使えません。{0}", self.api.problem) if name in PLACING and self.api.problem else ""

    def _offered(self) -> dict[str, ToolInfo]:
        names = {row["name"] for row in self.toolbox() if row["on"]}
        return {n: as_offered(t) for n, t in {**self.primary.tools, **STUDIO}.items() if n in names}

    def _tell_limits(self) -> None:
        """Say which operations cannot be used, and why, before the model starts. Once for each reason."""
        rows, limits = self.toolbox(), {}
        for row in rows:
            if row["enabled"] and not row["usable"] and row["risk"] != READ:
                limits.setdefault(row["reason"], []).append(row["label"])
        if not any(row["on"] for row in rows):
            limits = limits or {tr("設定で、すべてのツールをオフにしています。"): []}
            if limits.keys() != self._limits.keys():
                self._notice("warning", tr("使えるツールがないため、会話だけできます。編集や確認はできません。\n理由: ") + "\n".join(limits), "no_tools")
        else:
            for reason, labels in limits.items():
                if reason not in self._limits:
                    self._notice("warning", tr("いまは、次の操作を使えません: {0}。\n理由: {1}", tr("、").join(labels), reason), "limits")
        self._limits = limits

    # -- one turn --------------------------------------------------------------------------------

    async def _turn(self) -> None:
        keep_language()
        try:
            await self._reach()
            self._tell_limits()
            await self._work()
        except asyncio.CancelledError:
            self._notice("info", tr("停止しました。"), "stopped")
            self.can_continue = True
        except LLMError as exc:
            self._notice("error", str(exc), exc.code)
            self.can_continue = True
        except Exception as exc:
            log.exception("chat turn failed")
            self._notice("error", tr("予期しないエラーです（{0}）。ログに記録しました。", type(exc).__name__), "bug")
            self.can_continue = True
        finally:
            for entry in self.entries:
                if entry["type"] == "assistant" and not entry["done"]:
                    self._update(entry, done=True)
                elif entry["type"] == "tool" and entry["state"] in ("preparing", "waiting", "running"):
                    unclear = entry["state"] == "running" and entry["risk"] != READ
                    self._update(entry, state="uncertain" if unclear else "skipped", summary=maybe_done(tr("結果を受け取る前に停止しました。")) if unclear else tr("実行していません。"))
                    if unclear and entry["risk"] != VIEW:
                        self._doubt = entry["title"]
            self._approvals.clear()
            self._repair()
            self._task = None
            self._status()
            self.hub.attention()

    def _repair(self) -> None:
        """Give every call without a result one, otherwise servers reject the next request."""
        out: list[dict[str, Any]] = []
        for i, message in enumerate(self.messages):
            out.append(message)
            if message["role"] != "assistant" or not message.get("tool_calls"):
                continue
            answered = set()
            for later in self.messages[i + 1 :]:
                if later["role"] != "tool":
                    break
                answered.add(later["tool_call_id"])
            # Results follow directly, so the missing ones can be added after them.
            missing = [c for c in message["tool_calls"] if c["id"] not in answered]
            for call in missing:
                out.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"ok": False, "error": tr("途中で停止しました。実行していないか、実行済みの可能性があります。")}, ensure_ascii=False)}
                )
        self.messages = out

    async def _work(self) -> None:
        cfg = self._config()
        model = await self.llm.current_model()
        offered = self._offered()
        tools = [definition(t) for t in offered.values()]
        repeated: dict[str, int] = {}
        acted: set[str] = set()
        held = ""  # why nothing more may be changed in this turn, whatever the model answers next
        for _ in range(cfg.max_steps):
            reply = await self._ask(model, tools)
            calls = reply.tool_calls or text_tool_calls(reply.text, set(offered))
            message: dict[str, Any] = {"role": "assistant", "content": reply.text}
            if calls and not reply.tool_calls:
                message["content"] = ""  # the call was written as text; keep it only as a call
                self._update(self._last_assistant(), text="")
            if reply.cut_off and calls:
                # The last call may be incomplete. Running it could do something else than meant.
                self._notice("error", tr("出力の上限に達し、ツールの指示が途中で切れたため、実行していません。{0}", reply.advice), "length")
                if reply.text:
                    self.messages.append({"role": "assistant", "content": reply.text})
                self.can_continue = True
                return
            if not calls:
                if reply.text:
                    self.messages.append(message)
                    if reply.cut_off:
                        self._notice("warning", tr("答えが途中で切れています。「続ける」で続きを頼めます。"), "length")
                        self.can_continue = True
                    return
                if reply.cut_off:
                    self._notice("error", tr("考えている途中で出力の上限に達し、答えが出ませんでした。{0}", reply.advice), "length")
                else:
                    self._notice("warning", tr("モデルが何も答えませんでした。言い方を変えるか、もう一度試してください。"), "empty")
                self.can_continue = True
                return
            message["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": _storable(c.arguments)}} for c in calls]
            self.messages.append(message)
            blocked = held
            pictures: list[dict[str, Any]] = []
            for call in calls:
                key = f"{call.name}:{call.arguments}"
                repeated[key] = repeated.get(key, 0) + 1
                result, blocked = await self._run_call(call.id, call.name, call.arguments, offered, model, blocked, repeated[key])
                self.messages.append({"role": "tool", "tool_call_id": call.id, "content": result["text"]})
                pictures += result["images"]
                if result.get("unclear"):
                    held = blocked
                if result.get("acted"):  # looking again after a change is no repetition
                    acted.add(key)
                    repeated = {k: n for k, n in repeated.items() if k in acted}
            if pictures:  # after all results: servers expect them right behind the calls
                self.messages.append({"role": "user", "content": pictures})
            if max(repeated.values()) > SAME_CALL_LIMIT:
                self._notice("warning", tr("同じ操作を繰り返しているため、止めました。頼み方を変えるか、続けるか選んでください。"), "loop")
                self.can_continue = True
                return
        self._notice("info", tr("手数の上限（{0} 手）に達したので、いったん止めました。「続ける」で再開できます。", cfg.max_steps), "steps")
        self.can_continue = True

    def _last_assistant(self) -> dict[str, Any]:
        return next(e for e in reversed(self.entries) if e["type"] == "assistant")

    async def _ask(self, model: ModelInfo, tools: list[dict[str, Any]]) -> Reply:
        """One model answer, streamed to the screen in small batches."""
        entry = self._add("assistant", text="", thinking="", done=False)
        waiting: dict[str, str] = {"text": "", "thinking": ""}
        last = [time.monotonic()]

        def flush() -> None:
            for kind, piece in waiting.items():
                if piece:
                    entry[kind] += piece
                    self.hub.publish("chat_delta", entry_id=entry["id"], kind=kind, piece=piece)
                    waiting[kind] = ""
            last[0] = time.monotonic()

        def on_delta(kind: str, piece: str, _tokens: int) -> None:
            waiting[kind] += piece
            if time.monotonic() - last[0] > FLUSH_SECONDS:
                flush()

        limit = self.llm.context_of(model)
        fixed = estimate_tokens(tools)
        reply = None
        for attempt, share in enumerate((0.62, 0.35)):
            messages = [{"role": "system", "content": chat_system(self._config().system_prompt, self._limits)}, *self._fitted(int(limit * share) - fixed)]
            self.context_note = {"used": message_tokens(messages) + fixed, "limit": limit}
            self._status()
            try:
                reply = await self.llm.chat(messages, tools=tools or None, on_delta=on_delta)
                break
            except LLMError as exc:
                if exc.code != "context" or attempt:
                    raise
        flush()
        assert reply is not None
        self._update(entry, text=reply.text, thinking=reply.thinking, done=True)
        return reply

    def _fitted(self, room: int) -> list[dict[str, Any]]:
        """The conversation, shortened from the oldest end until it fits. The stored one stays whole."""
        messages: list[dict[str, Any]] = []
        for m in self.messages:
            if messages and messages[-1]["role"] == m["role"] == "user":  # many models insist on taking turns
                messages[-1]["content"] = _joined(messages[-1]["content"], m["content"])
            else:
                messages.append(dict(m))
        room = max(room, 400)

        def too_long() -> bool:
            return message_tokens(messages) > room

        if too_long():  # 1. old pictures and old tool results
            old = [i for i, m in enumerate(messages) if m["role"] == "tool" or isinstance(m["content"], list)][:-2]
            for i in old:
                if not too_long():
                    break
                if isinstance(messages[i]["content"], list):
                    messages[i]["content"] = tr("（以前に見た静止画は省略）")
                elif len(messages[i]["content"]) > 160:
                    messages[i]["content"] = json.dumps({"note": tr("古い結果は省略しました。必要なら、もう一度ツールで確認してください。")}, ensure_ascii=False)
        dropped = False
        while too_long():  # 2. whole earlier exchanges, always from one user message to the next
            starts = [i for i, m in enumerate(messages) if m["role"] == "user" and (i == 0 or messages[i - 1]["role"] == "assistant")]
            if len(starts) < 2:
                break
            messages, dropped = messages[starts[1] :], True
        while too_long():  # 3. earlier steps of the current request, keeping the request itself
            steps = [i for i, m in enumerate(messages) if m["role"] == "assistant"]
            if len(steps) < 3:
                break
            messages, dropped = [messages[0], *messages[steps[1] :]], True
        if dropped and messages and isinstance(messages[0]["content"], str):
            messages[0]["content"] = tr("（これより前のやり取りは、長さの都合で省略しています）\n{0}", messages[0]['content'])
        return messages

    # -- one tool call -----------------------------------------------------------------------------

    async def _run_call(self, call_id: str, name: str, raw: str, offered: dict[str, ToolInfo], model: ModelInfo, blocked: str, times: int) -> tuple[dict[str, Any], str]:
        """Returns the result for the model, and the reason why later changes must not run.

        The model planned all calls of one answer at once. When any of them did not work, the
        ones behind it may rest on something that never happened.
        """

        def failed(text: str) -> dict[str, Any]:
            return {"text": json.dumps({"ok": False, "error": text}, ensure_ascii=False), "images": []}

        info = offered.get(name)
        if info is None:
            why = next((row["reason"] for row in self.toolbox() if row["name"] == name), tr("このアプリにはないツールです。")) or tr("この依頼の途中で使えるようになったため、次の依頼から使えます。")
            self._add("tool", call=call_id, name=name, title=label_of(name), risk=READ, state="failed", rows=[], warnings=[], summary=tr("実行していません。{0}", why))
            return failed(tr("「{0}」は使えません。{1} 使えるもの: {2}", name, why, ', '.join(offered) or tr("なし"))), blocked or tr("使えないツールの指示があった")
        arguments, problem = read_arguments(raw, info.schema)
        risk = risk_of(name, arguments, info)
        about = explain(name, arguments or {}, self.book)
        entry = self._add("tool", call=call_id, name=name, risk=risk, risk_label=tr(RISK_LABELS[risk]), state="preparing", summary="", raw=raw, **about)
        changes = risk not in (READ, VIEW)
        if arguments is None:
            self._update(entry, state="failed", summary=problem)
            return failed(problem), blocked or tr("引数を読めない操作があった")
        if blocked and changes:
            self._update(entry, state="skipped", summary=tr("実行していません（{0}ため）。", blocked))
            return failed(tr("{0}ため、この変更は実行していません。{1}", blocked, tr(_LOOK) if blocked == tr(UNSURE) else tr("状況を確かめてから、やり直してください。"))), blocked
        if name == "edit_clip_properties" and (problem := speed_refusal(arguments)):
            self._update(entry, state="failed", summary=problem)
            return failed(problem), tr("前の操作を実行できなかった")
        if times > SAME_CALL_LIMIT:
            self._update(entry, state="skipped", summary=tr("同じ操作の繰り返しのため、実行していません。"))
            return failed(tr("同じ操作を繰り返しています。別の方法を考えるか、ユーザーに相談してください。")), blocked or tr("同じ操作の繰り返しがあった")

        if problem := await self._not_now(name):
            self._update(entry, state="failed", summary=problem)
            return failed(problem), blocked or tr("前の操作を実行できなかった")

        if name in STUDIO:
            shown = await self.studio.explain(name, arguments)
            if shown is not None:
                self._update(entry, rows=shown["rows"] or entry["rows"], warnings=shown["warnings"], keeps=shown["keeps"])
                if shown["errors"]:
                    text = " ".join([*shown["errors"], tr("何も実行していません。")])
                    self._update(entry, state="failed", summary=text)
                    return failed(text), tr("タイムラインを作成できなかった")
        where = await self._target() if changes else None
        sent, ahead, unsure = {**without_added(name, arguments), **SETTLED.get(name, {})}, None, ""
        if where and name not in STUDIO:
            # Say what will happen around the clips as they are now, and let the window point at them.
            refusal = "" if where["key"][1] or name not in FORESEEN else tr("開いているタイムラインがありません。timeline_switch で開いてから、やり直してください。何も実行していません。")
            if name in FORESEEN and not refusal:
                ahead, _ = await self._look_ahead(name, arguments, where)
                if ahead is None and name in PLACING:
                    refusal = tr(UNSEEN)
                unsure = "" if ahead else tr("タイムラインを読み取れないため、ほかのクリップにどう影響するかを確かめられません。Resolve の画面で確かめてから許可してください。")
            elif name == "timeline_create" and arguments.get("clips"):
                refusal, sent["clips"] = await self._for_new(arguments)
            known = await self._known(arguments["clips"]) if name.startswith("mediapool_") and arguments.get("clips") else []
            about = explain(name, arguments, self.book)
            if name == "mediapool_delete_clips":
                _tell_losses(about, known)
            if ahead:
                sent, refusal, risk = ahead.send, ahead.refusal, DANGER if ahead.hit else risk
                about["rows"], about["warnings"] = ahead.dress(about["rows"]), [*about["warnings"], *ahead.warnings]
            items, hits = [*item_ids(arguments), *(ahead.along if ahead else [])], ahead.hit if ahead else []
            self._update(entry, target=where["label"], items=items, hits=hits, risk=risk, risk_label=tr(RISK_LABELS[risk]), **about)
            if refusal:
                self._update(entry, state="failed", summary=refusal)
                return failed(refusal), tr("前の操作を実行できなかった")
        elif changes and name not in STUDIO:
            if name in PLACING or (name == "timeline_create" and arguments.get("clips")):
                self._update(entry, state="failed", summary=tr(UNSEEN))
                return failed(tr(UNSEEN)), tr("前の操作を実行できなかった")
            unsure = tr("いま開いているタイムラインを、アプリからは確認できません。Resolve の画面で確かめてから許可してください。")
        if name == "edit_playhead" and (problem := await self._aim(entry, arguments, sent)):
            self._update(entry, state="failed", summary=problem)
            return failed(problem), blocked
        if unsure and name == "edit_trim_clip" and any(
            (arguments.get(f"trim_{edge}_{unit}") or 0) < 0 for edge in ("start", "end") for unit in ("frames", "sec")
        ):
            text = tr("のばす先が空いているかを確かめられないため、トリムできません。何も実行していません。")
            self._update(entry, state="failed", summary=text)
            return failed(text), tr("前の操作を実行できなかった")
        if unsure:
            if any(key.endswith("_tc") for key in arguments.keys() - sent.keys()):
                text = tr("タイムラインを読み取れないため、タイムコードでは位置を指定できません。何も実行していません。")
                self._update(entry, state="failed", summary=text)
                return failed(text), tr("前の操作を実行できなかった")
            self._update(entry, warnings=[*entry["warnings"], unsure])
        doubt = self._doubt if changes else ""
        if doubt:
            self._update(entry, warnings=[tr("前の「{0}」は、実行済みの可能性があります。同じ変更が二重にならないか、Resolve の画面で確かめてから許可してください。", doubt), *entry["warnings"]])

        if needs_approval(name, risk, self._config().approval_mode) or unsure or doubt or (ahead and ahead.retimed):
            future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self._approvals[entry["id"]] = future
            self._update(entry, state="waiting")
            self.hub.attention()
            approved = await future
            if not approved:
                self._update(entry, state="denied", summary=tr("許可しなかったため、実行していません。"))
                return failed(tr("ユーザーが許可しませんでした。別の案を出すか、どうしたいかを尋ねてください。")), tr("前の操作が許可されなかった")
            self._update(entry, state="preparing")  # the last checks take a moment, and the buttons mean nothing any more
            if doubt:
                self._doubt = ""  # a person has looked

        started = time.monotonic()
        found = None
        limit = max(500, int(self.llm.context_of(model) * 0.18))
        if name in STUDIO or risk == READ:
            self._update(entry, state="running")
            result = await (self.studio.call(name, arguments, limit) if name in STUDIO else self.primary.call(name, sent))
        else:
            if self.api.writing.locked():
                self._update(entry, state="preparing", summary=tr("ほかの変更が終わるのを待っています。"))
            async with self.api.writing:
                # Only from here on nobody else in this app can open another timeline.
                if problem := await self._not_now(name):  # the server may have gone, or be another one, since the question
                    self._update(entry, state="skipped", summary=problem)
                    return failed(problem), tr("前の操作を実行できなかった")
                if where and (moved := await self._moved(where)):
                    self._update(entry, state="skipped", summary=moved)
                    return failed(moved), tr("対象のタイムラインが変わった")
                before, text = None, ""
                if ahead:  # everything is read again, and has to come to what the card said
                    now, before = await self._look_ahead(name, arguments, where)
                    if now is None:
                        text = tr("確認した後に、対象のタイムラインを読み取れなくなったため、実行していません。")
                    elif now != ahead:
                        text = tr("確認した後にタイムラインが変わったため、実行していません。{0}", now.refusal)
                elif where and name == "timeline_create" and arguments.get("clips"):
                    text, clips = await self._for_new(arguments)
                    if not text and clips != sent["clips"]:
                        text = tr("確認した後に素材が変わったため、実行していません。")
                elif changes:
                    before = await self._picture_of_timeline()
                if text:
                    self._update(entry, state="skipped", summary=text)
                    return failed(tr("{0}いまの状態を確かめてから、やり直してください。", text)), tr("確認した後に状態が変わった")
                self._update(entry, state="running", summary="")
                started = time.monotonic()
                result = await self.primary.call(name, sent)
                if changes:
                    await asyncio.sleep(SETTLE)
                after = await self._picture_of_timeline() if before else None
                found = differences(before, after) if before and after else None
                if not found and name not in SHOWS:
                    found = None  # colours, names and the like are not compared
        unclear = result.uncertain and risk != READ
        if unclear and name not in STUDIO:
            result.error = maybe_done(result.error)
        elif not result.sent:
            result.error += tr("実行していません。")
        elif not result.ok and "NoneType" in result.error:  # the server stumbled over the nothing that Resolve returned
            result = ToolResult(False, error=tr("Resolve がこの操作を受け付けませんでした。位置がふさがっていないか、トラックや素材があるかを確かめてください。"))
        if name in ("edit_playhead", "resolve_get_status", "timeline_get_overview"):
            result.data = in_frames(result.data, await self._open_format())
        self.book.learn(result.data)
        body: dict[str, Any] = {"ok": result.ok}
        if result.error:
            body["error"] = result.error[:800]
        data = result.data
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in ("ok", "error", "report")}
        if data not in (None, "", {}, []):
            body["result"] = data
        if found is not None:
            body["changed"] = found or [tr(NOT_SEEN) if unclear else tr("タイムラインに変化はありませんでした")]
        if unclear:
            body["next"] = tr(_LOOK)
        text = compact(body, limit, tr(REST.get(name, "")))
        self._finish(entry, result, found, time.monotonic() - started, text)
        if changes or risk == VIEW:
            await self.api.refresh()
        images = self._images_for(model, result)
        if unclear and changes:
            self._doubt = entry["title"]
            return {"text": text, "images": images, "unclear": True}, tr(UNSURE)
        return {"text": text, "images": images, "acted": result.ok and risk != READ}, blocked if result.ok else blocked or tr("前の操作が失敗した")

    def _finish(self, entry: dict[str, Any], result: ToolResult, found: list[str] | None, seconds: float, text: str) -> None:
        report = result.data.get("report") if isinstance(result.data, dict) else None
        state = "done" if result.ok else "uncertain" if result.uncertain and entry["risk"] != READ else "failed"
        summary, told = "" if result.ok else result.error, ""
        if not result.ok and result.data is not None and entry["name"] not in STUDIO:  # so these are not the app's own words
            told = error_text(result.data)
            summary = summary if state == "uncertain" else setback(result.data, found, entry["risk"] == READ)
        if report is not None:
            summary = tr("「{0}」を作成し、数値を照合しました。", report['timeline']['name']) if report["ok"] else tr("作成しましたが、予定と違うところがあります。")
        elif result.ok and found is not None and not found:
            summary = tr("成功と返りましたが、タイムラインに変化はありません。")
        elif state == "uncertain" and found is not None:
            summary += tr("読み直すと、次の所が変わっていました。") if found else tr(NOT_SEEN)
        images = [{"mime": i["mime"], "data": i["data"], "label": i.get("label", "")} for i in result.images[:6]]
        self._update(entry, state=state, summary=summary[:600], told=told[:800], changes=found, report=report, images=images, seconds=round(seconds, 1), result=text)

    def _images_for(self, model: ModelInfo, result: ToolResult) -> list[dict[str, Any]]:
        if not result.images:
            return []
        if not self.llm.sees_pictures(model):
            return []
        parts: list[dict[str, Any]] = [{"type": "text", "text": tr("ツールが取り出した静止画です。")}]
        for image in result.images[:6]:
            parts.append({"type": "text", "text": image.get("label", tr("静止画"))})
            parts.append({"type": "image_url", "image_url": {"url": f"data:{image['mime']};base64,{image['data']}"}})
        return parts

    # -- what really changed ---------------------------------------------------------------------------

    async def _reach(self) -> None:
        """Another try for the servers that are not connected: they may be back by now."""
        if not (self.primary.ready and self.api.connection.ready):
            await asyncio.gather(self.primary.reach(PATIENCE), self.api.connection.reach(PATIENCE))
            await self.api.refresh()

    async def _not_now(self, name: str) -> str:
        """Why this tool cannot be used at this moment, or an empty string. Nothing has been sent then."""
        if self._unusable(name):
            await self._reach()
        problem = self._unusable(name)
        return tr("実行していません。{0}", problem) if problem else ""

    async def _target(self) -> dict[str, Any] | None:
        """Project and timeline that a change would go to."""
        pulse = await self.api.refresh() if self.api.available else None
        if not pulse or not pulse.get("project"):
            return None
        timeline = pulse.get("timeline") or {}
        name = timeline.get("name") or tr("（タイムラインなし）")
        return {"key": (pulse["project"]["id"], timeline.get("id")), "name": name, "label": f"{pulse['project']['name']} ／ {name}"}

    async def _moved(self, where: dict[str, Any]) -> str:
        """Why a change must not run any more: another timeline is open, or nobody can tell."""
        now = await self._target()
        if now is None:
            return tr("開いているタイムラインを確かめられなくなったため、実行していません。")
        if now["key"] != where["key"]:
            return tr("開いているタイムラインが「{0}」から「{1}」に変わったため、実行していません。", where['name'], now['name'])
        return ""

    async def _look_ahead(self, name: str, arguments: dict[str, Any], where: dict[str, Any] | None) -> tuple[Forecast | None, dict[str, Any] | None]:
        """What a change will do to the open timeline, and the timeline as it was read for that. No forecast when it cannot be told.

        The timeline comes last, so that nothing else has to be read between a look at it and the change.
        """
        material: list[Clip | None] = []
        if name == "edit_add_clips":
            try:
                material = await self._material(arguments["clips"])
            except ScriptFailure:
                return None, None
        state = await self._picture_of_timeline(links=True, about=item_ids(arguments) if name == "edit_move_clip" else ())
        if state is None or not state["format"] or not where or state["id"] != where["key"][1]:
            return None, state
        board = Board(state)
        self.book.names.update({key: board.place(key) for key in board.clips})
        return foresee(name, arguments, board, material), state

    async def _material(self, refs: list[str]) -> list[Clip | None]:
        found = await self.api.find_clips((self.api.pulse or {})["project"]["id"], refs)
        self.book.names.update({clip.id: clip.name for clip in found if clip})
        return found

    async def _known(self, refs: list[str]) -> list[Clip]:
        """What the media pool says about these. Learns their names on the way."""
        try:
            return [clip for clip in await self._material(refs) if clip]
        except ScriptFailure:
            return []

    async def _for_new(self, arguments: dict[str, Any]) -> tuple[str, list[str]]:
        """Why these clips must not go on the new timeline, which runs at the given rate or at the project's. And their ids."""
        rate = arguments.get("fps") or (((self.api.pulse or {}).get("project") or {}).get("format") or {}).get("fps")
        try:
            fmt = Format(Rate.parse(rate), 1920, 1080)
            found = await self._material(arguments["clips"])
        except (ScriptFailure, ValueError) as exc:
            return tr("素材とタイムラインの fps を確かめられないため、実行していません。{0}", exc), []
        if lost := tr("、").join(tr("「{0}」", ref) for ref, clip in zip(arguments["clips"], found, strict=True) if clip is None):
            return tr("素材 {0} が見つからないか、同じ名前のものが複数あります。mediapool_list_clips で確かめて、clip_id で指定してください。何も実行していません。", lost), []
        clips = [clip for clip in found if clip]
        return next((text for clip in clips if (text := unfit(clip, fmt))), ""), [clip.id for clip in clips]

    async def _open_format(self) -> Format | None:
        timeline = ((await self.api.refresh() if self.api.available else None) or {}).get("timeline") or {}
        return Format.from_dict(timeline["format"]) if timeline.get("format") else None

    async def _aim(self, entry: dict[str, Any], arguments: dict[str, Any], sent: dict[str, Any]) -> str:
        """Puts the place for the playhead into `sent` in the form that Resolve takes. Returns a problem, if any."""
        timeline = ((await self.api.refresh() if self.api.available else None) or {}).get("timeline") or {}
        if not timeline.get("format"):
            return ""
        try:
            aimed, shown = playhead(arguments, timeline)
        except ValueError as exc:
            return str(exc)
        if shown:
            sent.clear()
            sent.update(aimed)
            self._update(entry, rows=[{"key": "to", "label": tr("位置"), "value": shown}])
        return ""

    async def _picture_of_timeline(self, *, links: bool = False, about: Sequence[str] = ()) -> dict[str, Any] | None:
        if not self.api.available or not (self.api.pulse or {}).get("timeline"):
            return None
        try:
            project_id = self.api.pulse["project"]["id"]  # type: ignore[index]
            items = await self.api.timeline_items(project_id, None, links=links, about=about)
            return None if items["truncated"] else items
        except ScriptFailure:
            return None


def _tell_losses(about: dict[str, Any], clips: list[Clip]) -> None:
    """What goes besides the entries themselves when these are deleted from the media pool."""
    edits = [clip.name for clip in clips if clip.raw.get("is_timeline")]
    used = [tr("{0}（{1} か所）", clip.name, clip.raw['usage']) for clip in clips if clip.raw.get("usage") not in (None, "", "0")]
    if edits:
        about["rows"].append({"key": "edits", "label": tr("このうちタイムライン"), "value": "\n".join(edits)})
        about["warnings"].append(tr("素材ではなく、タイムラインが含まれます。消すと、その編集の内容がなくなります。"))
    if used:
        about["rows"].append({"key": "used", "label": tr("タイムラインで使用中"), "value": "\n".join(used)})
        about["warnings"].append(tr("タイムラインで使っている素材が含まれます。消すと、そのクリップは「メディア オフライン」になります。"))


def _storable(arguments: str) -> str:
    """Arguments for the stored conversation. Servers parse them again and refuse broken ones."""
    try:
        if isinstance(json.loads(arguments or "{}"), dict):
            return arguments or "{}"
    except ValueError:
        pass
    return json.dumps({"unreadable": arguments[:300]}, ensure_ascii=False)


def _joined(first: Any, second: Any) -> Any:
    """Two user messages as one. Pictures make a message a list of parts."""
    if isinstance(first, str) and isinstance(second, str):
        return f"{first}\n\n{second}"
    parts = lambda c: [{"type": "text", "text": c}] if isinstance(c, str) else c  # noqa: E731
    return [*parts(first), *parts(second)]
