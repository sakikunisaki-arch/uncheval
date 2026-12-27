"""Client for local OpenAI-compatible servers (LM Studio, llama.cpp, Strata, Ollama ...).

Three things matter more here than with a cloud API: never start loading a huge model by
accident, know how much context the loaded model really has, and stop at once when asked.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from .config import AppConfig
from .i18n import tr

DEFAULT_CONTEXT = 8192
MIN_ANSWER_TOKENS = 512
#: Upper limit for one answer, thinking included. Stops a model that runs in circles.
MAX_ANSWER_TOKENS = 16384

#: kind ("thinking" / "text"), piece, and about how many tokens the answer has so far
Delta = Callable[[str, str, int], None]


class LLMError(Exception):
    """A problem with the model server, explained for the screen. `code` picks the remedy."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ModelInfo:
    id: str
    name: str = ""
    kind: str = "llm"  # llm / embedding
    loaded: bool | None = None  # None: the server does not say
    context: int | None = None  # tokens of the loaded model
    max_context: int | None = None
    size_bytes: int | None = None
    vision: bool | None = None
    tools: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class Reply:
    text: str = ""
    thinking: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish: str = ""
    limit: int = 0  # tokens this answer was allowed to have
    tokens: int = 0  # as the server counted them, 0 when it does not say

    @property
    def cut_off(self) -> bool:
        return self.finish == "length"

    @property
    def advice(self) -> str:
        """What helps against an answer that was cut off."""
        if self.limit >= MAX_ANSWER_TOKENS:
            return tr("思考（reasoning）を短くする設定にするか、別のモデルを試してください。")
        return tr("コンテキスト長を増やすか、思考（reasoning）を短くする設定にしてください。コンテキスト長は、モデルを読み込むときの値と、「設定」→「モデル」の値の、短い方になります。")


