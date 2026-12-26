"""Settings: where they live, how they are validated, and how they survive a bad value.

The settings file holds an API token and the user's own prompt, so it is never rewritten on
load, one invalid entry never resets the others, and every overwrite is atomic.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

#: Key value that the first version saved when the user had not entered a token.
PLACEHOLDER_KEY = "lm-studio"

#: Default prompt of version 0.1. Kept only to recognise settings that were never edited.
LEGACY_SYSTEM_PROMPT = """あなたは DaVinci Resolve Studio を MCP ツール経由で操作する優秀な動画編集アシスタントです。

ルール:
1. 編集作業を始める前に、まず `resolve_get_status` や `timeline_get_overview` / `mediapool_list_clips` で現在の状態（プロジェクト設定の `project_playback_fps`、クリップの `clip_id`、タイムラインアイテムの `item_id`）を確認してください。
2. 新規タイムラインを作成する際は、再生速度が倍速にならないよう `timeline_create` の `fps` にプロジェクトの `project_playback_fps`（または指定FPS）を一致させてください。
3. タイムライン上の位置指定は、特別な指定がない限り `position_sec`（先頭からの秒数）を使ってください。
4. 複数の編集ステップがある場合は、1ステップずつ確実に実行し、完了後に結果と構成を日本語で簡潔に報告してください。
5. クリップ削除などの破壊的操作を行う際は対象を明確にして慎重に扱ってください。"""
LEGACY_MAX_STEPS = 15

_SECRET_NAME = re.compile(r"key|token|secret|passw", re.IGNORECASE)


def data_dir() -> Path:
    """Folder for settings, saved jobs and logs."""
    override = os.environ.get("RESOLVE_AI_STUDIO_HOME")
    return Path(override) if override else Path.home() / ".resolve_ai_studio"


def config_file() -> Path:
    return data_dir() / "config.json"


def detect_default_resolve_env() -> dict[str, str]:
    """Scripting environment variables that a Resolve MCP server expects on this platform."""
    if sys.platform == "darwin":
        return {
            "RESOLVE_SCRIPT_API": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
            "RESOLVE_SCRIPT_LIB": "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
        }
    if sys.platform.startswith("linux"):
        return {
            "RESOLVE_SCRIPT_API": "/opt/resolve/Developer/Scripting",
            "RESOLVE_SCRIPT_LIB": "/opt/resolve/libs/Fusion/fusionscript.so",
        }
    support = Path(os.environ.get("ProgramData", "")) / "Blackmagic Design" / "DaVinci Resolve" / "Support"
    return {"RESOLVE_SCRIPT_API": str(support / "Developer" / "Scripting"), "RESOLVE_SCRIPT_LIB": str(_programs()[0] / "fusionscript.dll")}


def _programs() -> list[Path]:
    """Where Resolve is on Windows. A 32-bit Python is told another folder for programs, so the first one counts."""
    return [Path(os.environ.get(name, "")) / "Blackmagic Design" / "DaVinci Resolve" for name in ("ProgramW6432", "ProgramFiles")]


def detect_default_mcp_command() -> tuple[str, list[str]]:
    """Locate the sibling davinci-resolve-mcp server, whose tools the chat uses."""
    sibling = Path(__file__).resolve().parents[2].parent / "davinci-resolve-mcp"
    python = sibling / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")
    return (str(python) if python.exists() else sys.executable), ["-m", "davinci_resolve_mcp"]


def detect_official_mcp_command() -> str:
    """Locate the MCP server that ships with DaVinci Resolve 21.1 and later ('' when absent)."""
    if sys.platform == "win32":
        candidates = [folder / "ResolveMCP.exe" for folder in _programs()]
    elif sys.platform == "darwin":
        app = Path("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents")
        candidates = [app / part / "ResolveMCP" for part in ("MacOS", "Libraries", "Applications", "Resources")]
    else:
        candidates = [Path("/opt/resolve/bin/ResolveMCP"), Path("/opt/resolve/ResolveMCP")]
    return next((str(c) for c in candidates if c.is_file()), "")


class AppConfig(BaseModel):
    # Unknown keys are kept, so that another version of the app does not lose its settings.
    model_config = ConfigDict(extra="allow", validate_assignment=True)

    llm_base_url: str = "http://localhost:1234/v1"
    llm_api_key: str = ""
    llm_model: str = ""
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    #: 0 = ask the server, and fall back to a cautious guess.
    llm_context_tokens: int = Field(default=0, ge=0, le=2_000_000)
    llm_first_token_timeout: int = Field(default=600, ge=10, le=7200)
    llm_vision: Literal["auto", "on", "off"] = "auto"
    #: Programme material leaves this computer / network only when the user turned this on.
    allow_external_llm: bool = False

    max_steps: int = Field(default=40, ge=1, le=200)
    approval_mode: Literal["auto", "destructive", "always"] = "destructive"
    tool_profile: Literal["compact", "full"] = "compact"
    disabled_tools: list[str] = Field(default_factory=list)
    #: Turned on by the user although they are off by default.
    enabled_tools: list[str] = Field(default_factory=list)

    mcp_command: str = Field(default_factory=lambda: detect_default_mcp_command()[0])
    mcp_args: list[str] = Field(default_factory=lambda: detect_default_mcp_command()[1])
    mcp_env: dict[str, str] = Field(default_factory=detect_default_resolve_env)
    #: '' = find the server that comes with DaVinci Resolve.
    official_mcp_command: str = ""
    official_mcp_args: list[str] = Field(default_factory=list)

    #: The user's own additions. The built-in rules live in prompts.py and always apply.
    system_prompt: str = ""
    system_prompt_backup: str = ""

    @property
    def api_key(self) -> str:
        key = self.llm_api_key.strip()
        return "" if key == PLACEHOLDER_KEY else key

    @property
    def llm_is_local(self) -> bool:
        return is_private_host(self.llm_base_url)

    @property
    def official_command(self) -> str:
        return self.official_mcp_command.strip() or detect_official_mcp_command()

    def public_dict(self) -> dict[str, Any]:
        """Settings for the screen. Secrets are reported as set / not set, never as values."""
        data = self.model_dump()
        data.pop("llm_api_key", None)
        data["llm_api_key_set"] = bool(self.api_key)
        data["mcp_env"] = {k: ("••••" if _SECRET_NAME.search(k) and v else v) for k, v in self.mcp_env.items()}
        data["llm_is_local"] = self.llm_is_local
        data["official_mcp_detected"] = detect_official_mcp_command()
        return {k: v for k, v in data.items() if k in type(self).model_fields or k in _EXTRA_PUBLIC}


_EXTRA_PUBLIC = {"llm_api_key_set", "llm_is_local", "official_mcp_detected"}


def is_private_host(url: str) -> bool:
    """True for this computer and the local network, where programme material may be sent."""
    import ipaddress

    host = (urlsplit(url if "://" in url else f"http://{url}").hostname or "").lower()
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return bool(host) and "." not in host
    return address.is_loopback or address.is_private or address.is_link_local


@dataclass
class LoadedConfig:
    config: AppConfig
    problems: list[str] = field(default_factory=list)


def load_config() -> LoadedConfig:
    """Read the settings. Invalid entries fall back one by one, and the file is left alone."""
    path = config_file()
    if not path.exists():
        return LoadedConfig(AppConfig())
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("設定がオブジェクトではありません")
    except (OSError, ValueError) as exc:
        kept = _keep_copy(path, "broken")
        return LoadedConfig(
            AppConfig(),
            [f"設定ファイルを読めなかったため、既定値で起動しました（{exc}）。元のファイルは {kept} に残しています。"],
        )

    problems: list[str] = []
    while True:
        try:
            return LoadedConfig(AppConfig(**raw), problems)
        except ValidationError as exc:
            bad = {str(e["loc"][0]) for e in exc.errors() if e["loc"]}
            if not bad:
                raise
            for key in sorted(bad):
                shown = "（非表示）" if _SECRET_NAME.search(key) else repr(raw.get(key))[:60]
                problems.append(f"設定「{key}」の値 {shown} は使えないため、この項目だけ既定値にしました。")
                raw.pop(key, None)


def save_config(cfg: AppConfig) -> None:
    """Write atomically. A value that load_config could not use is kept in a backup copy."""
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            AppConfig(**json.loads(path.read_text(encoding="utf-8-sig")))
        except Exception:
            _keep_copy(path, "backup")
    write_atomic(path, json.dumps(cfg.model_dump(), ensure_ascii=False, indent=2))


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(name, path)
                return
            except PermissionError:  # a virus scanner or an editor can hold the file briefly
                if attempt == 4:
                    raise
                time.sleep(0.1)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _keep_copy(path: Path, label: str) -> Path:
    target = path.with_name(f"{path.name}.{label}-{time.strftime('%Y%m%d-%H%M%S')}")
    if not target.exists():
        target.write_bytes(path.read_bytes())
    return target


_WRITABLE = set(AppConfig.model_fields) - {"system_prompt_backup"}


def patched(cfg: AppConfig, patch: dict[str, Any]) -> AppConfig:
    """A copy of the settings with only the given entries changed. Raises ValueError."""
    unknown = sorted(set(patch) - _WRITABLE)
    if unknown:
        raise ValueError(f"変更できない設定です: {', '.join(unknown)}")
    data = {**cfg.model_dump(), **patch}
    if "mcp_env" in patch:  # masked values mean "unchanged"
        env = patch["mcp_env"] or {}
        data["mcp_env"] = {k: cfg.mcp_env.get(k, "") if v == "••••" else v for k, v in env.items()}
    if "llm_base_url" in patch:
        data["llm_base_url"] = url = normalize_base_url(str(patch["llm_base_url"]))
        if urlsplit(url).netloc != urlsplit(cfg.llm_base_url).netloc:
            # The model name, the permission and the token were meant for the server before.
            data["llm_model"] = patch.get("llm_model", "")
            data["allow_external_llm"] = patch.get("allow_external_llm", False)
            if not is_private_host(url):
                data["llm_api_key"] = patch.get("llm_api_key", "")
    try:
        return AppConfig(**data)
    except ValidationError as exc:
        details = "、".join(f"{e['loc'][0] if e['loc'] else '?'}（{e['msg']}）" for e in exc.errors())
        raise ValueError(f"設定の値が正しくありません: {details}") from exc


def normalize_base_url(url: str) -> str:
    """Accept what people paste: with or without scheme, trailing slash, or full endpoint."""
    text = url.strip().rstrip("/")
    if not text:
        raise ValueError("LLM の接続先が空です")
    if "://" not in text:
        text = f"http://{text}"
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"LLM の接続先が正しくありません: {url}")
    text = re.sub(r"/(chat/completions|completions|models)$", "", text)
    return text if urlsplit(text).path else f"{text}/v1"


def outdated_defaults(cfg: AppConfig) -> list[dict[str, str]]:
    """Saved values that are still the first version's defaults, for an opt-in update."""
    items: list[dict[str, str]] = []
    if cfg.system_prompt.strip() == LEGACY_SYSTEM_PROMPT.strip():
        items.append(
            {
                "key": "system_prompt",
                "label": "システムプロンプト",
                "why": "旧版の既定文のままです。「fps をプロジェクトに合わせる」という指示を含み、素材と違う設定のタイムラインができる原因になります。",
            }
        )
        # "full" can also be a decision. Next to the untouched prompt it is the old default.
        if cfg.tool_profile == "full":
            items.append(
                {
                    "key": "tool_profile",
                    "label": "モデルに渡すツール",
                    "why": "旧版の既定（すべて）のままです。よく使うものだけにすると、小さなモデルでも選び間違えにくくなります。",
                }
            )
    if cfg.max_steps == LEGACY_MAX_STEPS:
        items.append(
            {
                "key": "max_steps",
                "label": "チャットの手数の上限",
                "why": f"旧版の既定値（{LEGACY_MAX_STEPS} 手）のままです。長い作業では途中で止まります。",
            }
        )
    return items


def update_outdated(cfg: AppConfig) -> AppConfig:
    """Switch untouched old defaults to the current ones, keeping the old prompt text."""
    keys = {item["key"] for item in outdated_defaults(cfg)}
    data = cfg.model_dump()
    if "system_prompt" in keys:
        data["system_prompt_backup"], data["system_prompt"] = cfg.system_prompt, ""
    for key in keys & {"max_steps", "tool_profile"}:
        data[key] = AppConfig.model_fields[key].default
    return AppConfig(**data)
