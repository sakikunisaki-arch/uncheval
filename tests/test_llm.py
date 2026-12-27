import asyncio
import json
import socket
import unittest
from unittest import mock

import anyio
import httpx
import uvicorn

from uncheval.config import AppConfig
from uncheval.llm import DEFAULT_CONTEXT, MAX_ANSWER_TOKENS, LLMClient, LLMError, ThinkSplitter, _merge_call, parse_json, text_tool_calls

from .fakes.llm_server import FakeLLM

ASK = [{"role": "user", "content": "こんにちは"}]
SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}}


class LLMCase(unittest.IsolatedAsyncioTestCase):
    def client(self, fake: FakeLLM, **config) -> LLMClient:
        cfg = AppConfig(**{"llm_base_url": "http://localhost:1234/v1", **config})
        return LLMClient(lambda: cfg, httpx.ASGITransport(app=fake.app))

    async def assertFails(self, code, awaitable, text=""):
        with self.assertRaises(LLMError) as caught:
            await awaitable
        self.assertEqual(caught.exception.code, code, caught.exception)
        self.assertIn(text, str(caught.exception))


class ModelChoiceTest(LLMCase):
    async def test_the_loaded_model_is_used_never_the_first_of_the_list(self):
        model = await self.client(FakeLLM()).current_model()
        self.assertEqual((model.id, model.context, model.vision), ("local-editor-12b", 32768, True))

    async def test_nothing_is_loaded_without_asking(self):
        fake = FakeLLM(loaded=False)
        await self.assertFails("choose", self.client(fake).chat(ASK))
        client = self.client(fake, llm_model="huge-model-235b")
        await self.assertFails("not_loaded", client.chat(ASK), "142.0 GB")
        self.assertEqual(fake.requests, [])
        client.may_load.add("huge-model-235b")
        await client.chat(ASK)
        self.assertEqual(fake.requests[0]["model"], "huge-model-235b")

    async def test_a_chosen_model_that_is_gone(self):
        await self.assertFails("choose", self.client(FakeLLM(), llm_model="deleted").chat(ASK), "deleted")

    async def test_servers_that_only_list_names(self):
        self.assertEqual((await self.client(FakeLLM(native=False, others=False)).current_model()).id, "local-editor-12b")
        await self.assertFails("choose", self.client(FakeLLM(native=False)).current_model())
        self.assertEqual((await self.client(FakeLLM(native=False), llm_model="unlisted").current_model()).id, "unlisted")

    async def test_the_context_length_of_the_loaded_model_counts(self):
        fake = FakeLLM(context=4096)
        client = self.client(fake)
        await self.assertFails("context", client.chat([{"role": "user", "content": "長" * 5000}]), "4,096")
        self.assertEqual(fake.requests, [])
        await client.chat(ASK)
        self.assertLess(fake.requests[0]["max_tokens"], 4096)


    async def test_the_setting_counts_unless_the_model_was_loaded_with_less(self):
        self.assertEqual(AppConfig().llm_context_tokens, 16384)
        for setting, loaded, native, expected in ((16384, 32768, True, 16384), (16384, 4096, True, 4096), (0, 32768, True, 32768), (16384, 0, False, 16384), (0, 0, False, DEFAULT_CONTEXT)):
            client = self.client(FakeLLM(context=loaded, native=native, others=False), llm_context_tokens=setting)
            self.assertEqual(client.context_of(await client.current_model()), expected, (setting, loaded, native))