def estimate_tokens(value: Any) -> int:
    """Cautious token estimate that works for Japanese, for other scripts than the Latin one, and for JSON."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    wide = sum(1 for c in text if ord(c) > 0x2E7F)
    other = sum(1 for c in text if 0x370 <= ord(c) <= 0x1FFF)
    return int(wide * 0.95 + other * 0.6 + (len(text) - wide - other) * 0.32) + 4


def _tokens_of(piece: str) -> int:
    """Servers send an answer token by token. Only a longer piece holds several."""
    return min(1, len(piece)) if len(piece) <= 24 else estimate_tokens(piece)


def message_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            total += sum(600 if p.get("type") == "image_url" else estimate_tokens(p.get("text", "")) for p in content)
        else:
            total += estimate_tokens(content or "")
        if message.get("tool_calls"):
            total += estimate_tokens(message["tool_calls"])
        total += 6
    return total


class LLMClient:
    def __init__(self, config: Callable[[], AppConfig], transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._config = config
        self._transport = transport
        #: One request at a time: two long prompts at once only slow a local machine down.
        self.lock = asyncio.Lock()
        #: Models the user agreed to load during this launch.
        self.may_load: set[str] = set()
        self._models: list[ModelInfo] = []
        self._models_for = ""
        self._models_at = 0.0
        #: What a model or its server refused, as (model, name of the option).
        self._refused: set[tuple[str, str]] = set()
        #: Tokens by the count of the server for each one counted here, by model.
        self._scale: dict[str, float] = {}

    # -- server and model information --------------------------------------------------------

    def _client(self, timeout: httpx.Timeout) -> httpx.AsyncClient:
        cfg = self._config()
        if not cfg.llm_is_local and not cfg.allow_external_llm:
            raise LLMError(
                "external",
                tr("この接続先は、このパソコンやローカルネットワークの外にあります。番組の内容が外部へ送られるため、設定で許可するまで使えません。"),
            )
        headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
        # Proxy variables of the system must not route local traffic elsewhere.
        return httpx.AsyncClient(timeout=timeout, headers=headers, transport=self._transport, trust_env=not cfg.llm_is_local)

    async def models(self, *, fresh: bool = False) -> list[ModelInfo]:
        """What the server offers, including what is loaded when the server tells."""
        base = self._config().llm_base_url.rstrip("/")
        if not fresh and self._models_for == base and time.monotonic() - self._models_at < 5:
            return self._models
        root = re.sub(r"/v1$", "", base)
        async with self._client(httpx.Timeout(8, connect=3)) as client:
            try:
                listing = await client.get(f"{base}/models")
            except httpx.HTTPError as exc:
                raise _connection_error(exc, base) from exc
            if listing.status_code >= 400:
                raise _status_error(listing.status_code, listing.text, base)
            try:
                found = {str(m["id"]): ModelInfo(str(m["id"])) for m in listing.json().get("data") or [] if m.get("id")}
            except (ValueError, KeyError, AttributeError, TypeError) as exc:
                raise LLMError("server", tr("{0} は OpenAI 互換のサーバーではないようです。", base)) from exc
            for info in found.values():
                if re.search(r"embed|rerank|whisper|tts", info.id, re.IGNORECASE):
                    info.kind = "embedding"
            await self._add_details(client, root, found)
        self._models, self._models_for, self._models_at = list(found.values()), base, time.monotonic()
        return self._models

    async def _add_details(self, client: httpx.AsyncClient, root: str, found: dict[str, ModelInfo]) -> None:
        """Load state, context length and abilities from each server's own interface."""

        async def get(path: str) -> Any:
            try:
                answer = await client.get(root + path)
                return answer.json() if answer.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                return None

        native = await get("/api/v1/models")  # LM Studio 0.4 and later
        if isinstance(native, dict) and isinstance(native.get("models"), list):
            for m in native["models"]:
                info = found.setdefault(str(m.get("key")), ModelInfo(str(m.get("key"))))
                running = m.get("loaded_instances") or []
                able = m.get("capabilities") or {}
                info.name = m.get("display_name") or ""
                info.kind = "llm" if m.get("type") == "llm" else "embedding"
                info.loaded = bool(running)
                info.context = next((r.get("config", {}).get("context_length") for r in running), None)
                info.max_context, info.size_bytes = m.get("max_context_length"), m.get("size_bytes")
                info.vision, info.tools = able.get("vision"), able.get("trained_for_tool_use")
                for r in running:  # a loaded copy can be listed under its own name as well
                    if r.get("id") in found and r["id"] != info.id:
                        found[r["id"]] = ModelInfo(**{**asdict(info), "id": r["id"], "context": r.get("config", {}).get("context_length")})
            return
        older = await get("/api/v0/models")  # LM Studio 0.3
        if isinstance(older, dict) and isinstance(older.get("data"), list):
            for m in older["data"]:
                info = found.setdefault(str(m.get("id")), ModelInfo(str(m.get("id"))))
                info.kind = "llm" if m.get("type") in ("llm", "vlm") else "embedding"
                info.vision = m.get("type") == "vlm"
                info.loaded = m.get("state") == "loaded"
                info.context, info.max_context = m.get("loaded_context_length"), m.get("max_context_length")
            return
        props = await get("/props")  # llama.cpp: one model, already in memory
        if isinstance(props, dict) and isinstance(props.get("default_generation_settings"), dict):
            for info in found.values():
                info.loaded = True
                info.context = props["default_generation_settings"].get("n_ctx")
                info.vision = (props.get("modalities") or {}).get("vision")

    async def current_model(self) -> ModelInfo:
        """The model to use, or an LLMError that says what the user has to decide."""
        wanted = self._config().llm_model
        models = await self.models()
        usable = [m for m in models if m.kind == "llm"]
        if wanted:
            info = next((m for m in models if m.id == wanted), None)
            if info is None:
                if not models or all(m.loaded is None for m in models):
                    return ModelInfo(wanted)  # some servers accept names they do not list
                raise LLMError("choose", tr("選んだモデル「{0}」がサーバーにありません。設定で選び直してください。", wanted))
            if info.loaded is False and info.id not in self.may_load:
                size = tr("（{0:.1f} GB）", info.size_bytes / 1e9) if info.size_bytes else ""
                raise LLMError("not_loaded", tr("「{0}」{1}は、まだ読み込まれていません。", wanted, size))
            return info
        loaded = [m for m in usable if m.loaded]
        if len(loaded) == 1:
            return loaded[0]
        if len(usable) == 1 and usable[0].loaded is None:
            return usable[0]
        if not usable:
            raise LLMError("choose", tr("サーバーに使えるモデルがありません。LM Studio などでモデルを読み込んでください。"))
        # Never pick the first of the list: on LM Studio that would start loading it.
        if loaded:
            raise LLMError("choose", tr("複数のモデルが読み込まれています。使うモデルを設定で選んでください。"))
        if any(m.loaded is None for m in usable):
            raise LLMError("choose", tr("サーバーに複数のモデルがあります。使うモデルを設定で選んでください。"))
        raise LLMError("choose", tr("読み込まれているモデルがありません。LM Studio などで読み込むか、使うモデルを設定で選んでください。"))

    def context_of(self, model: ModelInfo) -> int:
        """The setting, but never more than the model was loaded with."""
        known = [n for n in (self._config().llm_context_tokens, model.context) if n]
        return min(known, default=DEFAULT_CONTEXT)

    def sees_pictures(self, model: ModelInfo) -> bool:
        choice = self._config().llm_vision
        return choice == "on" or (choice == "auto" and bool(model.vision))

    # -- chat ------------------------------------------------------------------------------

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        schema: dict[str, Any] | None = None,
        on_delta: Delta | None = None,
    ) -> Reply:
        """One streamed answer. Cancel the calling task to stop the server immediately."""
        cfg = self._config()
        model = await self.current_model()
        used = message_tokens(messages) + (estimate_tokens(tools) if tools else 0)
        room = self.context_of(model) - used
        if room < MIN_ANSWER_TOKENS:
            raise LLMError(
                "context",
                tr("コンテキスト長（{0:,} トークン）に入りきりません（必要量の目安 {1:,}）。コンテキスト長を増やすか、会話を新しくしてください。コンテキスト長は、モデルを読み込むときの値と、「設定」→「モデル」の値の、短い方になります。", self.context_of(model), used),
            )
        payload: dict[str, Any] = {
            "model": model.id,
            "messages": messages,
            "temperature": cfg.temperature,
            "max_tokens": min(MAX_ANSWER_TOKENS, room),
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        if (model.id, "stream_options") not in self._refused:
            payload["stream_options"] = {"include_usage": True}
        if schema and (model.id, "response_format") not in self._refused:
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}
        async with self.lock:
            left_out: set[tuple[str, str]] = set()
            while True:
                try:
                    reply = await self._stream(payload, on_delta)
                    self._refused |= left_out  # only now is it known that this was the reason
                    return reply
                except LLMError as exc:
                    # Neither is needed: tokens can be estimated, and the prompt asks for JSON as well.
                    extra = [name for name in ("stream_options", "response_format") if name in payload]
                    if exc.code != "bad_request" or not extra:
                        raise
                    name = next((n for n in extra if n in str(exc)), extra[0])
                left_out.add((model.id, name))
                payload.pop(name)

    async def _stream(self, payload: dict[str, Any], on_delta: Delta | None) -> Reply:
        cfg = self._config()
        base = cfg.llm_base_url.rstrip("/")
        reply = Reply(limit=payload["max_tokens"])
        calls: dict[int, ToolCall] = {}
        split = ThinkSplitter()
        counted, scale = 0, self._scale.get(payload["model"], 1.0)

        def emit(kind: str, piece: str) -> None:
            if not piece:
                return
            if kind == "thinking":
                reply.thinking += piece
            else:
                reply.text += piece
            if on_delta:
                on_delta(kind, piece, round(counted * scale))

        timeout = httpx.Timeout(cfg.llm_first_token_timeout, connect=5, write=60, pool=5)
        try:
            async with self._client(timeout) as client, client.stream("POST", f"{base}/chat/completions", json=payload) as answer:
                if answer.status_code >= 400:
                    body = (await answer.aread()).decode("utf-8", "replace")
                    raise _status_error(answer.status_code, body, base)
                async for chunk in _chunks(answer):
                    if chunk.get("error"):
                        raise _status_error(int(_code(chunk["error"]) or 500), json.dumps(chunk["error"], ensure_ascii=False), base)
                    reply.tokens = (chunk.get("usage") or {}).get("completion_tokens") or reply.tokens
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or choice.get("message") or {}
                        thought, said = delta.get("reasoning_content") or delta.get("reasoning") or "", delta.get("content") or ""
                        counted += _tokens_of(thought) + _tokens_of(said)
                        emit("thinking", thought)
                        for kind, piece in split.feed(said):
                            emit(kind, piece)
                        for i, part in enumerate(delta.get("tool_calls") or []):
                            _merge_call(calls, part, i)
                        reply.finish = choice.get("finish_reason") or reply.finish
        except httpx.HTTPError as exc:
            raise _connection_error(exc, base) from exc
        if reply.tokens and counted and not calls:  # calls are not counted here, but the server does
            self._scale[payload["model"]] = reply.tokens / counted
        for kind, piece in split.flush():
            emit(kind, piece)
        if split.late_close is not None:  # "</think>" without "<think>": the start was in the prompt template
            reply.thinking, reply.text = reply.thinking + split.late_close[0], split.late_close[1]
        reply.text = reply.text.strip()
        reply.tool_calls = [c for _, c in sorted(calls.items()) if c.name]
        taken: set[str] = set()
        for n, call in enumerate(reply.tool_calls):  # results are matched by id, so it has to be unique
            if not call.id or call.id in taken:
                call.id = f"call_{int(time.time() * 1000)}_{n}"
            taken.add(call.id)
        return reply

    async def ask_json(self, system: str, user: str | list[dict[str, Any]], schema: dict[str, Any], *, on_delta: Delta | None = None) -> Any:
        """Ask for JSON. Repairs what can be repaired and asks once more when it cannot."""
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        problem = ""
        for attempt in range(2):
            reply = await self.chat(messages, schema=schema, on_delta=on_delta)
            value = parse_json(reply.text)
            if value is not None:
                return value
            if reply.cut_off:
                problem = tr("答えの途中で出力の上限に達しました。{0}", reply.advice)
            else:
                problem = tr("モデルの答えを読み取れませんでした（JSON ではありません）。")
            if attempt == 0:
                messages = [*messages, {"role": "assistant", "content": reply.text[:500] or tr("（空）")}, {"role": "user", "content": tr("説明は書かず、指定した形式の JSON だけを、短く返してください。")}]
        raise LLMError("bad_answer", problem)


