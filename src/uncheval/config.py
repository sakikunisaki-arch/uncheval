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
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .i18n import LANGUAGES, tr

_SECRET_NAME = re.compile(r"key|token|secret|passw", re.IGNORECASE)


def data_dir() -> Path:
    """Folder for settings, saved jobs and logs. Settings of other programs are neither read nor removed."""
    override = os.environ.get("UNCHEVAL_HOME")
    return Path(override) if override else Path.home() / ".uncheval"


def config_file() -> Path:
    return data_dir() / "config.json"


#: The tool server that the chat uses for changes on a timeline. The app works without it.
NEIGHBOUR = "UnCheval-DaVinci-MCP-Server"


@dataclass(frozen=True)
class Program:
    """How to start an MCP server. Without a command there is none, and `missing` says why."""

    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    missing: str = ""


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
    """Where Resolve is. A 32-bit Python on Windows is told another folder for programs, so the first one counts."""
    if sys.platform == "darwin":
        return [Path("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents")]
    if sys.platform.startswith("linux"):
        return [Path("/opt/resolve")]
    return [Path(os.environ.get(name, "")) / "Blackmagic Design" / "DaVinci Resolve" for name in ("ProgramW6432", "ProgramFiles")]


def beside() -> Path:
    """The folder that this app's own folder is in."""
    return Path(__file__).resolve().parents[2].parent


def find_neighbour() -> Program:
    """UnCheval-DaVinci-MCP-Server in the folder next to this app, with the Python of its own environment."""
    folder = beside() / NEIGHBOUR
    python = folder / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")
    if python.is_file():
        return Program(str(python), ["-m", "uncheval_davinci_mcp_server"])
    if folder.is_dir():
        return Program(missing=tr("sibling MCP server（{0}）は、まだ使えるようになっていません（.venv がありません）。そのフォルダーで uv sync --python 3.12 を実行してください。", NEIGHBOUR))
    return Program(missing=tr("sibling MCP server（{0}）がありません。このアプリのフォルダーと並べて置いてください。", NEIGHBOUR))


def detect_official_mcp_command() -> str:
    """Locate the MCP server that ships with DaVinci Resolve 21.1 and later ('' when absent)."""
    name, parts = {"win32": ("ResolveMCP.exe", [""]), "darwin": ("ResolveMCP", ["MacOS", "Libraries", "Applications", "Resources"])}.get(sys.platform, ("ResolveMCP", ["bin", ""]))
    return next((str(file) for folder in _programs() for part in parts if (file := folder / part / name).is_file()), "")


#: Characters. These go into every question of a job, next to the transcript.
PROMPT_LENGTH = 2000


class AppConfig(BaseModel):
    # Unknown keys are kept, so that another version of the app does not lose its settings.
    model_config = ConfigDict(extra="allow", validate_assignment=True)

    #: Of the window, and of what the model is told and asked for.
    language: Literal["en", "ja"] = "en"

    llm_base_url: str = "http://localhost:1234/v1"
    llm_api_key: str = ""
    llm_model: str = ""
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    #: A model that was loaded with less counts with less. 0 = ask the server, and fall back to a cautious guess.
    llm_context_tokens: int = Field(default=16384, ge=0, le=2_000_000)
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

    #: '' = look for UnCheval-DaVinci-MCP-Server next to this app, each time a connection is made. Then `mcp_args` mean nothing.
    mcp_command: str = ""
    mcp_args: list[str] = Field(default_factory=list)
    #: On top of detect_default_resolve_env().
    mcp_env: dict[str, str] = Field(default_factory=dict)
    #: '' = find the server that comes with DaVinci Resolve.
    official_mcp_command: str = ""
    official_mcp_args: list[str] = Field(default_factory=list)

    #: The user's own additions to the system prompts: of the chat, of digests, of sorting. The built-in texts live in prompts.py.
    system_prompt: str = ""
    digest_prompt: str = Field(default="", max_length=PROMPT_LENGTH)
    sorting_prompt: str = Field(default="", max_length=PROMPT_LENGTH)

    @property
    def api_key(self) -> str:
        return self.llm_api_key.strip()

    @property
    def llm_is_local(self) -> bool:
        return is_private_host(self.llm_base_url)

    def official_program(self) -> Program:
        """Resolve's own server, which runs scripts."""
        if command := self.official_mcp_command.strip() or detect_official_mcp_command():
            return Program(command, self.official_mcp_args)
        return Program(missing=tr("DaVinci Resolve 21.1 以降に付属する MCP サーバーが見つかりません。ダイジェスト作成と素材整理には、これが必要です。"))

    def tools_program(self) -> Program:
        """The tool server of the chat."""
        command = self.mcp_command.strip()
        program = Program(command, self.mcp_args) if command else find_neighbour()
        return replace(program, env={**detect_default_resolve_env(), "RESOLVE_MCP_ALLOW_WRITE": "1", **self.mcp_env}) if program.command else program

    def public_dict(self) -> dict[str, Any]:
        """Settings for the screen. Secrets are reported as set / not set, never as values."""
        data = self.model_dump()
        data.pop("llm_api_key", None)
        data["llm_api_key_set"] = bool(self.api_key)
        data["mcp_env"] = {k: ("••••" if _SECRET_NAME.search(k) and v else v) for k, v in self.mcp_env.items()}
        data["llm_is_local"] = self.llm_is_local
        data["official_mcp_detected"] = detect_official_mcp_command()
        data["mcp_detected"] = find_neighbour().command
        return {k: v for k, v in data.items() if k in type(self).model_fields or k in _EXTRA_PUBLIC}