class ErrorsTest(LLMCase):
    async def test_token(self):
        await self.assertFails("auth", self.client(FakeLLM(token="abc")).chat(ASK), "API トークン")
        self.assertTrue((await self.client(FakeLLM(["やあ"], token="abc"), llm_api_key="abc").chat(ASK)).text)

    async def test_addresses_outside_need_permission(self):
        fake = FakeLLM()
        await self.assertFails("external", self.client(fake, llm_base_url="https://api.example.com/v1").chat(ASK), "外部")
        self.assertEqual(fake.requests, [])

    async def test_errors_of_the_server(self):
        cases = [
            (400, {"error": {"message": "The number of tokens to keep from the initial prompt is greater than the context length"}}, "context"),
            (400, {"error": {"message": "request (9000 tokens) exceeds the available context size", "type": "exceed_context_size_error"}}, "context"),
            (400, {"error": "Invalid 'temperature'"}, "bad_request"),
            (404, {"error": {"message": "model not found"}}, "not_found"),
            (500, "oops", "server"),
        ]
        for status, body, code in cases:
            await self.assertFails(code, self.client(FakeLLM([{"status": status, "body": body}] * 2)).chat(ASK))

    async def test_nobody_listens(self):
        cfg = AppConfig(llm_base_url="http://127.0.0.1:9/v1")
        await self.assertFails("offline", LLMClient(lambda: cfg).chat(ASK), "つながりません")


