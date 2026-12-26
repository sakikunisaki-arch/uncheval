"""The whole application over HTTP, with the fake MCP server as a child process."""

import json
import os
import re
import sys
import time
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from resolve_ai_studio.app import STATIC, create_app
from resolve_ai_studio.config import config_file
from resolve_ai_studio.security import COOKIE, HEADER

from .helpers import HomeCase

TOKEN = "test-token"
BASE = "http://127.0.0.1:80"


class AppTest(HomeCase):
    def setUp(self) -> None:
        super().setUp()
        config_file().parent.mkdir(parents=True, exist_ok=True)
        command = {"mcp_command": sys.executable, "mcp_args": ["-m", "tests.fakes.mcp_server"], "official_mcp_command": sys.executable, "official_mcp_args": ["-m", "tests.fakes.mcp_server"]}
        self.saved = {**command, "llm_base_url": "http://127.0.0.1:9/v1", "llm_api_key": "very-secret", "system_prompt": "私の指示"}
        config_file().write_text(json.dumps(self.saved), encoding="utf-8")
        os.environ["PYTHONPATH"] = os.getcwd()
        self.client = TestClient(create_app(TOKEN), base_url=BASE, headers={HEADER: "1"}, follow_redirects=False)
        self.client.__enter__()
        self.client.cookies.set(COOKIE, TOKEN)

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        super().tearDown()

    def wait(self, check, seconds=15):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            value = check()
            if value:
                return value
            time.sleep(0.05)
        self.fail("timed out")

    def connected(self):
        self.wait(lambda: self.client.get("/api/state").json()["resolve"]["state"])

    def test_the_way_through_a_job(self):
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
        self.assertIn("TITLE", self.client.post(f"/api/jobs/{job}/export", json={"kind": "edl"}).json()["content"])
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
        self.wait(lambda: self.client.get("/api/state").json()["connections"]["official"]["state"] == "ready")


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