_EXTRA_PUBLIC = {"llm_api_key_set", "llm_is_local", "official_mcp_detected", "mcp_detected"}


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


def language_of_settings() -> str:
    """English for a new user. Settings from before there was a choice belong to somebody who reads Japanese."""
    try:
        text = config_file().read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return "en"
    except (OSError, ValueError):
        return "ja"
    found = re.search(r'"language"\s*:\s*"(\w+)"', text)  # also in a file that is damaged elsewhere
    return found[1] if found and found[1] in LANGUAGES else "ja"


def load_config() -> LoadedConfig:
    """Read the settings. Invalid entries fall back one by one, and the file is left alone."""
    path = config_file()
    if not path.exists():
        return LoadedConfig(AppConfig())
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError(tr("設定がオブジェクトではありません"))
    except (OSError, ValueError) as exc:
        kept = _keep_copy(path, "broken")
        return LoadedConfig(
            AppConfig(language=language_of_settings()),
            [tr("設定ファイルを読めなかったため、既定値で起動しました（{0}）。元のファイルは {1} に残しています。", exc, kept)],
        )

    if raw.get("language") not in list(LANGUAGES):
        raw["language"] = language_of_settings()
    problems: list[str] = []
    while True:
        try:
            return LoadedConfig(AppConfig(**raw), problems)
        except ValidationError as exc:
            bad = {str(e["loc"][0]) for e in exc.errors() if e["loc"]}
            if not bad:
                raise
            for key in sorted(bad):
                shown = tr("（非表示）") if _SECRET_NAME.search(key) else repr(raw.get(key))[:60]
                problems.append(tr("設定「{0}」の値 {1} は使えないため、この項目だけ既定値にしました。", key, shown))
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


def patched(cfg: AppConfig, patch: dict[str, Any]) -> AppConfig:
    """A copy of the settings with only the given entries changed. Raises ValueError."""
    unknown = sorted(set(patch) - set(AppConfig.model_fields))
    if unknown:
        raise ValueError(tr("変更できない設定です: {0}", ', '.join(unknown)))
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
        details = tr("、").join(tr("{0}（{1}）", e['loc'][0] if e['loc'] else '?', e['msg']) for e in exc.errors())
        raise ValueError(tr("設定の値が正しくありません: {0}", details)) from exc


def normalize_base_url(url: str) -> str:
    """Accept what people paste: with or without scheme, trailing slash, or full endpoint."""
    text = url.strip().rstrip("/")
    if not text:
        raise ValueError(tr("LLM の接続先が空です"))
    if "://" not in text:
        text = f"http://{text}"
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(tr("LLM の接続先が正しくありません: {0}", url))
    text = re.sub(r"/(chat/completions|completions|models)$", "", text)
    return text if urlsplit(text).path else f"{text}/v1"
