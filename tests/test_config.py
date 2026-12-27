import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from uncheval.config import NEIGHBOUR, AppConfig, config_file, data_dir, is_private_host, load_config, normalize_base_url, patched, save_config
from uncheval.i18n import set_language

from .helpers import HomeCase


class ConfigTest(HomeCase):
    def write(self, data) -> bytes:
        config_file().parent.mkdir(parents=True, exist_ok=True)
        config_file().write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return config_file().read_bytes()

    def test_one_bad_value_does_not_reset_the_others(self):
        before = self.write({"llm_api_key": "secret-token", "system_prompt": "私の指示", "max_steps": 9999, "temperature": "hot"})
        loaded = load_config()
        self.assertEqual((loaded.config.llm_api_key, loaded.config.system_prompt), ("secret-token", "私の指示"))
        self.assertEqual(loaded.config.max_steps, 40)
        self.assertEqual(len(loaded.problems), 2)
        self.assertEqual(config_file().read_bytes(), before, "reading must not write")

    def test_saving_after_a_bad_value_keeps_a_copy(self):
        self.write({"system_prompt": "私の指示", "max_steps": 9999})
        save_config(load_config().config)
        copies = [p for p in Path(self.home).iterdir() if ".backup-" in p.name]
        self.assertEqual(json.loads(copies[0].read_text(encoding="utf-8"))["max_steps"], 9999)

    def test_unreadable_file_is_kept(self):
        self.write('{"llm_api_key": "abc"')
        self.assertTrue(load_config().problems)
        self.assertTrue(any(".broken-" in p.name for p in Path(self.home).iterdir()))

    def test_only_its_own_folder_is_used(self):
        """Other folders in the home folder, also those of the app that this one comes from, are neither read nor changed."""
        others = [Path(self.home, name, "config.json") for name in (".another_editor", ".uncheval_old", "uncheval")]
        for path in others:
            path.parent.mkdir()
            path.write_text('{"max_steps": 7, "system_prompt": "ほかのアプリの指示"}', encoding="utf-8")
        before = [path.read_bytes() for path in others]
        with mock.patch.dict(os.environ), mock.patch.object(Path, "home", return_value=Path(self.home)):
            del os.environ["UNCHEVAL_HOME"]
            self.assertEqual(data_dir(), Path(self.home, ".uncheval"))
            loaded = load_config()
            self.assertEqual((loaded.config, loaded.problems), (AppConfig(), []))
            save_config(loaded.config)
        self.assertEqual([path.read_bytes() for path in others], before)
        self.assertEqual({p.name for p in Path(self.home).iterdir()}, {".another_editor", ".uncheval_old", "uncheval", ".uncheval"})

    def test_unknown_settings_survive(self):
        self.write({"from_the_future": 1})
        save_config(load_config().config)
        self.assertEqual(json.loads(config_file().read_text(encoding="utf-8"))["from_the_future"], 1)

    def test_secrets_never_reach_the_screen(self):
        cfg = AppConfig(llm_api_key="secret-token", mcp_env={"SOME_API_KEY": "secret-env", "RESOLVE_SCRIPT_LIB": "x.dll"}, a_new_secret="secret-extra")
        shown = json.dumps(cfg.public_dict())
        self.assertNotIn("secret-", shown)
        self.assertIn("x.dll", shown)
        self.assertTrue(cfg.public_dict()["llm_api_key_set"])

    def test_masked_values_mean_unchanged(self):
        cfg = AppConfig(mcp_env={"SOME_API_KEY": "secret-env"})
        self.assertEqual(patched(cfg, {"mcp_env": {"SOME_API_KEY": "••••", "B": "1"}}).mcp_env, {"SOME_API_KEY": "secret-env", "B": "1"})

    def test_patch_changes_only_what_is_given_and_validates(self):
        cfg = AppConfig(llm_api_key="t", system_prompt="p")
        self.assertEqual(patched(cfg, {"max_steps": 10}).llm_api_key, "t")
        for bad in ({"max_steps": 0}, {"unknown": 1}, {"llm_base_url": "ftp://x"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                patched(cfg, bad)

    def test_another_server_does_not_inherit_what_was_meant_for_the_last_one(self):
        cfg = AppConfig(llm_base_url="http://localhost:1234/v1", llm_api_key="token", llm_model="editor", allow_external_llm=True)
        nearby = patched(cfg, {"llm_base_url": "http://192.168.0.5:8080"})
        self.assertEqual((nearby.llm_model, nearby.allow_external_llm, nearby.llm_api_key), ("", False, "token"))
        self.assertEqual(patched(cfg, {"llm_base_url": "https://llm.example.com"}).llm_api_key, "")
        self.assertEqual(patched(cfg, {"llm_base_url": "https://llm.example.com", "llm_api_key": "new"}).llm_api_key, "new")
        same = patched(cfg, {"llm_base_url": "localhost:1234"})
        self.assertEqual((same.llm_model, same.allow_external_llm, same.llm_api_key), ("editor", True, "token"))

    def test_addresses(self):
        self.assertEqual(normalize_base_url("localhost:1234"), "http://localhost:1234/v1")
        self.assertEqual(normalize_base_url("http://localhost:1234/v1/chat/completions"), "http://localhost:1234/v1")
        for local in ("http://localhost:1/v1", "http://127.0.0.1/v1", "http://192.168.0.9:1234/v1", "http://nas:1/v1", "http://mac.local/v1"):
            self.assertTrue(is_private_host(local), local)
        for remote in ("https://api.openai.com/v1", "http://8.8.8.8/v1", "http://localhost.example.com/v1"):
            self.assertFalse(is_private_host(remote), remote)


class ProgramsTest(HomeCase):
    """Where the two MCP servers are. The app starts without them."""

    def put(self, *parts) -> str:
        path = Path(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return str(path)

    def test_the_neighbour_is_started_only_when_it_is_ready(self):
        cfg = AppConfig(mcp_args=["--for", "a program of one's own"])
        self.assertEqual((cfg.tools_program().command, cfg.tools_program().missing), ("", "sibling MCP server（UnCheval-DaVinci-MCP-Server）がありません。このアプリのフォルダーと並べて置いてください。"))
        Path(self.beside, NEIGHBOUR).mkdir(parents=True)
        self.assertEqual(cfg.tools_program().command, "", "another Python would not have what it needs")
        missing = cfg.tools_program().missing
        self.assertIn(".venv がありません", missing)
        self.assertIn("そのフォルダーで uv sync --python 3.12 を実行してください。", missing)
        set_language("en")
        self.assertIn("Run uv sync --python 3.12 in that folder.", cfg.tools_program().missing)
        set_language("ja")
        self.assertEqual(cfg.public_dict()["mcp_detected"], "")
        python = self.put(self.beside, NEIGHBOUR, ".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")
        found = cfg.tools_program()
        self.assertEqual(found.env["RESOLVE_MCP_ALLOW_WRITE"], "1")
        cfg.mcp_env = {"RESOLVE_MCP_ALLOW_WRITE": "0"}
        self.assertEqual(cfg.tools_program().env["RESOLVE_MCP_ALLOW_WRITE"], "0")
        self.assertEqual((found.command, found.args, found.missing), (python, ["-m", "uncheval_davinci_mcp_server"], ""))
        self.assertEqual((cfg.public_dict()["mcp_detected"], cfg.mcp_command), (python, ""))

    def test_a_program_of_ones_own(self):
        usual = {"RESOLVE_SCRIPT_API": "api", "RESOLVE_SCRIPT_LIB": "usual.dll"}
        with mock.patch("uncheval.config.detect_default_resolve_env", return_value=usual):
            program = AppConfig(mcp_command=" server.exe ", mcp_args=["--stdio"], mcp_env={"RESOLVE_SCRIPT_LIB": "mine.dll", "EXTRA": "1"}).tools_program()
        self.assertEqual((program.command, program.args, program.missing), ("server.exe", ["--stdio"], ""))
        self.assertEqual(program.env, {"RESOLVE_MCP_ALLOW_WRITE": "1", "RESOLVE_SCRIPT_API": "api", "RESOLVE_SCRIPT_LIB": "mine.dll", "EXTRA": "1"})

    def test_the_server_that_comes_with_resolve(self):
        for platform, *place in (("win32", "ResolveMCP.exe"), ("darwin", "MacOS", "ResolveMCP"), ("darwin", "Resources", "ResolveMCP"), ("linux", "bin", "ResolveMCP"), ("linux", "ResolveMCP")):
            with mock.patch.object(sys, "platform", platform):
                self.assertEqual(AppConfig().official_program().command, "")
                self.assertIn("21.1", AppConfig().official_program().missing)
                there = self.put(self.programs, *place)
                self.assertEqual((AppConfig().official_program().command, AppConfig().official_program().args), (there, []))
                os.unlink(there)
        self.assertEqual(AppConfig(official_mcp_command="other", official_mcp_args=["-x"]).official_program().args, ["-x"])


if __name__ == "__main__":
    unittest.main()