# -- reading answers ----------------------------------------------------------------------


async def _chunks(answer: httpx.Response) -> Any:
    if "json" in answer.headers.get("content-type", ""):
        yield json.loads(await answer.aread())
        return
    async for line in answer.aiter_lines():
        if not line.startswith("data:"):
            continue
        body = line[5:].strip()
        if body == "[DONE]":
            return
        try:
            value = json.loads(body)
        except ValueError:
            continue
        if isinstance(value, dict):
            yield value


def _merge_call(calls: dict[int, ToolCall], part: dict[str, Any], position: int) -> None:
    index = part.get("index")
    index = index if isinstance(index, int) else position
    function = part.get("function") or {}
    # Some servers send every call with index 0 but a new id.
    if index in calls and part.get("id") and calls[index].id and part["id"] != calls[index].id and function.get("name"):
        index = max(calls) + 1
    call = calls.setdefault(index, ToolCall("", "", ""))
    call.id = call.id or part.get("id") or ""
    if function.get("name") and not call.name:
        call.name = function["name"].strip()
    arguments = function.get("arguments")
    if isinstance(arguments, dict):
        call.arguments = json.dumps(arguments, ensure_ascii=False)
    elif arguments:
        call.arguments += arguments


class ThinkSplitter:
    """Separates <think>...</think> from the answer while it streams, across chunk borders."""

    def __init__(self) -> None:
        self._buffer = ""
        self._thinking = False
        self._seen_open = False
        self._all_text = ""
        self.late_close: tuple[str, str] | None = None

    def feed(self, piece: str) -> list[tuple[str, str]]:
        self._buffer += piece
        out: list[tuple[str, str]] = []
        while True:
            tag = "</think>" if self._thinking else "<think>"
            at = self._buffer.find(tag)
            if at < 0:
                break
            out.append(("thinking" if self._thinking else "text", self._buffer[:at]))
            self._buffer = self._buffer[at + len(tag) :]
            self._thinking = not self._thinking
            self._seen_open = True
        # Keep back what could be the beginning of a tag.
        keep = next((n for n in range(min(8, len(self._buffer)), 0, -1) if "</think>".startswith(self._buffer[-n:]) or "<think>".startswith(self._buffer[-n:])), 0)
        cut = len(self._buffer) - keep
        out.append(("thinking" if self._thinking else "text", self._buffer[:cut]))
        self._buffer = self._buffer[cut:]
        return self._note(out)

    def flush(self) -> list[tuple[str, str]]:
        rest, self._buffer = self._buffer, ""
        out = self._note([("thinking" if self._thinking else "text", rest)])
        if not self._seen_open and "</think>" in self._all_text:
            before, _, after = self._all_text.partition("</think>")
            self.late_close = (before, after)
        return out

    def _note(self, out: list[tuple[str, str]]) -> list[tuple[str, str]]:
        self._all_text += "".join(p for k, p in out if k == "text")
        return [(k, p) for k, p in out if p]


