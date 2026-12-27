"""The whole application over HTTP, with the fake MCP server as a child process."""

import json
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
from starlette.testclient import TestClient

from uncheval.app import STATIC, create_app
from uncheval.config import Program, config_file
from uncheval.llm import LLMClient
from uncheval.security import COOKIE, HEADER

from .fakes.hearing import FakeHearing
from .fakes.llm_server import FakeLLM
from .helpers import HomeCase

TOKEN = "test-token"
BASE = "http://127.0.0.1:80"


FAKE = ["-m", "tests.fakes.mcp_server"]
#: What comes with DaVinci Resolve. With the same words for the other server, one process is both.
OFFICIAL = {"official_mcp_command": sys.executable, "official_mcp_args": FAKE}


class AppCase(HomeCase):
    client = None

    def open(self, **settings) -> None:
        """Starts the app with these settings in its file."""
        config_file().parent.mkdir(parents=True, exist_ok=True)
        config_file().write_text(json.dumps({"llm_base_url": "http://127.0.0.1:9/v1", **settings}), encoding="utf-8")
        self.client = TestClient(create_app(TOKEN), base_url=BASE, headers={HEADER: "1"}, follow_redirects=False)
        with mock.patch("uncheval.app.Hearing", FakeHearing):
            self.client.__enter__()
        self.client.cookies.set(COOKIE, TOKEN)

    def close(self) -> None:
        if self.client:
            self.client.__exit__(None, None, None)
        self.client = None

    def tearDown(self) -> None:
        self.close()
        super().tearDown()

    def wait(self, check, seconds=15):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            value = check()
            if value:
                return value
            time.sleep(0.05)
        self.fail("timed out")

    def state(self):
        return self.client.get("/api/state").json()

    def connected(self):
        self.wait(lambda: self.state()["resolve"]["state"])

    def work(self):
        """A digest from the material to the new timeline. Returns its id."""
        self.connected()
        clips = self.client.get("/api/clips", params={"q": "PGM"}).json()["clips"]
        self.assertEqual(clips[0]["format"]["label"], "1920×1080 59.94i DF")
        made = self.client.post("/api/jobs", json={"kind": "digest", "clips": [clips[0]["id"]], "params": {"seconds": 12}, "by_hand": True}).json()
        job = made["ids"][0]
        view = self.wait(lambda: (v := self.client.get(f"/api/jobs/{job}").json())["state"] == "ready" and v)
        for line in [x["n"] for x in view["lines"] if x["kind"] == "speech"][:3]:
            self.assertEqual(self.client.post(f"/api/jobs/{job}/cuts", json={"line_from": line}).status_code, 200)
        frames = self.client.get(f"/api/jobs/{job}/frames", params={"at": "100,900,x", "size": 160}).json()["frames"]
        self.assertEqual(sorted(frames), ["100", "900"])
        self.assertEqual(len(self.client.post(f"/api/jobs/{job}/undo", json={}).json()["plan"]["cuts"]), 2)
        self.assertEqual(len(self.client.post(f"/api/jobs/{job}/undo", json={"back": False}).json()["plan"]["cuts"]), 3)
        shown = self.client.post(f"/api/jobs/{job}/preview", json={}).json()
        done = self.client.post(f"/api/jobs/{job}/build", json={"ticket": shown["ticket"]}).json()
        self.assertTrue(done["build"]["ok"])
        self.assertEqual(len(self.client.get("/api/timelines").json()["timelines"]), 2)
        self.assertIn("素材IN", self.client.post(f"/api/jobs/{job}/export").json()["content"])
        return job