class AnswerTest(LLMCase):
    async def test_thinking_text_and_calls(self):
        reply = {"thinking": "考えます。", "text": "確認します。", "calls": [("a", {"x": 1}), ("b", {"y": "い"})]}
        seen = []
        got = await self.client(FakeLLM([reply])).chat(ASK, on_delta=lambda kind, *_: seen.append(kind))
        self.assertEqual((got.thinking, got.text, got.finish), ("考えます。", "確認します。", "tool_calls"))
        self.assertEqual([(c.name, json.loads(c.arguments)) for c in got.tool_calls], [("a", {"x": 1}), ("b", {"y": "い"})])
        self.assertEqual(set(seen), {"thinking", "text"})

    async def test_cut_off_answers_say_what_helps(self):
        short = await self.client(FakeLLM([{"text": "途中", "finish": "length"}], context=8192)).chat(ASK)
        roomy = await self.client(FakeLLM([{"text": "途中", "finish": "length"}], context=100_000), llm_context_tokens=100_000).chat(ASK)
        self.assertTrue(short.cut_off and roomy.cut_off)
        self.assertIn("コンテキスト長", short.advice)
        self.assertNotIn("コンテキスト長", roomy.advice)
        self.assertEqual(roomy.limit, MAX_ANSWER_TOKENS)

    async def test_json_is_repaired_or_asked_for_again(self):
        client = self.client(FakeLLM(["申し訳ありません", '```json\n{"x": 2}\n```']))
        self.assertEqual(await client.ask_json("s", "u", SCHEMA), {"x": 2})
        await self.assertFails("bad_answer", self.client(FakeLLM(["だめ", "だめ"])).ask_json("s", "u", SCHEMA))

    async def test_servers_that_do_not_know_schemas(self):
        fake = FakeLLM([{"status": 400, "body": {"error": "response_format is not supported"}}, '{"x": 3}', '{"x": 4}'])
        client = self.client(fake)
        self.assertEqual([await client.ask_json("s", "u", SCHEMA) for _ in range(2)], [{"x": 3}, {"x": 4}])
        self.assertEqual(["response_format" in r for r in fake.requests], [True, False, False])

    async def test_tokens_are_counted_and_the_count_of_the_server_corrects_it(self):
        """The stand-in sends 6 characters at a time: 10 pieces, which its count makes 25 tokens."""
        client = self.client(FakeLLM([{"thinking": "考" * 30, "text": "答" * 30, "tokens": 25}] * 2))
        first, second = [], []
        got = await client.chat(ASK, on_delta=lambda kind, piece, tokens: first.append(tokens))
        await client.chat(ASK, on_delta=lambda kind, piece, tokens: second.append(tokens))
        self.assertEqual((got.tokens, first[0], first[-1], second[-1]), (25, 1, 10, 25))
        self.assertEqual(second, sorted(second))

    async def test_an_answer_in_one_piece_is_more_than_one_token(self):
        def whole(request):
            if request.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json={"choices": [{"message": {"content": "あ" * 100}, "finish_reason": "stop"}]})
            return httpx.Response(200, json={"data": [{"id": "one"}]} if request.url.path == "/v1/models" else {})

        seen = []
        await LLMClient(lambda: AppConfig(llm_base_url="http://localhost:1234/v1", llm_model="one"), httpx.MockTransport(whole)).chat(ASK, on_delta=lambda *a: seen.append(a[2]))
        self.assertGreater(seen[-1], 50)

    async def test_servers_that_do_not_count_tokens(self):
        for error in ("Unknown field: stream_options", "Bad Request"):
            fake = FakeLLM([{"status": 400, "body": {"error": error}}, '{"x": 3}', '{"x": 4}'])
            client = self.client(fake)
            self.assertEqual([await client.ask_json("s", "u", SCHEMA) for _ in range(2)], [{"x": 3}, {"x": 4}])
            self.assertEqual([("stream_options" in r, "response_format" in r) for r in fake.requests], [(True, True), (False, True), (False, True)])

    async def test_a_server_that_refuses_everything_is_not_asked_for_ever(self):
        fake = FakeLLM([{"status": 400, "body": {"error": "Bad Request"}}] * 9)
        client = self.client(fake)
        await self.assertFails("bad_request", client.chat(ASK, schema=SCHEMA))
        self.assertEqual((len(fake.requests), client._refused), (3, set()))

    async def test_stopping_reaches_the_server_at_once(self):
        fake = FakeLLM([{"text": "あ" * 6000}], delay=0.02)
        server = uvicorn.Server(uvicorn.Config(fake.app, host="127.0.0.1", port=0, log_level="error"))
        listener = self.enterContext(socket.socket())
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError:
            # No listening port in a sandbox. Keep real HTTP streaming and disconnect handling on both ends.
            server.config.load()

            def protocol():
                return server.config.http_protocol_class(config=server.config, server_state=server.server_state, app_state={})

            async def connect(**kwargs):
                client, peer = socket.socketpair()
                await asyncio.get_running_loop().connect_accepted_socket(protocol, peer)
                return await anyio.abc.SocketStream.from_socket(client)

            self.enterContext(mock.patch.object(anyio, "connect_tcp", connect))
            port = 1234
        else:
            port = listener.getsockname()[1]
            running = asyncio.create_task(server.serve(sockets=[listener]))

            async def stop():
                server.should_exit = True
                await running

            self.addAsyncCleanup(stop)
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.02)
        cfg = AppConfig(llm_base_url=f"http://127.0.0.1:{port}/v1")
        got = asyncio.Event()
        task = asyncio.create_task(LLMClient(lambda: cfg).chat(ASK, on_delta=lambda *_: got.set()))
        await asyncio.wait_for(got.wait(), 5)
        started = asyncio.get_running_loop().time()
        task.cancel()
        await asyncio.wait({task})
        while not fake.aborted and asyncio.get_running_loop().time() - started < 3:
            await asyncio.sleep(0.01)
        self.assertEqual((task.cancelled(), fake.aborted), (True, 1))
        self.assertLess(asyncio.get_running_loop().time() - started, 1)