def parse_json(text: str) -> Any:
    """The first JSON value in an answer. Repairs answers that were cut off inside a list."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    text = re.sub(r"^```(?:json)?\s*|\s*```\s*$", "", text.strip())
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start < 0:
        return None
    text = text[start:]
    try:
        return json.JSONDecoder().raw_decode(text)[0]
    except ValueError:
        pass
    # Cut back to the last complete element and close what is still open.
    stack: list[str] = []
    in_string = escaped = False
    best: tuple[int, str] | None = None
    for i, c in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
            continue
        if c == '"':
            in_string = True
        elif c in "{[":
            stack.append("}" if c == "{" else "]")
        elif c in "}]":
            if not stack or stack.pop() != c:
                break
            if stack:
                best = (i + 1, "".join(reversed(stack)))
    if best is None:
        return None
    try:
        return json.loads(text[: best[0]] + best[1])
    except ValueError:
        return None


def text_tool_calls(text: str, known: set[str]) -> list[ToolCall]:
    """Tool calls that a model wrote into its answer instead of using the call interface.

    Damaged calls are not repaired like other answers: with a part missing they could do something
    else than the model meant. They are passed on as they are, so that reading their arguments
    fails and the model hears about it.
    """
    found: list[ToolCall] = []
    marked = True  # the model said that this is a call, so unknown names are passed on as well

    def add(name: Any, raw: str) -> None:
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", name.strip())[:64] if isinstance(name, str) else ""
        if name in known or marked:
            found.append(ToolCall(f"text_{int(time.time() * 1000)}_{len(found)}", name or "unknown", raw))

    def from_json(block: str) -> None:
        decoder = json.JSONDecoder()
        rest = block[min((i for i in (block.find("{"), block.find("[")) if i >= 0), default=len(block)) :]
        while rest.startswith(("{", "[")):
            try:
                value, end = decoder.raw_decode(rest)
            except ValueError:
                name = re.search(r'"name"\s*:\s*"([^"\\]+)"', rest)
                return add(name and name[1], rest)
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, dict):
                    inner = item.get("function") if isinstance(item.get("function"), dict) else item
                    given = inner.get("arguments", inner.get("parameters"))
                    add(inner.get("name"), given if isinstance(given, str) else json.dumps({} if given is None else given, ensure_ascii=False))
            rest = rest[end:].lstrip()

    def from_xml(name: str, body: str, closed: bool) -> None:
        arguments, one = {}, r"<parameter=([\w.-]+)>\n?(.*?)\n?</parameter>"
        for key, value in re.findall(one, body, re.DOTALL):
            try:
                arguments[key] = json.loads(value)
            except ValueError:
                arguments[key] = value
        whole = closed and not re.sub(one, "", body, flags=re.DOTALL).strip()
        add(name, json.dumps(arguments, ensure_ascii=False) if whole else body or "<")

    blocks = re.findall(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|(?=<tool_call>)|$)", text, re.DOTALL)
    blocks += re.findall(r"\[TOOL_CALLS\]\s*(\[.*)", text, re.DOTALL)
    if not blocks and "<function=" in text:
        blocks = [text]
    if not blocks:
        marked = False
        blocks = re.findall(r"```(?:json|tool_call|tool)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.DOTALL)
    for block in blocks:
        functions = re.findall(r"<function=([\w.-]+)>(.*?)(</function>|(?=<function=)|$)", block, re.DOTALL)
        for name, body, end in functions:  # Qwen's XML style
            from_xml(name, body, bool(end))
        if not functions:
            from_json(block)
    return found


# -- errors -------------------------------------------------------------------------------


def _code(error: Any) -> int | None:
    value = error.get("code") if isinstance(error, dict) else None
    return value if isinstance(value, int) and 400 <= value < 600 else None


def _connection_error(exc: Exception, base: str) -> LLMError:
    if isinstance(exc, httpx.ReadTimeout):
        return LLMError("timeout", tr("モデルの応答が時間内に始まりませんでした。モデルが大きすぎるか、サーバーが止まっている可能性があります。"))
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return LLMError("offline", tr("LLM サーバー（{0}）につながりません。LM Studio なら「Developer」でサーバーを開始してください。", base))
    return LLMError("offline", tr("LLM サーバーとの通信が途切れました（{0}）。", type(exc).__name__))


def _status_error(status: int, body: str, base: str) -> LLMError:
    detail = body.strip()
    try:
        value = json.loads(body)
        inner = value.get("error", value) if isinstance(value, dict) else value
        detail = str(inner.get("message") or inner) if isinstance(inner, dict) else str(inner)
    except ValueError:
        pass
    detail = detail[:300]
    lowered = detail.lower()
    if status in (401, 403):
        return LLMError("auth", tr("LLM サーバーが API トークンを求めています。設定の「API トークン」に貼り付けてください。"))
    if "context" in lowered and re.search(r"exceed|overflow|length|too (long|large)|greater|n_ctx|size", lowered):
        return LLMError("context", tr("モデルのコンテキスト長を超えました。コンテキスト長を増やして読み込み直すか、会話を新しくしてください。（{0}）", detail))
    if status == 404:
        return LLMError("not_found", tr("{0} に、チャットの機能かモデルが見つかりません。接続先とモデルを確認してください。（{1}）", base, detail))
    if status in (400, 422):
        return LLMError("bad_request", tr("LLM サーバーが要求を受け付けませんでした: {0}", detail))
    return LLMError("server", tr("LLM サーバーでエラーが起きました（{0}）: {1}", status, detail))