class AppTest(AppCase):
    def setUp(self) -> None:
        super().setUp()
        self.open(**OFFICIAL, mcp_command=sys.executable, mcp_args=FAKE, llm_api_key="very-secret", system_prompt="私の指示")

    def test_the_way_through_a_job(self):
        job = self.work()
        self.assertEqual(self.client.delete(f"/api/jobs/{job}").status_code, 200)

    def test_only_the_window_gets_in(self):
        inside = {HEADER: "1"}
        outside = [
            ("GET", "/api/state", {}, None, 401),
            ("GET", "/?t=wrong", {}, None, 401),
            ("GET", "/api/state", {"origin": "https://evil.example"}, TOKEN, 403),
            ("GET", "/api/state", {"sec-fetch-site": "cross-site"}, TOKEN, 403),
            ("GET", "/api/state", {"host": "evil.example"}, TOKEN, 403),
            ("GET", "/api/state", {"host": "127.0.0.1:9999"}, TOKEN, 403),
            ("PATCH", "/api/config", {"x-other": "1"}, TOKEN, 403),
        ]
        for method, path, headers, cookie, expected in outside:
            client = TestClient(self.client.app, base_url=BASE, follow_redirects=False)
            if cookie:
                client.cookies.set(COOKIE, cookie)
            self.assertEqual(client.request(method, path, headers=headers, json={} if method != "GET" else None).status_code, expected, (path, headers))
        client = TestClient(self.client.app, base_url=BASE, headers=inside, follow_redirects=False)
        first = client.get(f"/?t={TOKEN}")
        self.assertEqual((first.status_code, first.headers["location"]), (303, "/"))
        self.assertIn("HttpOnly", first.headers["set-cookie"])
        self.assertEqual(client.get("/").status_code, 200)

    def test_settings(self):
        before = config_file().read_bytes()
        state = self.client.get("/api/state").text
        self.assertNotIn("very-secret", state)
        self.assertEqual(config_file().read_bytes(), before, "starting must not rewrite the settings")
        self.assertEqual(self.client.patch("/api/config", json={"changes": {"max_steps": 0}}).status_code, 409)
        answer = self.client.patch("/api/config", json={"changes": {"max_steps": 60}})
        self.assertNotIn("very-secret", answer.text)
        saved = json.loads(config_file().read_text(encoding="utf-8"))
        self.assertEqual((saved["max_steps"], saved["llm_api_key"], saved["system_prompt"]), (60, "very-secret", "私の指示"))

    def test_own_prompts(self):
        built_in = self.client.get("/api/prompts").json()
        self.assertEqual(set(built_in), {"digest", "sort", "chat"})
        self.assertTrue(all(row["title"] and len(row["text"]) > 100 for rows in built_in.values() for row in rows))
        shown = self.client.patch("/api/config", json={"changes": {"digest_prompt": "余韻を残す", "sorting_prompt": "笑い声は残す"}}).json()["config"]
        self.assertEqual((shown["digest_prompt"], shown["sorting_prompt"], shown["system_prompt"]), ("余韻を残す", "笑い声は残す", "私の指示"))
        self.assertEqual(self.client.patch("/api/config", json={"changes": {"digest_prompt": "あ" * 2001}}).status_code, 409)
        self.assertEqual(json.loads(config_file().read_text(encoding="utf-8"))["digest_prompt"], "余韻を残す")

    def test_problems_are_answered_in_words(self):
        self.connected()
        self.assertEqual(self.client.get("/api/llm").json()["error"]["code"], "offline")
        for method, path, body, status in (
            ("GET", "/api/jobs/20260101-000000-aaaaaa", None, 409),
            ("POST", "/api/jobs", {"kind": "digest", "clips": ["missing"]}, 409),
            ("POST", "/api/jobs", {"kind": "other"}, 422),
            ("POST", "/api/chat/send", {"text": "  "}, 409),
            ("POST", "/api/chat/approve", {"entry": "x", "approved": True}, 409),
        ):
            answer = self.client.request(method, path, json=body)
            self.assertEqual(answer.status_code, status, path)
            self.assertRegex(answer.json()["error"], "[ぁ-ん]", path)

    def test_switching_projects_formats_and_tools(self):
        self.connected()
        names = {t["name"] for t in self.client.get("/api/tools").json()["tools"]}
        self.assertIn("studio_build_timeline", names)
        self.assertNotIn("run_script_unsafe", names)
        self.client.patch("/api/config", json={"changes": {"mcp_env": {"A": "1"}}})  # reconnects
        self.wait(lambda: self.state()["connections"]["official"]["state"] == "ready")