class ParsingTest(unittest.TestCase):
    def test_think_tags_across_chunks(self):
        for size in range(1, 12):
            text, split = "<think>計画\n1</think>答え <b> です", ThinkSplitter()
            out = [x for i in range(0, len(text), size) for x in split.feed(text[i : i + size])] + split.flush()
            self.assertEqual("".join(p for k, p in out if k == "thinking"), "計画\n1", size)
            self.assertEqual("".join(p for k, p in out if k == "text"), "答え <b> です", size)

    def test_a_closing_tag_without_the_opening_one(self):
        split = ThinkSplitter()
        split.feed("計画</think>答え")
        split.flush()
        self.assertEqual(split.late_close, ("計画", "答え"))

    def test_json(self):
        self.assertEqual(parse_json('はい。\n```json\n{"a": [1, 2]}\n``` 以上'), {"a": [1, 2]})
        self.assertEqual(parse_json('{"picks": [{"from": 1, "to": 2}, {"from": 3, "to'), {"picks": [{"from": 1, "to": 2}]})
        self.assertEqual(parse_json('{"a": "括弧 } と \\" 引用符"}'), {"a": '括弧 } と " 引用符'})
        for nothing in ("", "ありません", '{"a": "途中', None):
            self.assertIsNone(parse_json(nothing), nothing)

    def test_calls_written_as_text(self):
        known = {"edit_delete_clips", "studio_look"}
        cases = [
            '<tool_call>\n{"name": "edit_delete_clips", "arguments": {"item_ids": ["a"]}}\n</tool_call>',
            '<tool_call>\n<function=edit_delete_clips>\n<parameter=item_ids>\n["a"]\n</parameter>\n</function>\n</tool_call>',
            '[TOOL_CALLS][{"name": "edit_delete_clips", "arguments": {"item_ids": ["a"]}}]',
            '```json\n{"name": "edit_delete_clips", "arguments": {"item_ids": ["a"]}}\n```',
            '{"type": "x"}<function=edit_delete_clips><parameter=item_ids>["a"]</parameter></function>',
        ]
        for text in cases:
            calls = text_tool_calls(text, known)
            self.assertEqual([(c.name, json.loads(c.arguments)) for c in calls], [("edit_delete_clips", {"item_ids": ["a"]})], text)
        for text in ('普通の答え {"name": "edit_delete_clips"}', "```json\n{\"a\": 1}\n```", '```json\n{"name": "rm", "arguments": {}}\n```'):
            self.assertEqual(text_tool_calls(text, known), [], text)
        self.assertEqual([c.name for c in text_tool_calls('<tool_call>{"name": "rm -r", "arguments": {}}</tool_call>', known)], ["rm_-r"], "passed on, so that the model hears that it does not exist")

    def test_damaged_calls_are_never_repaired(self):
        known = {"edit_add_clips"}
        for text in (
            '<tool_call>{"name": "edit_add_clips", "arguments": {"clips": ["x"], "position_sec": 12',
            '<tool_call>{"name": "edit_add_clips", "arguments": {"clips": ["x"], "position_sec": 1"2"}}</tool_call>',
            '[TOOL_CALLS][{"name": "edit_add_clips", "arguments": {"clips": ["x"]}, ',
            "<tool_call><function=edit_add_clips><parameter=clips>[\"x\"]</parameter><parameter=position_sec>12",
            "<function=edit_add_clips><parameter=clips>[\"x\"]</parameter>",
            '```json\n{"name": "edit_add_clips", "arguments": {"clips": ["x"]}, }\n```',
        ):
            calls = text_tool_calls(text, known)
            self.assertEqual([c.name for c in calls], ["edit_add_clips"], text)
            with self.assertRaises(ValueError, msg=text):
                json.loads(calls[0].arguments)

    def test_two_calls_in_one_block(self):
        text = '<tool_call>{"name": "a", "arguments": {}}\n{"name": "b", "arguments": {"x": 1}}</tool_call>'
        self.assertEqual([(c.name, c.arguments) for c in text_tool_calls(text, {"a", "b"})], [("a", "{}"), ("b", '{"x": 1}')])

    def test_servers_that_number_every_call_zero(self):
        calls = {}
        for part in ({"index": 0, "id": "a", "function": {"name": "x", "arguments": "{}"}}, {"index": 0, "id": "b", "function": {"name": "y", "arguments": "{}"}}):
            _merge_call(calls, part, 0)
        self.assertEqual([c.name for c in calls.values()], ["x", "y"])


if __name__ == "__main__":
    unittest.main()
