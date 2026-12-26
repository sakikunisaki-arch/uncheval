import json
import unittest
from pathlib import Path

from resolve_ai_studio.config import (
    LEGACY_SYSTEM_PROMPT, AppConfig, config_file, is_private_host, load_config, normalize_base_url, outdated_defaults, patched, save_config, update_outdated,
)  # fmt: skip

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
        for bad in ({"max_steps": 0}, {"unknown": 1}, {"system_prompt_backup": "x"}, {"llm_base_url": "ftp://x"}):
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

    def test_old_defaults_are_only_replaced_on_request(self):
        self.write({"system_prompt": LEGACY_SYSTEM_PROMPT, "max_steps": 15, "tool_profile": "full"})
        cfg = load_config().config
        self.assertEqual(cfg.system_prompt, LEGACY_SYSTEM_PROMPT)
        self.assertEqual([i["key"] for i in outdated_defaults(cfg)], ["system_prompt", "tool_profile", "max_steps"])
        new = update_outdated(cfg)
        self.assertEqual((new.system_prompt, new.system_prompt_backup, new.max_steps, new.tool_profile), ("", LEGACY_SYSTEM_PROMPT, 40, "compact"))
        self.assertEqual(outdated_defaults(new), [])

    def test_an_edited_prompt_is_not_called_outdated(self):
        self.assertEqual(outdated_defaults(AppConfig(system_prompt=LEGACY_SYSTEM_PROMPT + "\n6. 追記", tool_profile="full")), [])

    def test_addresses(self):
        self.assertEqual(normalize_base_url("localhost:1234"), "http://localhost:1234/v1")
        self.assertEqual(normalize_base_url("http://localhost:1234/v1/chat/completions"), "http://localhost:1234/v1")
        for local in ("http://localhost:1/v1", "http://127.0.0.1/v1", "http://192.168.0.9:1234/v1", "http://nas:1/v1", "http://mac.local/v1"):
            self.assertTrue(is_private_host(local), local)
        for remote in ("https://api.openai.com/v1", "http://8.8.8.8/v1", "http://localhost.example.com/v1"):
            self.assertFalse(is_private_host(remote), remote)


if __name__ == "__main__":
    unittest.main()