class ServersTest(AppCase):
    """One of the two servers, or both, are missing, or do something else than expected."""

    def talk(self, *replies):
        """The model says this, one after the other."""
        chat = self.client.app.state.studio.agent
        chat.llm = LLMClient(chat._config, httpx.ASGITransport(app=FakeLLM(list(replies)).app))

    def say(self, answer=True):
        """One request in the chat. Every question gets the same answer. Returns what was added."""
        known = len(self.state()["chat"]["entries"])
        self.assertEqual(self.client.post("/api/chat/send", json={"text": "お願いします"}).status_code, 200)

        def finished():
            chat = self.state()["chat"]
            for entry in chat["entries"]:
                if entry.get("state") == "waiting":
                    self.client.post("/api/chat/approve", json={"entry": entry["id"], "approved": answer})
            return not chat["running"] and chat["entries"][known:]

        return self.wait(finished, 30)

    def neighbour(self, **env):
        """The chat's tool server as a process of its own. The one that comes with Resolve does not see what it changes."""
        return {"mcp_command": sys.executable, "mcp_args": [*FAKE, "tools"], "mcp_env": env}

    def tool(self, name):
        return next(row for row in self.client.get("/api/tools").json()["tools"] if row["name"] == name)

    def test_without_the_neighbour(self):
        self.open(**OFFICIAL)
        self.work()
        connections = self.state()["connections"]
        self.assertEqual((connections["official"]["state"], connections["primary"]["state"]), ("ready", "absent"))
        self.assertIn("sibling MCP server（UnCheval-DaVinci-MCP-Server）がありません", connections["primary"]["error"])
        for name, usable in (("studio_build_timeline", True), ("edit_move_clip", False), ("edit_delete_clips", False)):
            row = self.tool(name)
            self.assertEqual((row["on"], row["usable"], "UnCheval-DaVinci-MCP-Server）がありません" in row["reason"]), (usable, usable, not usable), name)
        self.talk({"text": "", "calls": [("edit_delete_clips", {"item_ids": ["x"]})]}, "できません。")
        notice, _, card, last = [e for e in self.say() if e["type"] != "user"]
        self.assertEqual((notice["code"], card["state"], last["text"]), ("limits", "failed", "できません。"))
        self.assertIn("UnCheval-DaVinci-MCP-Server）がありません", card["summary"])

        self.client.patch("/api/config", json={"changes": {"max_steps": 60}})
        saved = json.loads(config_file().read_text(encoding="utf-8"))
        self.assertEqual((saved["mcp_command"], saved["mcp_args"], saved["mcp_env"]), ("", [], {}), "where things are on this computer is not written down")
        with mock.patch("uncheval.config.find_neighbour", return_value=Program(sys.executable, [*FAKE, "tools"])):  # somebody puts it there
            self.client.post("/api/refresh?retry=true")
            self.wait(lambda: self.state()["connections"]["primary"]["state"] == "ready")
            self.assertTrue(self.tool("edit_move_clip")["usable"], "without starting the app again")

    def test_without_any_server(self):
        self.open(**OFFICIAL)
        job = self.work()
        self.close()

        self.open()
        connections = self.wait(lambda: (c := self.state()["connections"])["official"]["state"] == "absent" and c)
        self.assertEqual(connections["primary"]["state"], "absent")
        self.assertIn("21.1", connections["official"]["error"])
        for method, path, body in (("GET", "/api/clips", None), ("GET", "/api/timelines", None), ("POST", f"/api/jobs/{job}/preview", {})):
            answer = self.client.request(method, path, json=body)
            self.assertEqual((answer.status_code, "見つかりません" in answer.json()["error"]), (409, True), path)
        for path in ("/", "/static/app.js", "/api/llm", "/api/tools"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

        view = self.client.get(f"/api/jobs/{job}").json()  # what was made before can be read, changed and taken elsewhere
        cuts = view["plan"]["cuts"]
        self.assertEqual((view["state"], len(cuts)), ("ready", 3))
        fewer = self.client.put(f"/api/jobs/{job}/plan", json={"cuts": [{"id": c["id"]} for c in cuts[1:]]}).json()
        self.assertEqual(len(fewer["plan"]["cuts"]), 2)
        self.assertEqual(len(self.client.post(f"/api/jobs/{job}/undo", json={}).json()["plan"]["cuts"]), 3)
        self.assertIn("素材IN", self.client.post(f"/api/jobs/{job}/export").json()["content"])
        self.assertEqual(self.client.patch("/api/config", json={"changes": {"max_steps": 60}}).status_code, 200)

        self.talk("こんにちは。")
        notice, last = [e for e in self.say() if e["type"] != "user"]
        self.assertEqual((notice["code"], last["text"]), ("no_tools", "こんにちは。"))

    def test_a_server_that_dies_during_an_edit(self):
        """It does what it was told, and its process ends before it says so."""
        diary = Path(self.home, "diary.txt")
        self.open(**OFFICIAL, **self.neighbour(FAKE_DIE="edit_delete_clips", FAKE_DIARY=str(diary)), approval_mode="auto", tool_profile="full")
        self.connected()
        self.wait(lambda: self.state()["connections"]["primary"]["state"] == "ready")
        shot = self.client.get("/api/timelines/current").json()["items"]["video1"]["rows"][1]["id"]
        delete = {"text": "", "calls": [("edit_delete_clips", {"item_ids": [shot]})]}
        marker = {"text": "", "calls": [("edit_markers", {"action": "add", "frame": 10})]}
        self.talk(delete, delete, marker, "確かめてください。", marker, "はい。")
        cards = [e for e in self.say() if e["type"] == "tool"]
        self.assertEqual([c["state"] for c in cards], ["uncertain", "skipped", "skipped"])
        for words in ("実行済みの可能性があります", "接続が切れました", "送り直していません"):
            self.assertIn(words, cards[0]["summary"])
        self.assertEqual(diary.read_text().split(), ["edit_delete_clips"], "sent once")

        [card] = [e for e in self.say(answer=False) if e["type"] == "tool"]
        self.assertEqual((card["state"], "実行済みの可能性があります" in card["warnings"][0]), ("denied", True), "asked for, although the settings say otherwise")
        self.assertEqual(self.state()["connections"]["primary"]["state"], "ready", "connected again")
        self.assertEqual(diary.read_text().split(), ["edit_delete_clips"])

    def test_a_server_that_takes_other_arguments(self):
        self.open(**OFFICIAL, **self.neighbour(FAKE_OTHER="edit_move_clip,timeline_get_overview"))
        primary = self.wait(lambda: (c := self.state()["connections"]["primary"])["state"] == "ready" and c)
        self.assertEqual(primary["unfit"], 1)
        self.connected()
        move, trim, reading = self.tool("edit_move_clip"), self.tool("edit_trim_clip"), self.tool("timeline_get_overview")
        self.assertEqual(([t["usable"] for t in (move, trim, reading)], "replace" in move["reason"]), ([False, True, True], True))


class PageTest(unittest.TestCase):
    """The interface must work offline and under the content security policy."""

    def test_nothing_comes_from_elsewhere(self):
        for path in Path(STATIC).rglob("*"):
            if path.suffix in (".html", ".css", ".js"):
                text = path.read_text(encoding="utf-8")
                found = [u for u in re.findall(r"https?://[^\s\"'`)]+", text) if not u.startswith(("http://www.w3.org/", "http://localhost", "http://127.0.0.1"))]
                self.assertEqual(found, [], path.name)

    def test_no_inline_code_or_styles(self):
        html = (Path(STATIC) / "index.html").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"\sstyle=|\son\w+=|<style|<script(?![^>]*\bsrc=)", html), [])


if __name__ == "__main__":
    unittest.main()
